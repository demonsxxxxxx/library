"""Default PDF retrieval and delivery retries use verified revision evidence."""
import base64
import io
from contextlib import asynccontextmanager
from pathlib import Path
from subprocess import TimeoutExpired
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError
from pypdf.constants import PageLabelStyle
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from library.document_revisions import _weknora_worker, ingest, pdf_index
from library.document_revisions.archive import RevisionArchive, sha256
from library.document_revisions.models import DocumentRef
from library.document_revisions.native import ParsedDocument
from library.document_revisions.layout import LayoutPage, Region
from library.document_revisions.paddle_ocr import BACKEND, OcrPage
from library.document_revisions.pdf import build_pdf_revision
from library.document_revisions.weknora import WEKNORA_COMMIT, WExport
from library.pipelines import pdf
from library.pipelines.base import PipelineContext


def _source(suffix='pdf', data=b'synthetic source'):
    doc = DocumentRef(file_id='file', entry_id='origin-entry', sha256=sha256(data))
    ctx = PipelineContext(doc.file_id, 'storage', doc.sha256, len(data), None, suffix, '/', [], f'fixture.{suffix}')
    return data, doc, ctx


def _export(doc, native=True, total=None):
    total = total or (3 if native else 1)
    return WExport.model_validate(dict(
        source_sha256=doc.sha256, parser_commit=WEKNORA_COMMIT, runtime_versions={},
        has_native_text=[native] + [False] * (total - 1),
        document=dict(content='Native page' if native else '', images={},
                      source_blocks=[dict(start=0, end=11, locator=dict(type='pdf', page=1))] if native else [],
                      metadata=dict(page_count=total, scanned_page_count=0,
                                    text_page_count=total, image_source_types='{}')),
    ))


def _build(home, data, doc, reports, *, delivery=None, native=True, total=None):
    return build_pdf_revision(data, document=doc, filename='fixture.pdf', archive=RevisionArchive(home),
                              parser=lambda _: _export(doc, native, total), enabled=True, delivery_id=delivery,
                              paddle_pages=reports)


async def test_figure_only_has_original_page_but_no_indexed_text(tmp_path, monkeypatch):
    from test_pdf_document_revision import FIXTURES

    data, doc, ctx = _source()
    page = OcrPage(layout=LayoutPage(page=1, regions=[
        Region(kind="chart", bbox=(0.1, 0.1, 0.9, 0.9), text="", caption=""),
    ]), images=((FIXTURES / "source_page_2.jpg").read_bytes(),), warnings=("paddle_ocr_no_text",))
    ref = _build(tmp_path, data, doc, {1: page}, native=False)
    pipeline = pdf.PdfPipeline()
    settings = SimpleNamespace(library_home=tmp_path)
    monkeypatch.setattr(pdf_index, "get_settings", lambda: settings)
    monkeypatch.setattr(pdf, "get_settings", lambda: settings)
    monkeypatch.setattr(pdf_index, "check_ingest_delivery", AsyncMock())
    index = AsyncMock(side_effect=AssertionError("no text summary for figure-only PDF"))
    vision = AsyncMock(side_effect=AssertionError("no automatic visual read for an archived figure"))
    monkeypatch.setattr(pipeline, "index_revision_pages", index)
    monkeypatch.setattr(pipeline, "_answer_with_vlm", vision)
    indexed = await pdf_index.index_pdf_revision(ctx, ref, pipeline)
    coverage = indexed.description["coverage"]
    assert coverage["archived_pages"] == 1 and coverage["indexed_pages"] == 0
    assert coverage["figure_pages"] == [1] and coverage["failed_pages"] == []
    assert indexed.description["sections"][0]["anchor"]["value"] == "1"
    row = SimpleNamespace(id=doc.file_id, sha256=doc.sha256, size_bytes=len(data),
                          storage_key=ctx.storage_key, description=indexed.description)
    result = await pipeline.read_segment(file_row=row, args={"page_start": 1, "question": "Inspect"}, storage=None)
    assert result.error is None and result.text == ""
    assert result.extras["archived_transcription"] == "figure_only" and result.extras["figure_pages"] == [1]
    index.assert_not_awaited()
    vision.assert_not_awaited()


