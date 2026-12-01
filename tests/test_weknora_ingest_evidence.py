"""Default PDF retrieval and delivery retries use verified revision evidence."""
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from library.document_revisions import ingest, pdf_index
from library.document_revisions.archive import RevisionArchive, sha256
from library.document_revisions.models import DocumentRef
from library.document_revisions.native import ParsedDocument
from library.document_revisions.paddle_ocr import BACKEND, OcrPage
from library.document_revisions.pdf import build_pdf_revision
from library.document_revisions.weknora import WEKNORA_COMMIT, WExport
from library.pipelines import pdf
from library.pipelines.base import PipelineContext


def _source(suffix='pdf'):
    data = b'synthetic source'
    doc = DocumentRef(file_id='file', entry_id='origin-entry', sha256=sha256(data))
    ctx = PipelineContext(doc.file_id, 'storage', doc.sha256, len(data), None, suffix, '/', [], f'fixture.{suffix}')
    return data, doc, ctx


def _export(doc, native=True):
    total = 3 if native else 1
    return WExport.model_validate(dict(
        source_sha256=doc.sha256, parser_commit=WEKNORA_COMMIT, runtime_versions={},
        has_native_text=[True, False, False] if native else [False],
        document=dict(content='Native page' if native else '', images={},
                      source_blocks=[dict(start=0, end=11, locator=dict(type='pdf', page=1))] if native else [],
                      metadata=dict(page_count=total, scanned_page_count=0,
                                    text_page_count=total, image_source_types='{}')),
    ))


def _build(home, data, doc, reports, *, delivery=None, native=True):
    return build_pdf_revision(data, document=doc, filename='fixture.pdf', archive=RevisionArchive(home),
                              parser=lambda _: _export(doc, native), enabled=True, delivery_id=delivery,
                              paddle_pages=reports)


async def test_default_page_read_uses_exact_archived_ocr(tmp_path, monkeypatch):
    data, doc, ctx = _source()
    ref = _build(tmp_path, data, doc, {2: OcrPage(text='Mapped dose 10²')})
    pipeline = pdf.PdfPipeline()
    monkeypatch.setattr(pdf_index, 'get_settings', lambda: SimpleNamespace(library_home=tmp_path))
    monkeypatch.setattr(pdf_index, 'check_ingest_delivery', AsyncMock())
    index = AsyncMock()
    monkeypatch.setattr(pipeline, 'index_revision_pages', index)
    await pdf_index.index_pdf_revision(ctx, ref, pipeline)
    _, _, coverage = index.await_args.args
    file = SimpleNamespace(id=doc.file_id, sha256=doc.sha256, size_bytes=len(data),
                           storage_key=ctx.storage_key, description={'coverage': coverage})
    monkeypatch.setattr(pdf, 'get_settings', lambda: SimpleNamespace(library_home=tmp_path))
    original = AsyncMock(side_effect=AssertionError('normal read must not load the original'))
    monkeypatch.setattr(pipeline, '_read_bytes', original)
    monkeypatch.setattr(pipeline, '_answer_with_vlm', original)
    numeric = AsyncMock(return_value=pdf.SegmentResult(extras={'source': 'pdf_page_pixels'}))
    monkeypatch.setattr(pipeline, '_check_numeric_pixels', numeric)

    async def read(**args):
        return await pipeline.read_segment(file_row=file, args=args, storage=None)

    page = await read(page_start=2)
    assert page.text == '[Page 2]\nMapped dose 10²'
    assert page.extras['revision_id'] == str(ref.revision_id)
    assert page.extras['source'] == 'pdf_revision_transcription'
    assert page.extras['page_start'] == page.extras['page_end'] == 2
    assert page.extras['ocr_pages'] == [2] and 'numeric_status' not in page.extras
    assert (await read(page_start=2, question='What is the dose?')).text == page.text
    found = await read(pattern='mapped dose')
    assert found.extras['hits'][0]['page'] == 2
    assert (await read(page_start=1)).text == '[Page 1]\nNative page'
    assert (await read(page_start=3)).error and (await read(page_start=99)).error
    assert (await read(page_start=2, numeric_check={'locator': 'dose', 'candidate': '10²'})).extras['source'] == 'pdf_page_pixels'
    numeric.assert_awaited_once()
    file.sha256 = '0' * 64
    assert (await read(page_start=2)).error
    original.assert_not_awaited()


@pytest.mark.parametrize('office', [False, True])
async def test_missing_endpoint_snapshot_requires_new_delivery_after_configuration(tmp_path, monkeypatch, office):
    fmt = 'docx' if office else 'pdf'
    data, doc, ctx = _source(fmt)
    archive = RevisionArchive(tmp_path)
    if office:
        from library.document_revisions.models import DocumentCoverage, OfficeLocator, ParserStamp

        def parsed(warnings):
            result = ParsedDocument(doc, 'fixture.docx', len(data), fmt)
            result.add('Native paragraph', OfficeLocator(format=fmt, paragraph=1))
            result.parser_stamp = ParserStamp(route='text', name=ingest.W_OFFICE, version=WEKNORA_COMMIT,
                                              config_digest='0' * 64, ocr_backend=BACKEND)
            result.coverage = DocumentCoverage(processed=1, partial=(1,), image_count=0, warnings=warnings)
            return result

        stale = parsed(('paddle_ocr_endpoint_not_configured',)).publish(archive, delivery_id='stale')
        parser = AsyncMock(side_effect=lambda *a, **k: parsed(('document_completeness_not_certified',)))
        monkeypatch.setattr(ingest, 'parse_weknora_office', parser)
    else:
        stale = _build(tmp_path, data, doc, {1: OcrPage(warnings=('paddle_ocr_endpoint_not_configured',))},
                       delivery='stale', native=False)
        parser = AsyncMock(return_value={1: OcrPage(text='New OCR')})
        monkeypatch.setattr(ingest, 'WeKnoraBuiltin', lambda *_: lambda body: _export(doc, False))
        monkeypatch.setattr(ingest, 'recognize_pages', parser)

    class Original:
        async def get(self, key):
            yield data

    @asynccontextmanager
    async def session():
        yield None

    settings = SimpleNamespace(library_home=tmp_path, office_ingest_parser='weknora-builtin',
                               pdf_revision_paddle_ocr_enabled=True, pdf_revision_paddle_ocr_endpoint='',
                               pdf_revision_weknora_python=Path('python'), pdf_revision_weknora_source=Path('.'))
    monkeypatch.setattr(ingest, 'get_settings', lambda: settings)
    monkeypatch.setattr(ingest, 'session_scope', session)
    monkeypatch.setattr(ingest.tasks, 'lock_ingest_file', AsyncMock())
    monkeypatch.setattr(ingest, 'check_ingest_delivery', AsyncMock())
    monkeypatch.setattr(ingest.entries, 'get_live_with_file', AsyncMock(return_value=(
        None, SimpleNamespace(id=doc.file_id, sha256=doc.sha256),
    )))

    async def deliver(task):
        return await ingest.archive_delivery(ctx, doc.entry_id, fmt, Original(), task,
                                             use_weknora=not office, use_office=office)

    assert await deliver('stale') == stale
    settings.pdf_revision_paddle_ocr_endpoint = 'https://ocr.invalid/layout'
    with pytest.raises(ValueError, match='start a new task'):
        await deliver('stale')
    parser.assert_not_awaited()
    assert archive.read(stale, allowed={stale}).manifest.delivery_id == 'stale'
    refreshed = await deliver('fresh')
    assert refreshed != stale and await deliver('fresh') == refreshed
    parser.assert_awaited_once()
