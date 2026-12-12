"""Literal recall over published evidence; reopen the authorized archive for the actual read."""
import asyncio
import re
from collections import defaultdict
from itertools import islice
from pathlib import Path
from uuid import UUID

from sqlalchemy import and_, case, delete, func, insert, or_, select

from library.config import get_settings
from library.db.models import File, FileEntry, revision_passages as passages
from library.pipelines.base import SegmentResult
from library.repositories.entries import ACTIVE_LIFECYCLES

from .archive import RevisionArchive
from .models import DocumentRef, DocxInput, FigureLink, OfficeLocator, PdfInput, RevisionRef
from .word_evidence import WordEvidence, grid_cell, is_native_word_table, verified_word_tables

_TEXT = {"native", "ocr", "vision"}
_MARKUP = re.compile(r"[\s|:\-#>*`+]+")
_HEADING = re.compile(r"^[ ]{0,3}(#{1,6})[ \t]+(.+?)\s*$")
_PASSAGES_PER_ENTRY = 8
_CANDIDATES_PER_ENTRY = 48


def active_ref(entry_id, file):
    coverage = (file.description or {}).get("coverage", {}) if isinstance(file.description, dict) else {}
    rid = coverage.get("revision_id") if isinstance(coverage, dict) else None
    if not isinstance(rid, str) or not rid:
        return None
    try:
        return RevisionRef(document=DocumentRef(entry_id=entry_id, file_id=file.id, sha256=file.sha256),
                           revision_id=UUID(rid))
    except ValueError:
        return None


def _archive():
    return RevisionArchive(Path(get_settings().library_home))


def _table_contexts(rev):
    contexts = {}
    for item in rev.tables:
        loc = item.locator
        if not isinstance(loc, OfficeLocator) or loc.table is None or loc.format != "docx":
            continue
        cells = item.grid.cells
        by_row = defaultdict(list)
        by_column = defaultdict(list)
        for cell in cells:
            if not cell.text.strip():
                continue
            for r in range(cell.row, cell.row + cell.rowspan):
                by_row[r].append(cell)
            if cell.header:
                for col in range(cell.col, cell.col + cell.colspan):
                    by_column[col].append(cell)
        for cell in cells:
            if not cell.text.strip():
                continue
            # Column headings come only from explicitly marked header rows. The other
            # row values are context, never substitutes for the addressed physical cell.
            headers = [x.text.strip()[:120] for x in by_column[cell.col][:6] if x.row < cell.row]
            labels = [x.text.strip()[:120] for x in by_row[cell.row][:12] if x.col < cell.col]
            contexts[loc.table, cell.row + 1, cell.col + 1] = (
                " | ".join(dict.fromkeys(headers)), " | ".join(dict.fromkeys(labels)),
            )
    return contexts


def _cell_key(loc):
    return getattr(loc, "table", None), getattr(loc, "row", None), getattr(loc, "column", None)


def _projection(rev):
    # This is deliberately a small pilot projection, not an unrestricted full-text index.
    table_context = _table_contexts(rev)
    headings = {}
    heading_by_figure = {}
    mapped_cells = defaultdict(set)
    table_sections = {}
    for row in rev.source_map:
        loc = row.locator
        anchored = bool(getattr(loc, "paragraph", None) or getattr(loc, "table", None) or getattr(loc, "textbox", None))
        story = bool(getattr(loc, "word_part", None))
        if row.kind == "image":
            heading_by_figure[row.source_map_id] = " / ".join(headings.values())[:600] if anchored else ""
        if row.kind not in _TEXT and not is_native_word_table(rev, row):
            continue
        body = rev.content[row.content_start:row.content_end]
        if not body or _MARKUP.fullmatch(body) or body.startswith("<!--"):
            continue
        if row.kind == "native" and getattr(loc, "paragraph", None) and (heading := _HEADING.fullmatch(body)):
            level = len(heading[1])
            headings = {n: text for n, text in headings.items() if n < level}
            headings[level] = heading[2][:160]
        section = " / ".join(headings.values())[:600] if anchored and not story else ""
        if row.kind == "ocr":
            section = heading_by_figure.get(row.figure_map_id, "")
        table_key = _cell_key(loc)
        if row.kind == "native" and all(table_key):
            mapped_cells[table_key].add(" ".join(body.split()))
            table_sections.setdefault(table_key[0], section)
        column, labels = table_context.get(table_key, ("", ""))
        context = "\n".join(filter(None, (section, labels)))
        yield WordEvidence(row.source_map_id, loc, body, row.content_start, row), column, context
    for table in verified_word_tables(rev):
        for cell in table.grid.cells:
            evidence = grid_cell(table, cell)
            if evidence is None:
                continue
            key = _cell_key(evidence.locator)
            if " ".join(evidence.text.split()) in mapped_cells.get(key, ()):
                continue  # Keep the established Markdown pin for identical evidence.
            column, labels = table_context.get(key, ("", ""))
            yield evidence, column, "\n".join(filter(None, (table_sections.get(key[0]), labels)))