async def test_failed_page_next_to_archived_figure_does_not_send_figure_to_vision(tmp_path, monkeypatch):
    from test_pdf_document_revision import FIXTURES

    data, doc, ctx = _source()
    figure = OcrPage(layout=LayoutPage(page=1, regions=[
        Region(kind="chart", bbox=(0.1, 0.1, 0.9, 0.9), text="", caption=""),
    ]), images=((FIXTURES / "source_page_2.jpg").read_bytes(),), warnings=("paddle_ocr_no_text",))
    ref = _build(tmp_path, data, doc, {1: figure, 2: OcrPage(warnings=("paddle_ocr_timeout",))},
                 native=False, total=2)
    settings = SimpleNamespace(library_home=tmp_path)
    monkeypatch.setattr(pdf_index, "get_settings", lambda: settings)
    monkeypatch.setattr(pdf, "get_settings", lambda: settings)
    pipeline = pdf.PdfPipeline()
    vision = AsyncMock(side_effect=AssertionError("no automatic visual read for an archived figure"))
    monkeypatch.setattr(pipeline, "_answer_with_vlm", vision)
    indexed = await pdf_index.index_pdf_revision(ctx, ref, pipeline)
    row = SimpleNamespace(id=doc.file_id, sha256=doc.sha256, size_bytes=len(data),
                          storage_key=ctx.storage_key, description=indexed.description)
    result = await pipeline.read_segment(file_row=row, args={"page_start": 1, "page_end": 2, "question": "Inspect"},
                                         storage=None)
    assert result.error and result.extras["figure_pages"] == [1] and result.extras["failed_pages"] == [2]
    vision.assert_not_awaited()


async def test_scan_with_no_ocr_text_is_catalogued_and_read_without_vision(tmp_path, monkeypatch):
    from test_pdf_document_revision import FIXTURES

    data, doc, ctx = _source()
    scan = "images/source_page_1.jpg"
    content = f"![scan]({scan})"
    export = WExport.model_validate(dict(
        source_sha256=doc.sha256, parser_commit=WEKNORA_COMMIT, runtime_versions={}, has_native_text=[False],
        document=dict(content=content,
                      images={scan: base64.b64encode((FIXTURES / "source_page_2.jpg").read_bytes()).decode()},
                      source_blocks=[dict(start=0, end=len(content), locator=dict(type="pdf", page=1))],
                      metadata=dict(page_count=1, scanned_page_count=1, text_page_count=0,
                                    image_source_types=f'{{"{scan}":"scanned_pdf"}}')),
    ))
    report = OcrPage(layout=LayoutPage(page=1, regions=[
        Region(kind="text", bbox=(0.0, 0.0, 1.0, 1.0), text="", caption=""),
    ]), warnings=("paddle_ocr_no_text",))
    archive = RevisionArchive(tmp_path)
    ref = build_pdf_revision(data, document=doc, filename="fixture.pdf", archive=archive,
                             parser=lambda _: export, enabled=True, paddle_pages={1: report})
    preview = archive.read_pdf_page(ref, 1, allowed={ref})
    assert [segment["kind"] for segment in preview["segments"]] == ["image"]
    pipeline = pdf.PdfPipeline()
    settings = SimpleNamespace(library_home=tmp_path)
    monkeypatch.setattr(pdf_index, "get_settings", lambda: settings)
    monkeypatch.setattr(pdf, "get_settings", lambda: settings)
    index = AsyncMock(side_effect=AssertionError("no text summary for an archived scan with no text"))
    vision = AsyncMock(side_effect=AssertionError("no automatic vision fallback for an archived scan with no text"))
    monkeypatch.setattr(pipeline, "index_revision_pages", index)
    monkeypatch.setattr(pipeline, "_answer_with_vlm", vision)

    indexed = await pdf_index.index_pdf_revision(ctx, ref, pipeline)
    coverage = indexed.description["coverage"]
    assert coverage["archived_pages"] == 1 and coverage["indexed_pages"] == 0
    assert coverage["image_only_pages"] == [1] and coverage["failed_pages"] == []
    assert "blank_pages" not in coverage and "figure_pages" not in coverage
    assert indexed.description["sections"][0]["anchor"]["value"] == "1"
    row = SimpleNamespace(id=doc.file_id, sha256=doc.sha256, size_bytes=len(data),
                          storage_key=ctx.storage_key, description=indexed.description)
    result = await pipeline.read_segment(file_row=row, args={"page_start": 1, "question": "Inspect"}, storage=None)
    assert result.error is None and result.text == ""
    assert result.extras["archived_transcription"] == "image_only" and result.extras["failed_pages"] == []
    index.assert_not_awaited()
    vision.assert_not_awaited()


