"""Read-only WeKnora retrieval experiment for already paired Library upload revisions.

The runner owns the authenticated transport and the out-of-band pairing receipt.
No share, chat, model or ingestion entry points. See docs/WEKNORA_RETRIEVAL_PILOT.md.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from library.document_revisions.archive import Revision
from library.document_revisions.models import (
    DocxInput,
    EvidenceHit,
    PdfInput,
    PdfLocator,
    RevisionRef,
)


@dataclass(frozen=True)
class Pair:
    """Trusted receipt for one original read back from both systems, not a user request."""

    revision: RevisionRef
    kb: UUID
    knowledge: UUID
    source_hash: str  # Opaque WeKnora revision marker, NOT Library's source SHA-256.


def search_request(pair: Pair, *, allowed: set[RevisionRef], question: str, mode: str):
    """One document per probe; an empty knowledge_ids list means the entire KB upstream."""
    if pair.revision not in allowed or not pair.source_hash.strip():
        raise PermissionError("No current authorized document pairing")
    if not question.strip() or mode not in {"keyword", "vector", "hybrid"}:
        raise ValueError("Expected a query and an explicit retrieval mode")
    return f"/api/v1/knowledge-bases/{pair.kb}/hybrid-search", {
        "knowledge_ids": [str(pair.knowledge)],
        "query_text": question,
        "match_count": 10,
        "disable_keywords_match": mode == "vector",
        "disable_vector_match": mode == "keyword",
        "skip_context_enrichment": True,
    }


def check_results(pair: Pair, response: dict) -> list[dict]:
    """Never expose a partial result set when the service exceeds the requested scope."""
    if (
        not isinstance(response, dict)
        or response.get("success") is not True
        or "data" not in response
    ):
        raise ValueError("WeKnora search failed")
    rows = response["data"]
    if rows is None:
        return []  # Empty Go slice.
    if not isinstance(rows, list):
        raise ValueError("Invalid retrieval response")
    for row in rows:
        if not isinstance(row, dict) or (
            row.get("knowledge_base_id") != str(pair.kb)
            or row.get("knowledge_id") != str(pair.knowledge)
        ):
            raise PermissionError("WeKnora returned a different document")
    return rows


def verified_hits(
    pair: Pair,
    response: dict,
    *,
    current: Revision,
    allowed: set[RevisionRef],
    literal: str,
) -> list[EvidenceHit]:
    """Verify an explicit search term against the current Library source map, not a model answer."""
    if pair.revision not in allowed or current.manifest.ref != pair.revision:
        raise PermissionError("Authorization or revision changed during retrieval")
    if not literal.strip() or not pair.source_hash.strip():
        raise ValueError("Missing evidence term or source marker")
    pdf = isinstance(current.manifest.input, PdfInput)
    if not pdf and not isinstance(current.manifest.input, DocxInput):
        raise ValueError("Only PDF and DOCX have been evaluated")
    hits: list[EvidenceHit] = []
    seen = set()
    for row in check_results(pair, response):
        if row.get("chunk_type") not in ("text", "image_ocr"):
            continue
        content = row.get("content")
        if not isinstance(content, str):
            continue
        locators = row.get("source_locators")
        if locators is None:
            continue
        if not isinstance(locators, list):
            raise ValueError("Invalid source locators")
        for loc in locators:
            if (
                not isinstance(loc, dict)
                or loc.get("mapping") != "exact"
                or loc.get("partial", False) is not False
            ):
                continue
            if loc.get("source_hash") != pair.source_hash:
                continue
            if loc.get("type") != ("pdf" if pdf else "docx"):
                continue
            ordinal = loc.get("page" if pdf else "block")
            quote = loc.get("quote")
            if type(ordinal) is not int or ordinal < 1 or not isinstance(quote, str):
                continue
            quote = quote.strip()
            if not quote or literal not in quote or quote not in content:
                continue
            matches = current.find_literal(quote).hits
            if pdf:
                matches = tuple(
                    hit
                    for hit in matches
                    if isinstance(hit.locator, PdfLocator) and hit.locator.page == ordinal
                )
            # Word block numbers combine paragraphs and tables, unlike Library ordinals.
            # Require one exact local span; never reinterpret a block as a paragraph.
            if len(matches) != 1:
                continue
            hit = matches[0]
            key = (hit.source_map_id, hit.content_range)
            if key not in seen:
                seen.add(key)
                hits.append(hit)
    return hits


def probe(
    pair: Pair,
    *,
    question: str,
    literal: str,
    mode: str,
    authorized: Callable[[], set[RevisionRef]],
    read: Callable[[RevisionRef, set[RevisionRef]], Revision],
    post: Callable[[str, dict], dict],
) -> tuple[int, list[EvidenceHit]]:
    """Compare one pre-approved query with Library. A service error is not a miss."""
    if not literal.strip():
        raise ValueError("Missing evidence term")
    path, payload = search_request(pair, allowed=authorized(), question=question, mode=mode)
    response = post(path, payload)
    allowed = authorized()
    if pair.revision not in allowed:
        raise PermissionError("The current revision is no longer in scope")
    current = read(pair.revision, allowed)
    hits = verified_hits(pair, response, current=current, allowed=allowed, literal=literal)
    return len(response["data"] or []), hits