def _revision_projection(rev):
    if isinstance(rev.manifest.input, DocxInput):
        yield from _projection(rev)
    elif isinstance(rev.manifest.input, PdfInput):
        for row in rev.source_map:
            if row.kind in _TEXT:
                body = rev.content[row.content_start:row.content_end]
                if body.strip():
                    yield WordEvidence(row.source_map_id, row.locator, body, row.content_start, row), "", ""


def _load_projection(ref):
    rev = _archive().read(ref, allowed={ref})
    if not isinstance(rev.manifest.input, (DocxInput, PdfInput)):
        return None
    return [dict(entry_id=ref.document.entry_id, file_id=ref.document.file_id,
                 source_sha=ref.document.sha256, revision_id=str(ref.revision_id),
                 map_id=item.evidence_id, body=item.text, column_context=column, context=context)
            for item, column, context in _revision_projection(rev)]


async def index_passages(db, entry, file):
    """Rebuild one active archive; caller owns the file lock and transaction."""
    if not _live(entry, file):
        return False
    ref = active_ref(entry.id, file)
    if ref is None:
        return False
    batch = await asyncio.to_thread(_load_projection, ref)
    if batch is None:
        return False
    await db.execute(delete(passages).where(passages.c.entry_id == entry.id))
    rows = iter(batch)
    while part := list(islice(rows, 250)):
        await db.execute(insert(passages), part)
    return True


