"""Background PDF ingest: bounded parser inputs and one original-page revision."""

import asyncio
import hashlib
import json
import logging
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import aiofiles
from anyio import to_thread

from library.config import Settings
from library.storage.base import StorageBackend
from library.tasks.ingest_guard import ingest_publication_fence

from ._weknora_worker import MAX_PDF_BYTES, MAX_PDF_PAGES, WEKNORA_COMMIT
from .archive import RevisionArchive, _archive_path, archive_status, sha256
from .layout import FIGURE_PROJECTION, Layout, LayoutPage
from .models import (
    Asset, Coverage, DocumentRef, Manifest, PageCoverage, ParserStamp, PdfInput,
    RevisionRef, SourceMapRow, SourceVersion, TableRef,
)
from .paddle_ocr import BACKEND, PAGE_SELECTION, recognize_pages
from .pdf import build_pdf_revision
from .pdf_shards import PdfShardTooLarge, make_pdf_shard
from .weknora import WeKnoraBuiltin, project_pages

# One large ingest per worker process, independent of the small-document path.
large_pdf_slot = asyncio.Lock()
log = logging.getLogger(__name__)
_CHECKPOINT_VERSION = 1
_WINDOW = 8
_RETRYABLE_OCR = frozenset({
    "paddle_ocr_timeout", "paddle_ocr_unavailable", "paddle_ocr_service_rejected",
    "paddle_ocr_invalid_response", "paddle_ocr_page_count_mismatch",
})
Check = Callable[[], Awaitable[None]]


async def stage_original(
    storage: StorageBackend, key: str, path: Path, *, size: int, digest: str, max_bytes: int,
) -> None:
    await verify_pdf_stream(storage.get(key), size=size, digest=digest, max_bytes=max_bytes, path=path)


async def verify_pdf_stream(
    stream: AsyncIterator[bytes], *, size: int, digest: str, max_bytes: int, path: Path,
) -> None:
    if not 0 < size <= max_bytes:
        raise ValueError("PDF exceeds the configured original size limit")
    hasher = hashlib.sha256()
    count = 0

    async with aiofiles.open(path, "xb") as out:
        async for chunk in stream:
            count += len(chunk)
            if count > size:
                raise ValueError("stored PDF exceeded its registered size while reading")
            hasher.update(chunk)
            await out.write(chunk)
    if count != size or hasher.hexdigest() != digest:
        raise ValueError("stored PDF does not match its registered size and checksum")


@dataclass(frozen=True)
class PdfPart:
    first: int
    last: int
    archive: RevisionArchive | None = None
    ref: RevisionRef | None = None
    failure: str | None = None


def _save_json(path: Path, record: dict) -> None:
    tmp = path.with_name(f".{path.name}-{uuid4()}")
    try:
        tmp.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _checkpoint_settings(source: DocumentRef, total: int, settings: Settings) -> dict:
    return {
        "schema": _CHECKPOINT_VERSION, "file_id": source.file_id, "sha256": source.sha256,
        "total_pages": total, "commit": WEKNORA_COMMIT,
        "shard_max_bytes": settings.pdf_ingest_shard_max_bytes,
        "shard_max_pages": settings.pdf_ingest_shard_max_pages,
        "source_max_bytes": settings.pdf_ingest_source_max_bytes,
        "source_max_pages": settings.pdf_ingest_source_max_pages,
        "ocr_backend": BACKEND if settings.pdf_revision_paddle_ocr_enabled else None,
        "ocr_page_selection": PAGE_SELECTION if settings.pdf_revision_paddle_ocr_enabled else None,
        # Compare the server destination between attempts without storing the URL.
        "ocr_endpoint_fingerprint": sha256(settings.pdf_revision_paddle_ocr_endpoint.strip().encode("utf-8"))
        if settings.pdf_revision_paddle_ocr_enabled else None,
    }


def checkpoint_path(root: Path, delivery_id: str) -> Path:
    # The task ID is server-owned; never treat it as a filesystem component.
    return _archive_path(root / "pdf-ingest-checkpoints" / sha256(delivery_id.encode("utf-8")))


def clear_checkpoint(root: Path, delivery_id: str) -> bool:
    """Remove private staging after publication or terminal delivery retention."""
    target = checkpoint_path(root, delivery_id)
    try:
        shutil.rmtree(target)
    except FileNotFoundError:
        pass
    except OSError:
        log.warning("Could not remove PDF ingest checkpoint")
        return False
    return True


def _validated_checkpoint(config: dict, proposed: dict) -> dict:
    for key in ("schema", "file_id", "sha256", "total_pages", "commit", "ocr_backend",
                "ocr_page_selection", "ocr_endpoint_fingerprint"):
        if config.get(key) != proposed[key]:
            raise ValueError("PDF checkpoint source or parser changed; start a new ingest task")
    for key, cap in (("shard_max_bytes", MAX_PDF_BYTES), ("shard_max_pages", MAX_PDF_PAGES),
                     ("source_max_bytes", 4 * 1024**3), ("source_max_pages", 2500)):
        if type(config.get(key)) is not int or not 1 <= config[key] <= cap:
            raise ValueError("invalid PDF checkpoint limits")
    return config