async def test_operator_review_keeps_parser_failure_but_excludes_artwork_from_pending_pages(tmp_path, monkeypatch):
    from library.api import routes_pdf_revisions as routes
    from library.document_revisions.pdf_review import record_reviewed_artwork, reviewed_artwork_pages
    from test_pdf_document_revision import FIXTURES

    data, doc, ctx = _source()
    uri = "images/source_page_1.jpg"
    content = f"![scan]({uri})"
    export = WExport.model_validate(dict(
        source_sha256=doc.sha256, parser_commit=WEKNORA_COMMIT, runtime_versions={}, has_native_text=[False],
        document=dict(content=content,
                      images={uri: base64.b64encode((FIXTURES / "source_page_2.jpg").read_bytes()).decode()},
                      source_blocks=[dict(start=0, end=len(content), locator=dict(type="pdf", page=1))],
                      metadata=dict(page_count=1, scanned_page_count=1, text_page_count=0,
                                    image_source_types=f'{{"{uri}":"scanned_pdf"}}')),
    ))
    archive = RevisionArchive(tmp_path)

    def build():
        return build_pdf_revision(data, document=doc, filename="fixture.pdf", archive=archive,
                                  parser=lambda _: export, enabled=True,
                                  paddle_pages={1: OcrPage(warnings=("paddle_ocr_no_text",))})

    ref = build()
    with pytest.raises(ValueError, match="failed PDF pages"):
        record_reviewed_artwork(tmp_path, ref, [2], allowed={ref})
    record_reviewed_artwork(tmp_path, ref, [1], allowed={ref})
    original = archive.read(ref, allowed={ref})
    assert original.manifest.coverage.failed == (1,)
    fresh = build()
    assert not reviewed_artwork_pages(tmp_path, fresh, original.manifest.coverage)
    view = archive.read_pdf_page(ref, 1, allowed={ref})
    assert view["coverage"]["status"] == "failed" and [s["kind"] for s in view["segments"]] == ["image"]

    settings = SimpleNamespace(library_home=tmp_path)
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    monkeypatch.setattr(routes, "_verify_archived_view", AsyncMock(return_value="verified"))
    monkeypatch.setattr(routes, "_manifest", AsyncMock(return_value=(original.manifest, None, archive)))
    monkeypatch.setattr(routes, "_read", AsyncMock(return_value=(original, None, archive)))
    assert (await routes.page_view(doc.entry_id, ref.revision_id, 1))["review_disposition"] == "packaging_artwork"
    overview = await routes.view(doc.entry_id, ref.revision_id)
    assert overview["unresolved_failed_pages"] == [] and overview["coverage"].failed == (1,)

    pipeline = pdf.PdfPipeline()
    monkeypatch.setattr(pdf, "get_settings", lambda: settings)
    vision = AsyncMock(side_effect=AssertionError("reviewed artwork must not trigger visual fallback"))
    monkeypatch.setattr(pipeline, "_answer_with_vlm", vision)
    row = SimpleNamespace(id=doc.file_id, sha256=doc.sha256, size_bytes=len(data), storage_key=ctx.storage_key,
                          description={"coverage": {"revision_id": str(ref.revision_id),
                                                    "parser": original.manifest.parser.name}})
    result = await pipeline.read_segment(file_row=row, args={"page_start": 1, "question": "Inspect"}, storage=None)
    assert result.error is None and result.text == ""
    assert result.extras["reviewed_artwork_pages"] == [1] and result.extras["failed_pages"] == []
    vision.assert_not_awaited()


