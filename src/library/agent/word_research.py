"""One-revision recall and a checked handoff for mixed Word questions."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from library.agent.citation_manifest import attach_citation_manifest, prepare_finish_citation_manifest
from library.config import get_settings
from library.llm import ToolCall
from library.repositories import entries as entries_repo

WORD_RESEARCH_NUDGE = (
    "[Word revision pilot] If the user asks several things about a named Word file, "
    "first identify its unique entry with recall_knowledge (search the exact filename). "
    "Then call recall_knowledge with that entry_id and word_questions: one item per "
    "requested subquestion, in order, preserving the user's language. Put the literal clue "
    "in text as a short phrase (not the whole question). When the user explicitly asks "
    "what a header, footer, or footnote says, set word_part instead of text. Read the "
    "part's own word_hits, not just the overview; use next_part_offset if a needed "
    "line is missing. For other questions read their word_hits and any useful overview_reads "
    "with read_files on that same entry, batching up to 10 selectors per request. "
    "If a subquestion still has no source, recall it separately with the same entry_id "
    "and revision_id, trying a shorter clue or another literal term. Do not use a raw "
    "text search as a substitute for a pinned read. Finish with word_answers keyed by "
    "the FIRST word_scope question numbers and citations with word_question, exact "
    "revision_id + source_map_id and a verbatim quote long enough to support that answer. "
    "For an unverified item, omit answer and its citations, not the question number. "
    "Use evidence_status=sufficient for a supported partial answer; insufficient when none is verified."
)


def _recall_error(message: str) -> dict[str, Any]:
    return {"ok": False, "error": message}


async def recall_word_questions(db: AsyncSession, args: Mapping[str, Any]) -> dict[str, Any]:
    if not get_settings().word_revision_recall_enabled:
        return _recall_error("Scoped Word recall is not enabled")
    entry_id, questions = args.get("entry_id"), args.get("word_questions")
    if not isinstance(entry_id, str) or not isinstance(questions, list) or not 1 <= len(questions) <= 8:
        return _recall_error("Provide a Word entry_id and 1–8 word_questions")
    plans = []
    for item in questions:
        label = item.get("question") if isinstance(item, Mapping) else None
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 300:
            return _recall_error("Each Word question needs a short label")
        terms = item.get("text", [])
        if (not isinstance(terms, list) or len(terms) > 6
                or any(not isinstance(t, str) or len(t) > 256 for t in terms)):
            return _recall_error("Provide at most six short literal search terms per Word question")
        part, offset = item.get("word_part"), item.get("part_offset", 0)
        if (part is not None and part not in ("header", "footer", "footnote")
                or type(offset) is not int or offset < 0 or ("part_offset" in item and part is None)):
            return _recall_error("Use a valid Word part and a nonnegative part_offset")
        plans.append((label.strip(), [term.strip() for term in terms if term.strip()], part, offset))

    from library.document_revisions.passages import active_ref, search_passages, word_overview, word_part_page

    eid, err = await entries_repo.resolve_entry_id_prefix(db, entry_id)
    if err or eid is None:
        return _recall_error(err or "Word entry not found")
    pairs = await entries_repo.list_with_file_by_ids_any(db, [eid])
    if not pairs:
        return _recall_error("Word entry not found")
    entry, file = pairs[0]
    ref = active_ref(eid, file)
    if not ref or (file.original_ext or "").lower().lstrip(".") != "docx":
        return _recall_error("No active Word revision for this entry")
    rid = str(ref.revision_id)
    if "revision_id" in args and args["revision_id"] != rid:
        return _recall_error("Word revision changed; do not mix evidence from different versions")
    cache = {}
    try:
        overview = await asyncio.to_thread(word_overview, entry, file, cache)
    except (OSError, ValueError):
        return _recall_error("Word revision could not be verified for this entry")
    if not overview:
        return _recall_error("No readable Word revision for this entry")
    hits = []
    for number, (_, terms, part, offset) in enumerate(plans, 1):
        if part:
            page = await asyncio.to_thread(word_part_page, entry, file, cache, part, offset)
            hits.append({"question": number, **page})
            continue
        found = await search_passages(db, terms, 1, entry_id=eid, revision_id=rid)
        if not found and terms:
            # Try words from a failed phrase only in the pinned document.
            tokens = [word for t in terms for word in re.findall(r"[^\W_]+", t) if len(word) >= 4]
            if tokens and tokens != terms:
                found = await search_passages(db, tokens, 1, entry_id=eid, revision_id=rid)
        selectors = [found[0]["revision_read"], *found[0]["other_revision_reads"]] if found else []
        hits.append({"question": number, "reads": [dict(row, max_chars=1200) for row in selectors[:4]]})
    return {
        "ok": True, "word_scope": {"entry_id": eid, "revision_id": rid,
                                    "questions": [label for label, *_ in plans]},
        "word_hits": hits, "overview_reads": overview,
    }


def first_word_scope(calls: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    for call in calls:
        result = call.get("result", call.get("output"))
        if call.get("name") == "recall_knowledge" and isinstance(result, Mapping) and result.get("ok"):
            scope = result.get("word_scope")
            if isinstance(scope, Mapping) and scope.get("questions"):
                return scope
    return None


def _delivery_error(message: str) -> tuple[None, dict[str, Any]]:
    return None, {"error": message, "guard": "word_evidence_incomplete", "retryable": True}


def prepare_word_delivery(tool_call: ToolCall, calls: Sequence[Mapping[str, Any]]):
    """Accept one row per requested item; verify only evidence shown to the model."""
    scope = first_word_scope(calls)
    args = tool_call.arguments
    if scope is None:
        if "word_answers" in args:
            return _delivery_error("Call scoped Word recall before submitting word_answers")
        return None, None
    labels = scope["questions"]
    answers = args.get("word_answers")
    declared = args.get("citations") or []
    if answers is None and isinstance(declared, list) and any(
        isinstance(raw, Mapping) and raw.get("entry_id") != scope["entry_id"] for raw in declared
    ):
        return None, None  # Multiple sources use the ordinary citation manifest.
    required = set(range(1, len(labels) + 1))
    if not isinstance(answers, list) or len(answers) != len(labels):
        return _delivery_error(f"Submit word_answers for every question 1–{len(labels)}")
    rows: dict[int, str] = {}
    for item in answers:
        number = item.get("question") if isinstance(item, Mapping) else None
        if type(number) is not int or number not in required or number in rows:
            return _delivery_error("Use each original Word question number exactly once")
        answer = item.get("answer", "")
        if not isinstance(answer, str) or len(answer) > 1600 or re.search(r"\[\^", answer):
            return _delivery_error(f"Write a short answer without manual citations for question {number}")
        rows[number] = " ".join(answer.split())

    if not isinstance(declared, list) or len(declared) > 20:
        return _delivery_error("Submit no more than 20 exact Word citations")
    visible = [dict(call, output=call["visible_result"]) if "visible_result" in call else call for call in calls]
    citations_by_number: dict[int, list[dict[str, Any]]] = {}
    manifest: list[dict[str, Any]] = []
    for raw in declared:
        number = raw.get("word_question") if isinstance(raw, Mapping) else None
        if type(number) is not int or number not in required or not rows[number]:
            return _delivery_error("Label each Word citation with its question number. For a multi-source "
                                   "answer with other text citations, omit word_answers and use ordinary citations.")
        if (raw.get("entry_id") != scope["entry_id"] or raw.get("revision_id") != scope["revision_id"]
                or not isinstance(raw.get("source_map_id"), str) or not raw["source_map_id"]):
            return _delivery_error(f"Question {number}: cite a pinned read from the original Word revision")
        found, error = prepare_finish_citation_manifest(ToolCall(
            tool_call.id, "finish_research", {"evidence_status": "sufficient", "citations": [raw]},
        ), visible)
        if error or not found or not found[0].get("revision_evidence"):
            detail = error['error'] if error else 'no pinned source was read'
            return _delivery_error(f"Question {number}: {detail}")
        item = found[0]
        existing = next((m for m in manifest if m["revision_evidence"] == item["revision_evidence"]), None)
        if existing is None:
            item["marker"] = chr(ord("a") + len(manifest))
            manifest.append(item)
        citations_by_number.setdefault(number, []).append(existing or item)

    missing = [n for n, text in rows.items() if text and not citations_by_number.get(n)]
    if missing:
        return _delivery_error(f"Questions {sorted(missing)} lack pinned citations; recall and read within this revision")
    if bool(manifest) != (args.get("evidence_status") == "sufficient"):
        return _delivery_error("Use sufficient with verified answers; use insufficient if none is verified")
    return ([(label, rows[n], [c["marker"] for c in citations_by_number.get(n, [])])
             for n, label in enumerate(labels, 1)], manifest), None


def render_word_delivery(rows, manifest, *, user_message: str) -> str:
    missing = "未找到可核验的原文。" if re.search(r"[\u4e00-\u9fff]", user_message) else "Not verified in the source."
    blocks = []
    for n, (label, answer, markers) in enumerate(rows, 1):
        label = " ".join(label.split()).replace("[", r"\[").replace("*", r"\*")
        refs = " ".join(f"[^{marker}]" for marker in dict.fromkeys(markers))
        blocks.append(f"{n}. **{label}** {answer or missing}" + (f" {refs}" if refs else ""))
    return attach_citation_manifest("\n".join(blocks), manifest)