async def _finish_private_work(work):
    # A cancelled delivery may not publish, but its scratch directory must stay
    # alive until the bounded subprocess or archive write stops using it.
    job = asyncio.create_task(to_thread.run_sync(work))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        await asyncio.gather(job, return_exceptions=True)
        raise


async def prepare_shards(
    source_path: Path, *, source: DocumentRef, total: int, settings: Settings,
    checkpoint: Path, before_send: Check,
) -> list[PdfPart]:
    """Persist independently verified parts. Reuse only inside this delivery."""
    config_path = checkpoint / "settings.json"
    proposed = _checkpoint_settings(source, total, settings)
    endpoint = settings.pdf_revision_paddle_ocr_endpoint.strip()
    async with ingest_publication_fence():
        checkpoint.mkdir(mode=0o700, parents=True, exist_ok=True)
        if config_path.exists():
            config = _validated_checkpoint(json.loads(config_path.read_text(encoding="utf-8")), proposed)
        else:
            config = proposed
            _save_json(config_path, config)
    if not 1 <= total <= config["source_max_pages"]:
        raise ValueError("PDF exceeds the configured original page limit")
    if not settings.pdf_revision_weknora_python or not settings.pdf_revision_weknora_source:
        raise ValueError("WeKnora PDF ingest requires a configured docreader interpreter and source")
    parser = WeKnoraBuiltin(Path(settings.pdf_revision_weknora_python), Path(settings.pdf_revision_weknora_source))

    parts = []
    first = 1
    while first <= total:
        await before_send()
        part_dir = checkpoint / f"part-{first}"
        ready = part_dir / "ready.json"
        part_archive = RevisionArchive(part_dir)
        if ready.exists():
            record = json.loads(ready.read_text(encoding="utf-8"))
            last = record["last"]
            ref = RevisionRef.model_validate_json(record["ref"]) if record["ref"] else None
            part = PdfPart(first, last, part_archive if ref else None, ref, record["failure"])
        else:
            wanted = min(total, first + min(_WINDOW, config["shard_max_pages"]) - 1)
            with TemporaryDirectory(prefix=".input-", dir=source_path.parent) as work:
                shard = Path(work) / "slice.pdf"
                try:
                    splitter = partial(make_pdf_shard, source_path, shard, first=first, last=wanted,
                                       max_bytes=config["shard_max_bytes"])
                    last, _ = await _finish_private_work(splitter)
                except PdfShardTooLarge:
                    part = PdfPart(first, first, failure="pdf_shard_single_page_too_large")
                else:
                    data = await asyncio.to_thread(shard.read_bytes)
                    doc = source.model_copy(update={"sha256": sha256(data)})
                    await before_send()
                    export = await asyncio.to_thread(parser, data)
                    pages = project_pages(export, source_sha256=doc.sha256)
                    if len(pages) != last - first + 1:
                        raise ValueError("docreader page count disagrees with the original shard range")
                    ocr = None
                    if config["ocr_backend"]:
                        ocr = await recognize_pages(data, pages, before_send=before_send, endpoint=endpoint,
                                                    page_offset=first - 1)
                        if any(_RETRYABLE_OCR.intersection(page.warnings) for page in ocr.values()):
                            raise ValueError(f"PaddleOCR temporarily failed in PDF pages {first}–{last}")
                    # Build the private revision outside the shared checkpoint. Only
                    # moving the complete directory and writing its ready record need
                    # the delivery fence; neither can run after terminal transition.
                    scratch_archive = RevisionArchive(Path(work))
                    build = partial(
                        build_pdf_revision, data, document=doc, filename="slice.pdf", archive=scratch_archive,
                        parser=lambda _, parsed=export: parsed, enabled=True, paddle_pages=ocr, page_offset=first - 1,
                    )
                    ref = await _finish_private_work(build)
                    part = PdfPart(first, last, part_archive, ref)
                    del data, export, ocr, pages
                async with ingest_publication_fence():
                    part_dir.mkdir(mode=0o700, exist_ok=True)
                    if part.ref:
                        part_archive._root.mkdir(mode=0o700, exist_ok=True)
                        name = str(part.ref.revision_id)
                        (scratch_archive._root / name).rename(part_archive._root / name)
                    _save_json(ready, {"last": part.last, "ref": part.ref.model_dump_json() if part.ref else None,
                                      "failure": part.failure})
        if (type(part.last) is not int or not first <= part.last <= total
                or (part.ref is None) != (part.failure == "pdf_shard_single_page_too_large")
                or part.failure and first != part.last):
            raise ValueError("invalid PDF checkpoint page range")
        parts.append(part)
        first = part.last + 1
    return parts