@pytest.mark.parametrize("error", [TimeoutExpired(["docreader"], 30), ValueError("invalid export")])
async def test_only_docreader_timeout_enters_fallback_when_proactive_sharding_is_disabled(tmp_path, monkeypatch, error):
    data, doc, ctx = _source()
    settings = SimpleNamespace(library_home=tmp_path, office_ingest_parser="weknora-builtin",
                               pdf_ingest_sharding_enabled=False, pdf_revision_paddle_ocr_enabled=True,
                               pdf_revision_weknora_python=Path("python"), pdf_revision_weknora_source=Path("."))

    class Storage:
        async def get(self, key):
            yield data

    def parser(_):
        raise error

    monkeypatch.setattr(ingest, "get_settings", lambda: settings)
    monkeypatch.setattr(ingest, "WeKnoraBuiltin", lambda *_: parser)
    fallback = AsyncMock(return_value="shard revision")
    monkeypatch.setattr(ingest, "_sharded_pdf", fallback)
    storage = Storage()
    if isinstance(error, TimeoutExpired):
        assert await ingest.archive_delivery(ctx, doc.entry_id, "pdf", storage, "task", use_weknora=True) == "shard revision"
        fallback.assert_awaited_once_with(ctx, doc.entry_id, storage, "task", settings, force_shards=True)
        cp = ingest.checkpoint_path(tmp_path, "task")
        cp.mkdir(parents=True)
        (cp / "settings.json").write_text("{}", encoding="utf-8")
        fallback.reset_mock()
        assert await ingest.archive_delivery(ctx, doc.entry_id, "pdf", storage, "task", use_weknora=True) == "shard revision"
        fallback.assert_awaited_once_with(ctx, doc.entry_id, storage, "task", settings)
    else:
        with pytest.raises(ValueError, match="invalid export"):
            await ingest.archive_delivery(ctx, doc.entry_id, "pdf", storage, "task", use_weknora=True)
        fallback.assert_not_awaited()


@pytest.mark.parametrize("reason", ["Cannot find Root object in pdf", "other PDF read issue"])
async def test_only_pdf_root_error_from_ocr_slice_rebuilds_pdf(tmp_path, monkeypatch, reason):
    from library.document_revisions import paddle_ocr

    data, doc, ctx = _source()
    settings = SimpleNamespace(library_home=tmp_path, office_ingest_parser="weknora-builtin",
                               pdf_ingest_sharding_enabled=False, pdf_revision_paddle_ocr_enabled=True,
                               pdf_revision_paddle_ocr_endpoint="https://ocr.example.invalid/layout-parsing",
                               pdf_revision_weknora_python=Path("python"), pdf_revision_weknora_source=Path("."))

    class Storage:
        async def get(self, key):
            yield data

    def unreadable_cut(*_):
        raise PdfReadError(reason)

    monkeypatch.setattr(ingest, "get_settings", lambda: settings)
    monkeypatch.setattr(paddle_ocr, "get_settings", lambda: settings)
    monkeypatch.setattr(ingest, "WeKnoraBuiltin", lambda *_: lambda _: _export(doc, native=False))
    monkeypatch.setattr(paddle_ocr, "_slice", unreadable_cut)
    request = AsyncMock(side_effect=AssertionError("do not submit unreadable PDF"))
    monkeypatch.setattr(paddle_ocr, "_request", request)
    fallback = AsyncMock(return_value="shard revision")
    monkeypatch.setattr(ingest, "_sharded_pdf", fallback)
    storage = Storage()

    if reason.startswith("Cannot find Root"):
        assert await ingest.archive_delivery(ctx, doc.entry_id, "pdf", storage, "task",
                                             use_weknora=True) == "shard revision"
        fallback.assert_awaited_once_with(ctx, doc.entry_id, storage, "task", settings, force_shards=True)
    else:
        with pytest.raises(PdfReadError, match=reason):
            await ingest.archive_delivery(ctx, doc.entry_id, "pdf", storage, "task", use_weknora=True)
        fallback.assert_not_awaited()
    request.assert_not_awaited()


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