async def search_passages(db, terms, limit, *, entry_id=None, revision_id=None, formats=("docx",),
                          candidate_ids=None):
    c = passages.c
    terms = list(dict.fromkeys(t.lower() for t in terms if 0 < len(t) <= 256))[:24]
    if not terms:
        return []
    body_matches = [func.lower(c.body).contains(t, autoescape=True) for t in terms]
    column_matches = [func.lower(c.column_context).contains(t, autoescape=True) for t in terms]
    context_matches = [func.lower(c.context).contains(t, autoescape=True) for t in terms]
    score = sum(case((b, 30 + min(len(t), 30)), (col, 24 + min(len(t), 30)),
                     (ctx, 8 + min(len(t), 24)), else_=0)
                for t, b, col, ctx in zip(terms, body_matches, column_matches, context_matches, strict=True))
    # A matched column heading plus identifying row labels is stronger than either axis alone.
    score += case((and_(or_(*column_matches), or_(*context_matches)), 60), else_=0)
    mask = sum(case((match, 1 << i), else_=0) for i, match in enumerate(body_matches))
    column_mask = sum(case((match, 1 << i), else_=0) for i, match in enumerate(column_matches))
    scope = [] if entry_id is None else [c.entry_id == entry_id, c.revision_id == revision_id]
    if candidate_ids is not None:
        if not candidate_ids:
            return []
        scope.append(c.entry_id.in_(candidate_ids))
    hits = (select(c.entry_id, c.revision_id, c.map_id, FileEntry.display_name, FileEntry.lifecycle,
                   File.kind, score.label("score"), mask.label("body_hits"), column_mask.label("column_hits"))
              .select_from(passages.join(FileEntry, FileEntry.id == c.entry_id)
              .join(File, and_(File.id == c.file_id, FileEntry.file_id == File.id)))
              .where(FileEntry.deleted_at.is_(None), File.deleted_at.is_(None),
                     FileEntry.lifecycle.in_(ACTIVE_LIFECYCLES),
                     func.lower(File.original_ext).in_((*formats, *(f".{ext}" for ext in formats))),
                     File.ingest_status == "done", File.sha256 == c.source_sha,
                     File.description["coverage"]["revision_id"].as_string() == c.revision_id,
                     or_(*body_matches, *column_matches), *scope).subquery())
    h = hits.c
    order = (h.score.desc(), func.length(h.map_id), h.map_id)
    # Preserve alternatives for a repeated quote, but don't let an unlimited
    # number of the same query-term matches crowd weaker targets out of SQL.
    # A column-heading-only hit is a different candidate from a verbatim match.
    buckets = select(*h, func.row_number().over(
        partition_by=(h.entry_id, h.body_hits, h.column_hits), order_by=order,
    ).label("bucket_rank")).subquery()
    b = buckets.c
    ranked = select(*b, func.row_number().over(
        partition_by=b.entry_id, order_by=(b.bucket_rank, b.score.desc(), func.length(b.map_id), b.map_id),
    ).label("rownum")).where(b.bucket_rank <= _PASSAGES_PER_ENTRY).subquery()
    rows = (await db.execute(select(ranked).where(ranked.c.rownum <= _CANDIDATES_PER_ENTRY)
            .order_by(ranked.c.rownum, ranked.c.score.desc(), ranked.c.entry_id)
            .limit(limit * _CANDIDATES_PER_ENTRY))).mappings()
    entries = {}
    for r in rows:
        if r.entry_id in entries:
            entries[r.entry_id].append(r)
        elif len(entries) < limit:
            entries[r.entry_id] = [r]
    return [_pick_reads(candidates, terms) for candidates in entries.values()]


def _pick_reads(candidates, terms):
    first, *rest = candidates
    covered = first.body_hits | first.column_hits
    selected = [first]
    # Preserve the strongest contextual hit; then favor fresh direct evidence instead
    # of filling the whole response with other cells from the same high-scoring row.
    while rest and len(selected) < _PASSAGES_PER_ENTRY:
        index = max(range(len(rest)), key=lambda i: (
            ((rest[i].body_hits | rest[i].column_hits) & ~covered).bit_count(), rest[i].score,
        ))
        picked = rest.pop(index)
        covered |= picked.body_hits | picked.column_hits
        selected.append(picked)
    reads = [{"revision_id": r.revision_id, "source_map_id": r.map_id,
              "focus_terms": [t for i, t in enumerate(terms) if r.body_hits & (1 << i)]}
             for r in selected]
    return dict(entry_id=first.entry_id, display_name=first.display_name, lifecycle=first.lifecycle,
                kind=first.kind, revision_read=reads[0], other_revision_reads=reads[1:])


def _live(entry, file):
    return (entry.file_id == file.id and entry.deleted_at is None and file.deleted_at is None
            and entry.lifecycle in ACTIVE_LIFECYCLES and file.ingest_status == "done")


def _word_structure(entry, file, cache):
    if not _live(entry, file):
        return None, {}
    ref = active_ref(entry.id, file)
    if ref is None:
        return None, {}
    rev, rows = _readable_revision(ref, cache)
    if not isinstance(rev.manifest.input, DocxInput):
        return None, {}
    groups = defaultdict(list)
    for item, _ in rows.values():
        loc = item.locator
        part = getattr(loc, "word_part", None)
        if part:
            group = "header" if "/header" in part else "footer" if "/footer" in part else "footnote"
        elif getattr(loc, "table", None):
            group = "cell"
        elif getattr(loc, "paragraph", None):
            group = "heading" if _HEADING.fullmatch(item.text) else "paragraph"
        else:
            continue
        groups[group].append(item)
    return str(ref.revision_id), groups


