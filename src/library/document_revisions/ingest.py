"""Ingest-side publication: external extraction has no catalogue or archive write access."""
import asyncio
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory

from anyio import to_thread

from library.config import get_settings
from library.db.session import session_scope
from library.pipelines.base import PipelineContext
from library.repositories import entries, tasks
from library.storage.base import StorageBackend
from library.tasks.ingest_guard import IngestCancelled, check_ingest_delivery

from ._weknora_worker import MAX_PDF_BYTES
from .archive import RevisionArchive, _archive_path, sha256
from .encrypted_input import reject_encrypted_input
from .local_pdf_ocr import BACKEND as APPLE_VISION
from .models import Coverage, DocumentRef, RevisionRef
from .native import parse_native
from .paddle_ocr import BACKEND, PdfRootUnreadable, recognize_pages
from .pdf import build_pdf_revision
from .pdf_shards import count_pdf_pages
from .sharded_ingest import (
    checkpoint_path, clear_checkpoint, large_pdf_slot, load_checkpoint_settings, prepare_shards,
    publish_shards, stage_original,
)
from .weknora import WeKnoraBuiltin, project_pages
from .weknora_office import PARSER_NAME as W_OFFICE, office_ocr_enabled, parse_weknora_office


@asynccontextmanager
async def _stage_pdf(ctx, storage, settings):
    work_root = _archive_path(Path(settings.library_home) / "pdf-ingest-work")
    work_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="pdf-", dir=work_root) as temp:
        source = Path(temp) / "source.pdf"
        await stage_original(storage, ctx.storage_key, source, size=ctx.size_bytes,
                             digest=ctx.sha256, max_bytes=settings.pdf_ingest_source_max_bytes)
        await check_ingest_delivery()
        total = await asyncio.to_thread(count_pdf_pages, source)
        yield source, total


async def _sharded_pdf(ctx, entry_id, storage, delivery_id, settings, *, force_shards=False):
    root = Path(settings.library_home)
    arch = RevisionArchive(root)
    doc = DocumentRef(entry_id=entry_id, file_id=ctx.file_id, sha256=ctx.sha256)
    filename = ctx.display_name or "source.pdf"

    def find_published(candidate):
        if delivery_id:
            for ref in arch.versions(candidate, delivery_id=delivery_id):
                parser = arch.read(ref, allowed={ref}).manifest.parser
                if (parser.name != "weknora-docreader-builtin"
                        or parser.ocr_backend != (BACKEND if settings.pdf_revision_paddle_ocr_enabled else None)):
                    raise ValueError("PDF parser or OCR configuration changed; start a new ingest task")
                return ref
        return None

    async def publish(*, direct=None, parts=None, total=None, config=None):
        async with session_scope() as db:
            await tasks.lock_ingest_file(db, ctx.file_id)
            await check_ingest_delivery(db)
            candidate, name = doc, filename
            pair = await entries.get_live_with_file(db, entry_id)
            if pair is None:
                survivor = await entries.find_first_live_for_file(db, ctx.file_id)
                if survivor is not None:
                    pair = await entries.get_live_with_file(db, survivor.id)
                    candidate = doc.model_copy(update={"entry_id": survivor.id})
                    name = survivor.display_name
            if pair is None or pair[1].id != ctx.file_id or pair[1].sha256 != ctx.sha256:
                raise IngestCancelled("archive source no longer live or no longer matches")
            if ref := await asyncio.to_thread(find_published, candidate):
                return ref
            if direct:
                data, export, ocr = direct
                work = partial(
                    build_pdf_revision, data, document=candidate, filename=name, archive=arch,
                    parser=lambda _: export, enabled=True, delivery_id=delivery_id, paddle_pages=ocr,
                )
            elif parts is None:
                raise ValueError("revision source changed during retry; retry with the live entry")
            else:
                work = partial(
                    publish_shards, parts, document=candidate, filename=name, source_size=ctx.size_bytes,
                    total=total, archive=arch, delivery_id=delivery_id, config=config,
                )
            # Retain the DB fence until the synchronous atomic publication exits,
            # including if the task runner cancels this coroutine directly.
            publication = asyncio.create_task(to_thread.run_sync(work))
            try:
                return await asyncio.shield(publication)
            except asyncio.CancelledError:
                await publication
                raise

    async def run_shards(source, total):
        async def build(checkpoint):
            parts = await prepare_shards(source, source=doc, total=total, settings=settings,
                                         checkpoint=checkpoint, before_send=check_ingest_delivery)
            return await publish(parts=parts, total=total, config=load_checkpoint_settings(checkpoint))

        if delivery_id:
            ref = await build(checkpoint_path(root, delivery_id))
            await asyncio.to_thread(clear_checkpoint, root, delivery_id)
            return ref
        with TemporaryDirectory(prefix="parts-", dir=source.parent) as checkpoint:
            return await build(Path(checkpoint))

    await check_ingest_delivery()
    if await asyncio.to_thread(find_published, doc):
        ref = await publish()
        if delivery_id:
            await asyncio.to_thread(clear_checkpoint, root, delivery_id)
        return ref
    # Byte-large documents reserve the slot before streaming the disk copy.
    if ctx.size_bytes > settings.pdf_ingest_shard_max_bytes:
        async with large_pdf_slot, _stage_pdf(ctx, storage, settings) as (source, total):
            return await run_shards(source, total)
    async with _stage_pdf(ctx, storage, settings) as (source, total):
        if (force_shards or total > min(settings.pdf_ingest_shard_max_pages, settings.pdf_ingest_source_max_pages)
                or _has_pdf_checkpoint(root, delivery_id)):
            async with large_pdf_slot:
                return await run_shards(source, total)
        if not settings.pdf_revision_weknora_python or not settings.pdf_revision_weknora_source:
            raise ValueError("WeKnora PDF ingest requires a configured docreader interpreter and source")
        data = await asyncio.to_thread(source.read_bytes)
        parser = WeKnoraBuiltin(Path(settings.pdf_revision_weknora_python), Path(settings.pdf_revision_weknora_source))
        try:
            export = await asyncio.to_thread(parser, data)
        except TimeoutExpired:
            async with large_pdf_slot:
                return await run_shards(source, total)
        ocr = None
        if settings.pdf_revision_paddle_ocr_enabled:
            pages = project_pages(export, source_sha256=doc.sha256)
            try:
                ocr = await recognize_pages(data, pages, before_send=check_ingest_delivery)
            except PdfRootUnreadable:
                async with large_pdf_slot:
                    return await run_shards(source, total)
        return await publish(direct=(data, export, ocr))