@pytest.fixture
def labelled_pdf(tmp_path, monkeypatch, request):
    label_mode = getattr(request, 'param', None)
    writer = PdfWriter()
    for number in range(1, 7):
        page = writer.add_blank_page(width=120, height=90)
        if number in (2, 5, 6):
            # These pages have untranscribed visible content, not verified blanks.
            stream = DecodedStreamObject()
            stream.set_data(b"0 g 10 10 100 60 re f")
            page.replace_contents(stream)
    if label_mode != 'absent':
        writer.set_page_label(0, 1, style=PageLabelStyle.LOWERCASE_ROMAN, start=1)
        writer.set_page_label(2, 5, style=PageLabelStyle.DECIMAL, start=1)
    if label_mode == 'duplicate':
        writer.set_page_label(4, 4, style=PageLabelStyle.DECIMAL, start=4)
        writer.set_page_label(5, 5, style=PageLabelStyle.DECIMAL, start=4)
    if label_mode == 'malformed':
        writer.root_object[NameObject('/PageLabels')] = NumberObject(42)
    if label_mode == 'malformed-style':
        writer.root_object['/PageLabels']['/Nums'][3][NameObject('/S')] = NameObject('/Unknown')
    if label_mode in (PageLabelStyle.UPPERCASE_LETTER, PageLabelStyle.LOWERCASE_LETTER):
        writer.set_page_label(4, 5, style=label_mode, start=27)
    if label_mode == 'nested':
        # The second subtree starts a new decimal sequence after Roman front matter.
        labels = writer.root_object['/PageLabels']
        rules = labels['/Nums']
        labels.clear()
        labels[NameObject('/Kids')] = ArrayObject([
            DictionaryObject({NameObject('/Limits'): ArrayObject([NumberObject(0), NumberObject(1)]),
                              NameObject('/Nums'): ArrayObject(rules[:2])}),
            DictionaryObject({NameObject('/Limits'): ArrayObject([NumberObject(2), NumberObject(5)]),
                              NameObject('/Nums'): ArrayObject(rules[2:])}),
        ])
    buffer = io.BytesIO()
    writer.write(buffer)
    data, doc, ctx = _source(data=buffer.getvalue())
    ref = _build(tmp_path, data, doc, {
        2: OcrPage(text='Archived front matter'), 6: OcrPage(text='Archived page six'),
    }, total=6)
    row = SimpleNamespace(id=doc.file_id, sha256=doc.sha256, size_bytes=len(data), storage_key=ctx.storage_key,
                          description={'coverage': {'revision_id': str(ref.revision_id),
                                                    'parser': 'weknora-docreader-builtin'}})
    monkeypatch.setattr(pdf, 'get_settings', lambda: SimpleNamespace(library_home=tmp_path))

    class Source:
        body = data
        reads = 0

        async def get(self, key):
            assert key == row.storage_key
            self.reads += 1
            yield self.body

    return (pdf.PdfPipeline(), row, Source())


@pytest.mark.parametrize('labelled_pdf', [None, 'nested'], indirect=True)
async def test_indexed_pdf_printed_label_resolves_original_but_reads_archived_text(labelled_pdf):
    pipeline, row, source = labelled_pdf
    direct = await pipeline.read_segment(file_row=row, args={'page_start': 6}, storage=source)
    assert direct.text == '[Page 6]\nArchived page six' and source.reads == 0
    labelled = await pipeline.read_segment(file_row=row, args={'page_label': '4'}, storage=source)
    assert labelled.error is None and labelled.text == '[Page 6]\n[Page label: 4]\nArchived page six'
    assert labelled.extras['page_start'] == labelled.extras['resolved_page'] == 6
    assert labelled.extras['page_label'] == '4' and source.reads == 1
    roman = await pipeline.read_segment(file_row=row, args={'page_label': 'ii'}, storage=source)
    assert roman.text == '[Page 2]\n[Page label: ii]\nArchived front matter'
    assert roman.extras['page_start'] == roman.extras['resolved_page'] == 2


@pytest.mark.parametrize(('labelled_pdf', 'label'), [
    (None, '5'), ('duplicate', '4'), ('absent', '5'), ('malformed', '5'), ('malformed-style', '5'),
], indirect=['labelled_pdf'])
async def test_indexed_pdf_will_not_guess_missing_or_ambiguous_printed_label(labelled_pdf, label, monkeypatch):
    pipeline, row, source = labelled_pdf
    ask = AsyncMock(side_effect=AssertionError('an ambiguous label must not call vision'))
    monkeypatch.setattr(pipeline, '_answer_with_vlm', ask)
    result = await pipeline.read_segment(file_row=row, args={'page_label': label, 'question': 'Inspect.'}, storage=source)
    assert result.error and 'use physical page_start' in result.error and not result.text
    assert source.reads == 1
    ask.assert_not_awaited()