def _story_selectors(rid, items):
    return [{"revision_id": rid, "source_map_id": item.evidence_id, "max_chars": 750} for item in items]


def word_overview(entry, file, cache):
    """Bounded entry-point for filename-only questions; never infer a page or a quote."""
    rid, groups = _word_structure(entry, file, cache)
    order = ("heading", "header", "footer", "footnote", "paragraph", "cell")
    selected = [items[i] for i in range(2) for k in order if len(items := groups.get(k, [])) > i]
    return _story_selectors(rid, selected[:_PASSAGES_PER_ENTRY])


def word_part_page(entry, file, cache, part, offset):
    """Page through the selected structural part in immutable source order."""
    rid, groups = _word_structure(entry, file, cache)
    items = groups.get(part, [])
    page = items[offset:offset + 10]
    return {
        "reads": _story_selectors(rid, page), "part_total": len(items),
        "next_part_offset": offset + len(page) if offset + len(page) < len(items) else None,
    }


def _readable_revision(ref, cache):
    if ref not in cache:
        rev = _archive().read(ref, allowed={ref})
        if not isinstance(rev.manifest.input, (DocxInput, PdfInput)):
            raise ValueError("revision is outside the retrieval pilot")
        cache[ref] = rev, {item.evidence_id: (item, "\n".join(filter(None, (column, context))))
                           for item, column, context in _revision_projection(rev)}
    return cache[ref]


def read_passage(entry, file, args, cache):
    if not _live(entry, file):
        return SegmentResult(error="revision source is not live")
    ref = active_ref(entry.id, file)
    if not ref or str(ref.revision_id) != args.get("revision_id"):
        return SegmentResult(error="revision is not the indexed version for this entry")
    if set(args) - {"revision_id", "source_map_id", "focus_terms", "offset", "max_chars", "compress"}:
        return SegmentResult(error="cannot mix revision and original locators")
    rev, rows = _readable_revision(ref, cache)
    map_id = args.get("source_map_id")
    selected = rows.get(map_id) if isinstance(map_id, str) else None
    if selected is None:
        return SegmentResult(error="no readable text at that revision locator")
    item, context = selected
    body = item.text
    size, offset = args.get("max_chars", 4000), args.get("offset", 0)
    terms = args.get("focus_terms", [])
    if (type(size) is not int or type(offset) is not int or size < 1 or offset < 0
            or not isinstance(terms, list) or len(terms) > 24
            or any(not isinstance(term, str) or len(term) > 256 for term in terms)):
        return SegmentResult(error="invalid revision read range or focus terms")
    n = min(16000, size)
    if "offset" not in args and len(body) > n:
        for term in terms:
            if term and (match := re.search(re.escape(term), body, flags=re.IGNORECASE)):
                offset = max(0, match.start() - n // 4)
                break
    text = body[offset:offset + n]
    if not text:
        return SegmentResult(error="empty revision range")
    start = item.offset + offset
    loc = item.locator.model_dump(exclude_none=True)
    evidence = dict(entry_id=entry.id, file_id=file.id, source_sha=file.sha256,
                    revision_id=str(ref.revision_id), source_map_id=item.evidence_id,
                    content_range=[start, start + len(text)], locator=loc, source_kind=item.kind)
    if item.row is None:
        evidence["offset_unit"] = "word_cell_unicode_code_point"
    if item.row is not None and (figure := rev.figure_link(item.row)):
        evidence["figure"] = figure.model_dump(mode="json")
    extras = {"revision_evidence": evidence, "next_offset": offset + n if offset + n < len(body) else None}
    if context:
        extras["related_context_not_for_quote"] = context
    if item.kind == "native" and set(loc) - {"type", "format"}:
        extras["related_figures"] = [
            FigureLink(source_map_id=image.source_map_id, locator=image.locator, asset_id=image.asset_ids[0])
            .model_dump(mode="json")
            for image in islice((image for image in rev.source_map if image.kind == "image"
                                 and image.locator == item.locator), 4)
        ]
        if not extras["related_figures"]:
            del extras["related_figures"]
    return SegmentResult(text=text, extras=extras)