def _has_pdf_checkpoint(root: Path, delivery_id: str | None) -> bool:
    return bool(delivery_id and (checkpoint_path(root, delivery_id) / "settings.json").is_file())


async def archive_delivery(ctx: PipelineContext, entry_id: str, format: str, storage: StorageBackend,
                           delivery_id: str | None, *, use_weknora: bool = False, use_office: bool = False) -> RevisionRef:
    doc = DocumentRef(entry_id=entry_id, file_id=ctx.file_id, sha256=ctx.sha256)
    settings = get_settings()
    root = Path(settings.library_home)
    if use_weknora and format != "pdf":
        raise ValueError("expected original PDF for WeKnora ingest")
    if use_weknora and (settings.pdf_ingest_sharding_enabled or _has_pdf_checkpoint(root, delivery_id)):
        return await _sharded_pdf(ctx, entry_id, storage, delivery_id, settings)
    archive = RevisionArchive(root)
    if ctx.size_bytes > MAX_PDF_BYTES:
        raise ValueError("revision exceeds 16 MiB input limit")
    buffer = bytearray()
    async for chunk in storage.get(ctx.storage_key):
        if len(buffer) + len(chunk) > MAX_PDF_BYTES:
            raise ValueError("revision exceeds 16 MiB input limit")
        buffer.extend(chunk)
    data = bytes(buffer)
    await asyncio.to_thread(reject_encrypted_input, data, format)
    filename = ctx.display_name or format
    weknora_office = use_office and settings.office_ingest_parser == "weknora-builtin"
    paddle_enabled = (settings.pdf_revision_paddle_ocr_enabled if use_weknora else
                      office_ocr_enabled(format, settings.pdf_revision_paddle_ocr_enabled) if weknora_office else False)
    parser_name = (W_OFFICE if weknora_office else settings.office_ingest_parser if use_office else
                   "weknora-docreader-builtin" if use_weknora else "library-native")
    native_pdf = parser_name == "library-native" and format == "pdf"
    apple_enabled = native_pdf and settings.pdf_revision_apple_vision_enabled
    expected_backend = APPLE_VISION if apple_enabled else BACKEND if paddle_enabled else None

    def existing(document: DocumentRef) -> RevisionRef | None:
        if delivery_id:
            for ref in archive.versions(document, delivery_id=delivery_id):
                manifest = archive.read(ref, allowed={ref}).manifest
                if manifest.parser.name != parser_name:
                    raise ValueError("ingest parser changed for this delivery; start a new task")
                if (native_pdf or use_weknora or weknora_office) and manifest.parser.ocr_backend != expected_backend:
                    raise ValueError("OCR configuration changed for this delivery; start a new task")
                if paddle_enabled and settings.pdf_revision_paddle_ocr_endpoint.strip():
                    coverage = manifest.coverage
                    warnings = (reason for pg in coverage.pages for reason in pg.warnings) if isinstance(
                        coverage, Coverage,
                    ) else coverage.warnings
                    if "paddle_ocr_endpoint_not_configured" in warnings:
                        raise ValueError("PaddleOCR endpoint is now configured; start a new task with Reprocess")
                return ref
        return None

    parsed = None
    paddle_pages = None
    if weknora_office:
        if not await asyncio.to_thread(existing, doc):
            parsed = await parse_weknora_office(
                data, document=doc, filename=filename, fmt=format,
                python=settings.pdf_revision_weknora_python, checkout=settings.pdf_revision_weknora_source,
                before_send=check_ingest_delivery, paddle=paddle_enabled,
            )
    elif use_office:
        if settings.office_ingest_parser == "anydoc":
            from .anydoc import parse_anydoc as parser
            python = settings.office_anydoc_python
        else:
            from .office import parse_office as parser
            python = settings.office_docling_python
        if sha256(data) != doc.sha256:
            raise ValueError("Office original checksum mismatch")
        if not await asyncio.to_thread(existing, doc):
            parsed = await asyncio.to_thread(parser, data, document=doc, filename=filename,
                                             format=format, python=python)
    elif use_weknora:
        if format != "pdf" or sha256(data) != doc.sha256:
            raise ValueError("expected original PDF for WeKnora ingest")
        # A summary retry reuses its verified revision without running docreader again.
        previous = await asyncio.to_thread(existing, doc)
        export = None
        if previous is None:
            if not settings.pdf_revision_weknora_python or not settings.pdf_revision_weknora_source:
                raise ValueError("WeKnora ingest requires PDF_REVISION_WEKNORA_PYTHON and PDF_REVISION_WEKNORA_SOURCE")
            parser = WeKnoraBuiltin(Path(settings.pdf_revision_weknora_python), Path(settings.pdf_revision_weknora_source))
            try:
                export = await asyncio.to_thread(parser, data)
            except TimeoutExpired:
                return await _sharded_pdf(ctx, entry_id, storage, delivery_id, settings, force_shards=True)
            if paddle_enabled:
                pages = await asyncio.to_thread(project_pages, export, source_sha256=doc.sha256)
                try:
                    paddle_pages = await recognize_pages(data, pages, before_send=check_ingest_delivery)
                except PdfRootUnreadable:
                    # Reparse bounded PDFium copies so native text gets another
                    # chance before OCR. The shard publisher binds to the original.
                    return await _sharded_pdf(ctx, entry_id, storage, delivery_id, settings, force_shards=True)
    else:
        if sha256(data) != doc.sha256:
            raise ValueError("native parser original checksum mismatch")
        if not await asyncio.to_thread(existing, doc):
            parsed = await asyncio.to_thread(parse_native, data, document=doc, filename=filename,
                                             format=format, pdf_ocr=apple_enabled)
    # Only this fenced caller may publish; the worker cannot publish after cancellation.
    async with session_scope() as db:
        await tasks.lock_ingest_file(db, ctx.file_id)
        await check_ingest_delivery(db)
        pair = await entries.get_live_with_file(db, entry_id)
        if pair is None:
            survivor = await entries.find_first_live_for_file(db, ctx.file_id)
            if survivor is not None:
                pair = await entries.get_live_with_file(db, survivor.id)
                doc = doc.model_copy(update={"entry_id": survivor.id})
                filename = survivor.display_name
        if pair is None or pair[1].id != ctx.file_id or pair[1].sha256 != ctx.sha256:
            raise IngestCancelled("archive source no longer live or no longer matches")
        if ref := existing(doc):
            return ref
        if use_weknora:
            if export is None:
                # The cached source entry disappeared between the read and publication fence.
                raise ValueError("revision source changed during retry; retry with the live entry")
            return build_pdf_revision(data, document=doc, filename=filename, archive=archive,
                                      parser=lambda _: export, enabled=True, delivery_id=delivery_id,
                                      paddle_pages=paddle_pages)
        if parsed is None:
            raise ValueError("revision source changed during retry")
        parsed.document = doc
        parsed.filename = filename
        return parsed.publish(archive, delivery_id=delivery_id)