@pytest.mark.parametrize(('labelled_pdf', 'spec_label', 'wrong_label'), [
    (PageLabelStyle.UPPERCASE_LETTER, 'AA', 'BB'),
    (PageLabelStyle.LOWERCASE_LETTER, 'aa', 'bb'),
], indirect=['labelled_pdf'])
async def test_indexed_pdf_rejects_alphabetic_labels_without_guessing_a_page(
    labelled_pdf, spec_label, wrong_label, monkeypatch,
):
    pipeline, row, source = labelled_pdf
    ask = AsyncMock(side_effect=AssertionError('alphabetic labels must not call vision'))
    monkeypatch.setattr(pipeline, '_answer_with_vlm', ask)
    for label in (wrong_label, spec_label):
        result = await pipeline.read_segment(
            file_row=row, args={'page_label': label, 'question': 'Inspect.'}, storage=source,
        )
        assert result.error and 'use physical page_start' in result.error and not result.text
    direct = await pipeline.read_segment(file_row=row, args={'page_start': 6}, storage=source)
    assert direct.text == '[Page 6]\nArchived page six' and source.reads == 2
    ask.assert_not_awaited()


async def test_indexed_pdf_cannot_guess_labels_when_original_label_parser_fails(labelled_pdf, monkeypatch):
    pipeline, row, source = labelled_pdf

    def broken_labels(self):
        raise ValueError('unreadable label tree')

    monkeypatch.setattr(PdfReader, 'page_labels', property(broken_labels))
    ask = AsyncMock(side_effect=AssertionError('unreadable labels must not call vision'))
    monkeypatch.setattr(pipeline, '_answer_with_vlm', ask)
    result = await pipeline.read_segment(file_row=row, args={'page_label': '5', 'question': 'Inspect.'}, storage=source)
    assert result.error and 'page labels' in result.error
    assert source.reads == 1
    ask.assert_not_awaited()


@pytest.mark.parametrize('pointer', [{}, {'revision_id': None}, {'revision_id': ''}])
async def test_weknora_marker_without_revision_pointer_never_reads_original(labelled_pdf, pointer, monkeypatch):
    pipeline, row, source = labelled_pdf
    row.description['coverage'] = {'parser': 'weknora-docreader-builtin', **pointer}
    ask = AsyncMock(side_effect=AssertionError('a missing revision must not call vision'))
    monkeypatch.setattr(pipeline, '_answer_with_vlm', ask)
    for args in ({'page_start': 5}, {'page_label': '4', 'question': 'Inspect.'}):
        result = await pipeline.read_segment(file_row=row, args=args, storage=source)
        assert result.error and 'revision' in result.error and 'reprocess' in result.error
    assert source.reads == 0
    ask.assert_not_awaited()


@pytest.mark.parametrize('selector', [{'page_start': 5}, {'page_label': '3'}])
async def test_explicit_question_on_missing_archive_page_uses_bounded_vision(
    labelled_pdf, monkeypatch, selector,
):
    pipeline, row, source = labelled_pdf
    ask = AsyncMock(return_value=(['Visible page five'], 1, False))
    monkeypatch.setattr(pdf, '_answer_pdf_question_pages', ask)
    monkeypatch.setattr(pdf, 'has_vision_profile', lambda: True)
    monkeypatch.setattr(pdf, 'get_chat_client', lambda _: object())
    question = {'question': 'What is on page five?'}

    result = await pipeline.read_segment(file_row=row, args={**selector, **question}, storage=source)
    assert result.error is None and result.text == 'Visible page five'
    assert result.extras['page_start'] == result.extras['page_end'] == 5
    assert result.extras['vlm_used'] and ask.await_args.kwargs['pages'][0][0] == 5
    assert len(ask.await_args.kwargs['pages']) == 1 and source.reads == 1