def publish_shards(
    parts: Iterable[PdfPart], *, document: DocumentRef, filename: str, source_size: int,
    total: int, archive: RevisionArchive, delivery_id: str | None, config: dict,
) -> RevisionRef:
    """Publish one complete page map; copy each content-addressed image from disk."""
    revision_id = uuid4()
    fragments: list[str] = []
    rows: list[SourceMapRow] = []
    pages: list[PageCoverage] = []
    layouts: dict[int, LayoutPage] = {}
    assets: dict[str, Asset] = {}
    paths: dict[str, Path] = {}
    tables: dict[str, bytes] = {}
    routes: set[str] = set()
    offset = 0
    for part in parts:
        if part.first != len(pages) + 1 or not part.first <= part.last <= total:
            raise ValueError("shard page coverage is not contiguous")
        if part.failure:
            pages.extend(PageCoverage(page=n, engine="none", status="failed", warnings=(part.failure,))
                         for n in range(part.first, part.last + 1))
            continue
        if part.archive is None or part.ref is None:
            raise ValueError("missing verified shard revision")
        shard = part.archive.read(part.ref, allowed={part.ref})
        coverage = shard.manifest.coverage
        if not isinstance(coverage, Coverage) or coverage.total != part.last - part.first + 1:
            raise ValueError("checkpoint coverage disagrees with its shard range")
        parser = shard.manifest.parser
        if (parser.name != "weknora-docreader-builtin" or parser.version != WEKNORA_COMMIT
                or parser.ocr_backend != config["ocr_backend"]
                or part.ref.document.file_id != document.file_id):
            raise ValueError("checkpoint parser or file disagrees with the delivery")
        shift = part.first - 1
        routes.add(shard.manifest.parser.route)
        pages.extend(page.model_copy(update={"page": page.page + shift}) for page in coverage.pages)
        # Use the exact shard text (including internal whitespace). Offset units
        # in both archives are Unicode code points, not UTF-8 bytes.
        if fragments and shard.content:
            offset += 2
        ids = {row.source_map_id: f"map-{len(rows) + n}" for n, row in enumerate(shard.source_map, 1)}
        for row in shard.source_map:
            rows.append(row.model_copy(update={
                "source_map_id": ids[row.source_map_id], "revision_id": revision_id,
                "content_start": row.content_start + offset, "content_end": row.content_end + offset,
                "locator": row.locator.model_copy(update={"page": row.locator.page + shift}),
                "figure_map_id": ids[row.figure_map_id] if row.figure_map_id else None,
            }))
        if shard.content:
            fragments.append(shard.content)
            offset += len(shard.content)
        for asset in shard.manifest.assets:
            assets.setdefault(asset.asset_id, asset)
            paths.setdefault(asset.asset_id, part.archive._root / str(part.ref.revision_id) / "assets" / asset.filename)
        if shard.layout:
            layouts.update((p.page + shift, p.model_copy(update={"page": p.page + shift})) for p in shard.layout.pages)
        for table in shard.tables:
            key = f"table-{len(tables) + 1}"
            mapped = table.model_copy(update={"table_id": key,
                                             "locator": table.locator.model_copy(update={"page": table.locator.page + shift})})
            tables[key] = mapped.model_dump_json().encode("utf-8")
    if len(pages) != total:
        raise ValueError("shards do not cover the entire original PDF")
    body = "\n\n".join(fragments).encode("utf-8")
    mapping = "".join(row.archive_json() + "\n" for row in rows).encode("utf-8")
    layout = Layout(source_sha256=document.sha256,
                    versions={"ocr_backend": BACKEND, "figure_projection": FIGURE_PROJECTION}, complete=False,
                    warning="paddle_ocr_selected_pages_only",
                    pages=[layouts.get(n) or LayoutPage(page=n, regions=[]) for n in range(1, total + 1)]) if layouts else None
    layout_bytes = layout.model_dump_json().encode("utf-8") if layout else None
    failed = tuple(p.page for p in pages if p.status == "failed")
    stats = Coverage(total=total, processed=total - len(failed), failed=failed, pages=tuple(pages),
                     partial=tuple(p.page for p in pages if p.status == "partial"), image_count=len(assets))
    manifest = Manifest(
        revision_id=revision_id, file_id=document.file_id, entry_id=document.entry_id,
        source_version=SourceVersion(sha256=document.sha256, size_bytes=source_size),
        input=PdfInput(filename=Path(filename.replace("\\", "/")).name), delivery_id=delivery_id,
        parser=ParserStamp(route=next(iter(routes)) if len(routes) == 1 else "mixed" if routes else "text",
                           version=WEKNORA_COMMIT, ocr_backend=config["ocr_backend"],
                           config_digest=sha256(json.dumps(config, sort_keys=True).encode("utf-8"))),
        layout_sha256=sha256(layout_bytes) if layout_bytes else None,
        tables=tuple(TableRef(table_id=k, sha256=sha256(v)) for k, v in tables.items()),
        coverage=stats, status=archive_status(stats), assets=tuple(assets.values()),
        content_sha256=sha256(body), source_map_sha256=sha256(mapping),
    )
    archive._publish(manifest, body, mapping, paths, layout_bytes, tables)
    return manifest.ref


def load_checkpoint_settings(checkpoint: Path) -> dict:
    return json.loads((checkpoint / "settings.json").read_text(encoding="utf-8"))
