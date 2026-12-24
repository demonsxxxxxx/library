"""Owner-local project register. Its 'current' status describes a draft, not approval."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import PurePosixPath

from library.repositories.form_catalog import (
    Candidate,
    compact,
    draft_role,
    matches_project,
    registered_stage,
)
from library.services.form_selection import (
    dated,
    delivery_phase,
    family_title,
    rank_versions,
    version_folder,
    version_label,
    version_number,
)
from library.share_index.connector import MAX_FILE_BYTES, valid_path
from library.share_index.extract import ExtractError, extract

from .manifest import Inventory, Item, SourceUnavailable
from .sync import _eligible


@dataclass(frozen=True)
class Record:
    source: Item
    project: str
    stage: str | None
    phase: str | None
    branch: str
    role: str
    title: str
    version: str | None
    date: str | None
    decision: str
    reason: str = ""


def register(items: Iterable[Item], *, phase: str | None = None) -> dict[str, Record]:
    """Classify a complete set before filtering by query, format, size or parse status."""
    if phase is not None and not delivery_phase((phase,)):
        raise ValueError("Expected the exact delivery phase folder")
    records = {}
    families = defaultdict(list)
    for item in items:
        p = PurePosixPath(item.path)
        if item.directory or len(p.parts) < 3:
            continue
        folder, branch = p.parts[:2]
        item_phase = delivery_phase(p.parts[2:-1])
        if phase is not None and phase != item_phase:
            continue
        entry = Candidate(item.path, p.name, item.path, tuple(map(compact, p.parts[1:-1])))
        project, stage = registered_stage(folder, entry.folders)
        title = family_title(p.stem)
        version, stamp = version_number(p.name), dated(p.name)
        role = draft_role(entry)
        decision = "metadata"
        reason = ""
        if role == "internal":
            scope = compact(f"{project}({stage})")
            if (
                not valid_path(item.path)
                or not title
                or not stage
                or not matches_project(entry, scope)
            ):
                decision = "review"
                reason = "项目、阶段或文件名待核"
            else:
                # Keep sections, languages and parallel business branches separate.
                # File format is not an identity: a new PDF must not promote an old DOCX.
                sections = tuple(d for d in p.parts[1:-1] if not version_folder(d))
                families[folder, stage, title].append((sections, entry))
        records[item.path] = Record(
            item,
            project,
            stage,
            item_phase,
            branch,
            role,
            title,
            version_label(version) if version else None,
            stamp.isoformat() if stamp else None,
            decision,
            reason,
        )
    for group in families.values():
        # Several delivery phases can each have a V1. Do not silently take the
        # largest version, or offer multiple 'current' copies for the same title.
        if len({sections for sections, _ in group}) > 1:
            for _, entry in group:
                path = entry.entry_id
                records[path] = replace(
                    records[path],
                    decision="review",
                    reason="同名底稿分属不同目录或交付阶段，需确认适用范围。",
                )
            continue
        entries = [entry for _, entry in group]
        winner, reason = rank_versions(entries)
        for entry in entries:
            path = entry.entry_id
            if not winner:
                records[path] = replace(records[path], decision="review", reason=reason)
            else:
                decision = "current" if entry == winner else "superseded"
                records[path] = replace(records[path], decision=decision)
    return records


def live_register(
    inv: Inventory, project: str, branches: list[str], *, phase: str | None = None
) -> tuple[str, dict[str, Record]]:
    """Verify the selected branches without exposing a missing or renamed source."""
    if not branches or any("/" in p or not valid_path(p) for p in (project, *branches)):
        raise ValueError("Use exact directory names under the project root")
    generation, folders = inv.folders()
    inputs = []
    for branch in dict.fromkeys(branches):
        scope = project + "/" + branch
        if scope not in folders:
            raise SourceUnavailable("Branch not registered")
        live = {item.path: item for item in inv.live_files(scope, generation)}
        missing = set(inv.file_paths(scope, generation)) - live.keys()
        # A lost competitor must not silently promote the older path.
        if any(
            r.role == "internal" for r in register(Item(p, False, 0, 0) for p in missing).values()
        ):
            raise SourceUnavailable("Draft list changed; refresh before selecting")
        inputs.extend(live.values())
    inv.require_current(generation)
    return generation, register(inputs, phase=phase)


async def search_current(
    inv: Inventory,
    project: str,
    branches: list[str],
    title: str,
    term: str,
    *,
    stage: str | None = None,
    phase: str | None = None,
) -> list[dict]:
    """Read current, unambiguous candidates only. Never substitute an older readable copy."""
    if not compact(title) or not term.strip():
        raise ValueError("A document title and a literal search term are required")
    generation, rows = live_register(inv, project, branches, phase=phase)
    selected = [
        row
        for row in rows.values()
        if row.decision in {"current", "review"}
        and compact(title) in row.title
        and (stage is None or compact(row.stage or "") == compact(stage))
    ]
    if len({row.stage for row in selected}) > 1:
        return [{"state": "review", "reason": "候选涉及多个地区或阶段，请指定目标范围。"}]
    hits = []
    for row in selected:
        if row.decision == "review":
            hits.append({"state": "review", "reason": row.reason})
            continue
        item = row.source
        status = _eligible(item)
        if status != "pending":
            hits.append({"state": status})
            continue
        try:
            data = inv.read(item, MAX_FILE_BYTES)
            body = await extract(item.path, data, source_sync=True)
            inv.check_item(item)
        except ExtractError as exc:
            hits.append({"state": exc.code})
            continue
        except (OSError, SourceUnavailable):
            hits.append({"state": "unavailable"})
            continue
        if not body:
            hits.append({"state": "no_text"})
        elif term in body:
            hits.append(
                {
                    "state": "match",
                    "path": item.path,
                    "version": row.version,
                    "date": row.date,
                    "stage": row.stage,
                    "phase": row.phase,
                    "role": row.role,
                }
            )
        else:
            hits.append({"state": "no_match"})
    inv.require_current(generation)
    return hits


async def inspect_pdf(inv: Inventory, path: str) -> dict:
    """Route a single registered PDF, without auto-OCR or guessing a blank page."""
    if not valid_path(path) or PurePosixPath(path).suffix.lower() != ".pdf":
        raise ValueError("Expected a registered PDF path")
    generation, _ = inv.folders()
    with inv.connection() as db:
        row = db.execute(
            "SELECT size,modified FROM items WHERE generation=? AND directory=0 AND path=?",
            (generation, path),
        ).fetchone()
    if not row:
        raise SourceUnavailable("Unregistered source")
    item = Item(path, False, row[0], int(row[1]))
    status = _eligible(item)
    inv.check_item(item)
    if status != "pending":
        return {"state": status}
    data = inv.read(item, MAX_FILE_BYTES)
    try:
        pages = json.loads(await extract(path, data, source_sync=True, pdf_profile=True))
    except ExtractError as exc:
        return {"state": exc.code}
    inv.check_item(item)
    inv.require_current(generation)
    counts = Counter(pages)
    name = PurePosixPath(path).stem
    if counts["error"]:
        route = "check_errors"
    elif counts["blank"] == len(pages):
        route = "skip_blank"
    elif counts["text"]:
        route = "mixed" if counts["image"] or counts["review"] else "native"
    elif any(term in name for term in ("包装", "图谱", "封面")):
        route = "visual_candidate"
    else:
        route = "review_for_ocr"
    return {"state": route, "pages": pages, "counts": dict(counts)}