async def test_indexed_pdf_does_not_send_unscoped_invalid_or_stale_source_to_vision(labelled_pdf, monkeypatch):
    pipeline, row, source = labelled_pdf
    ask = AsyncMock(side_effect=AssertionError('this must not call vision'))
    monkeypatch.setattr(pdf, '_answer_pdf_question_pages', ask)
    monkeypatch.setattr(pdf, 'has_vision_profile', lambda: True)

    async def read(**args):
        return await pipeline.read_segment(file_row=row, args=args, storage=source)

    assert (await read(page_start=5)).error
    assert (await read(page_start=0, question='Inspect.')).error
    assert (await read(page_start=5, page_end=7, question='Inspect.')).error
    assert (await read(page_start=7, question='Inspect.')).error
    assert (await read(pattern='nonesuch', question='Inspect.')).error
    assert source.reads == 0
    assert (await read(page_label='nonesuch', question='Inspect.')).error
    assert source.reads == 1
    source.body = b' ' + source.body[1:]
    assert 'does not match' in (await read(page_start=5, question='Inspect.')).error
    assert 'does not match' in (await read(page_label='4')).error
    assert source.reads == 3
    row.sha256 = '0' * 64
    assert 'revision' in (await read(page_start=5, question='Inspect.')).error
    assert 'revision' in (await read(page_label='4', question='Inspect.')).error
    assert source.reads == 3
    ask.assert_not_awaited()


async def test_archived_pdf_labels_and_vision_do_not_bypass_original_size_or_profile_gate(labelled_pdf, monkeypatch):
    pipeline, row, source = labelled_pdf

    async def read(**args):
        return await pipeline.read_segment(file_row=row, args=args, storage=source)

    monkeypatch.setattr(pdf, 'has_vision_profile', lambda: False)
    assert 'vision' in (await read(page_start=5, question='Inspect.')).error
    assert source.reads == 0

    monkeypatch.setattr(pdf, 'has_vision_profile', lambda: True)
    monkeypatch.setattr(_weknora_worker, 'MAX_PDF_BYTES', row.size_bytes - 1)
    assert 'Archived page six' in (await read(page_start=6)).text
    assert 'too large' in (await read(page_label='4')).error
    assert 'too large' in (await read(page_start=5, question='Inspect.')).error
    assert source.reads == 0


@pytest.mark.parametrize('fmt', ['pdf', 'pptx', 'docx'])
async def test_ocr_configuration_respects_format_on_delivery_retry(tmp_path, monkeypatch, fmt):
    office = fmt != 'pdf'
    data, doc, ctx = _source(fmt)
    archive = RevisionArchive(tmp_path)
    if office:
        from library.document_revisions.models import DocumentCoverage, OfficeLocator, ParserStamp

        def parsed(warnings, *, backend=BACKEND):
            result = ParsedDocument(doc, f'fixture.{fmt}', len(data), fmt)
            result.add('Native paragraph', OfficeLocator(format=fmt, **({'paragraph': 1} if fmt == 'docx' else {'slide': 1})))
            result.parser_stamp = ParserStamp(route='text', name=ingest.W_OFFICE, version=WEKNORA_COMMIT,
                                              config_digest='0' * 64, ocr_backend=backend)
            result.coverage = DocumentCoverage(processed=1, partial=(1,), image_count=0, warnings=warnings)
            return result

        stale = parsed(('paddle_ocr_endpoint_not_configured',)).publish(archive, delivery_id='stale')
        parser = AsyncMock(side_effect=lambda *a, **k: parsed(('document_completeness_not_certified',),
                                                            backend=BACKEND if k['paddle'] else None))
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
                               pdf_ingest_sharding_enabled=False,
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

    if fmt != 'docx':
        assert await deliver('stale') == stale
    settings.pdf_revision_paddle_ocr_endpoint = 'https://ocr.invalid/layout'
    with pytest.raises(ValueError, match='start a new task'):
        await deliver('stale')
    parser.assert_not_awaited()
    assert archive.read(stale, allowed={stale}).manifest.delivery_id == 'stale'
    refreshed = await deliver('fresh')
    assert refreshed != stale and await deliver('fresh') == refreshed
    parser.assert_awaited_once()
    if fmt == 'docx':
        assert parser.await_args.kwargs['paddle'] is False
        assert archive.read(refreshed, allowed={refreshed}).manifest.parser.ocr_backend is None
