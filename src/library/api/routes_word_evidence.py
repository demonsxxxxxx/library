"""Open an exact Word archive location from a validated citation link."""
from pathlib import Path
from typing import Annotated

from anyio import to_thread
from fastapi import APIRouter, Depends, HTTPException, Path as PathParam, Query, Response
from pydantic import UUID4
from sqlalchemy.ext.asyncio import AsyncSession

from library.config import get_settings
from library.db.session import get_session
from library.document_revisions.archive import RevisionArchive
from library.document_revisions.evidence_ids import WORD_EVIDENCE_ID_PATTERN
from library.document_revisions.models import EMF_MIME
from library.document_revisions.passages import active_ref
from library.document_revisions.word_evidence import resolve_word_evidence
from library.repositories.entries import ACTIVE_LIFECYCLES, get_live_with_file

router = APIRouter(prefix="/file-entries/{entry_id}/word-evidence", tags=["word-viewer"])
MapId = Annotated[str, PathParam(pattern=WORD_EVIDENCE_ID_PATTERN)]
ExactRange = Annotated[str | None, Query(pattern=r"^[0-9]{1,9}:[0-9]{1,9}$")]
Db = Annotated[AsyncSession, Depends(get_session)]
_NO_CACHE = {"Cache-Control": "private, no-store"}


async def _source(db, entry_id, rid, map_id):
    settings = get_settings()
    if not settings.word_revision_recall_enabled:
        raise HTTPException(404, "Word evidence is disabled")
    pair = await get_live_with_file(db, entry_id)
    if pair is None or pair[0].lifecycle not in ACTIVE_LIFECYCLES or pair[1].ingest_status != "done":
        raise HTTPException(404, "Word evidence is no longer available")
    ref = active_ref(entry_id, pair[1])
    if ref is None or ref.revision_id != rid:
        raise HTTPException(404, "Word evidence does not belong to the current revision")
    archive = RevisionArchive(Path(settings.library_home))
    try:
        rev = await to_thread.run_sync(lambda: archive.read(ref, allowed={ref}))
    except (OSError, ValueError) as exc:
        raise HTTPException(404, "Word revision cannot be verified") from exc
    evidence = resolve_word_evidence(rev, map_id)
    if evidence is None:
        raise HTTPException(404, "Word evidence location is not available")
    return archive, rev, evidence


@router.get("/{rid}/{map_id}")
async def view(entry_id: str, rid: UUID4, map_id: MapId, response: Response, db: Db,
               source_range: ExactRange = None):
    _, rev, item = await _source(db, entry_id, rid, map_id)
    start, end = 0, len(item.text)
    quote = None
    if source_range is not None:
        a, b = map(int, source_range.split(":"))
        a, b = a - item.offset, b - item.offset
        if not start <= a < b <= end or b - a > 500:
            raise HTTPException(404, "Source range does not match the Word evidence location")
        quote = item.text[a:b]
        start, end = max(start, a - 500), min(end, b + 500)
    else:
        end = min(end, start + 1500)
        a, b = end, end
    response.headers.update(_NO_CACHE)
    locator = item.locator.model_dump(exclude_none=True)
    figure = rev.figure_link(item.row) if item.row is not None else None
    figure_data = None
    if figure is not None:
        figure_data = figure.model_dump()
        asset = next(a for a in rev.manifest.assets if a.asset_id == figure.asset_id)
        if asset.mime == EMF_MIME:
            figure_data["download_name"] = asset.filename
    return {
        "revision_id": rid,
        "source_map_id": item.evidence_id,
        "locator": locator,
        "exact_location": bool(set(locator) - {"type", "format"}),
        "kind": item.kind,
        "before": item.text[start:a],
        "quote": quote,
        "after": item.text[b:end],
        "figure": figure_data,
    }


@router.get("/{rid}/{map_id}/figure")
async def figure(entry_id: str, rid: UUID4, map_id: MapId, db: Db):
    archive, rev, item = await _source(db, entry_id, rid, map_id)
    link = rev.figure_link(item.row) if item.row is not None else None
    if link is None:
        raise HTTPException(404, "No verified figure for this Word evidence")
    ref = rev.manifest.ref
    try:
        data = await to_thread.run_sync(lambda: archive.read_asset(ref, link.asset_id, allowed={ref}))
    except (OSError, ValueError, KeyError) as exc:
        raise HTTPException(404, "Word figure cannot be verified") from exc
    asset = next(a for a in rev.manifest.assets if a.asset_id == link.asset_id)
    headers = {**_NO_CACHE, "X-Content-Type-Options": "nosniff"}
    if asset.mime == EMF_MIME:
        headers["Content-Disposition"] = f'attachment; filename="{asset.filename}"'
    return Response(data, media_type=asset.mime, headers=headers)
