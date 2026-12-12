import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject

from library.document_revisions import paddle_ocr, pdf_index
from library.document_revisions.archive import RevisionArchive, sha256
from library.document_revisions.models import DocumentRef
from library.document_revisions.paddle_ocr import OcrPage
from library.document_revisions.pdf import build_pdf_revision
from library.document_revisions.pdf_blank import verified_blank_pages
from library.document_revisions.weknora import WEKNORA_COMMIT, WExport, WPage, project_pages
from library.pipelines import pdf
from library.pipelines.base import PipelineContext
from test_pdf_document_revision import LATE_KEY, SCAN_TEXT, frozen_export, mixed_pdf


def _commands(writer, page, commands):
    stream = DecodedStreamObject()
    stream.set_data(commands)
    page[NameObject("/Contents")] = writer._add_object(stream)


async def test_verified_blank_pages_bypass_ocr_and_failed_page_counts(tmp_path, monkeypatch):
    writer = PdfWriter(io.BytesIO(mixed_pdf()))
    writer.insert_blank_page(width=612, height=792, index=2)
    spaces = writer.add_blank_page(width=612, height=792)
    name = NameObject
    font = DictionaryObject({name("/Type"): name("/Font"), name("/Subtype"): name("/Type1"),
                             name("/BaseFont"): name("/Helvetica"), name("/Encoding"): name("/WinAnsiEncoding")})
    spaces[name("/Resources")] = DictionaryObject({name("/Font"): DictionaryObject({name("/F1"): font})})
    _commands(writer, spaces, b"BT /F1 12 Tf 1 0 0 1 32 720 Tm ( ) Tj ET")
    visible = writer.add_blank_page(width=612, height=792)
    _commands(writer, visible, b"0 g 30 500 240 160 re f")
    with io.BytesIO() as buf:
        writer.write(buf)
        raw = buf.getvalue()
    doc = DocumentRef(file_id="test-file", entry_id="test-entry", sha256=sha256(raw))
    archive = RevisionArchive(tmp_path)
    export = frozen_export(mixed_pdf())
    export.source_sha256 = doc.sha256
    export.has_native_text = [True, False, False, True, False, False]
    export.document.metadata.page_count = 6
    export.document.metadata.text_page_count = 5
    for block in export.document.source_blocks:
        if block.locator.page == 3:
            block.locator.page = 4

    request = AsyncMock(return_value={2: OcrPage(text=SCAN_TEXT), 6: OcrPage(warnings=("paddle_ocr_timeout",))})
    monkeypatch.setattr(paddle_ocr, "_request", request)
    reports = await paddle_ocr.recognize_pages(raw, project_pages(export, source_sha256=doc.sha256),
                                              before_send=AsyncMock(), endpoint="https://ocr.example.invalid")
    assert request.await_args.args[2] == (2, 6)
    ref = build_pdf_revision(raw, document=doc, filename="fixture.pdf", archive=archive, enabled=True,
                             parser=lambda _: export, paddle_pages=reports)
    revision = archive.read(ref, allowed={ref})
    assert revision.manifest.coverage.total == 6
    assert revision.manifest.coverage.failed == (6,)
    assert revision.find_literal(LATE_KEY).hits[0].locator.page == 4
    assert {r.kind for r in revision.source_map if r.locator.page == 1} == {"native", "image"}
    for page in (3, 5):
        view = archive.read_pdf_page(ref, page, allowed={ref})
        assert view["coverage"]["status"] == "parsed"
        assert view["coverage"]["warnings"] == ["blank_page_verified"]
        assert not view["segments"]

    def home():
        return SimpleNamespace(library_home=tmp_path)

    monkeypatch.setattr(pdf_index, "get_settings", home)
    monkeypatch.setattr(pdf, "get_settings", home)
    ctx = PipelineContext(doc.file_id, "storage", doc.sha256, len(raw), None, "pdf", "/", [])
    pipeline = pdf.PdfPipeline()
    index = AsyncMock()
    monkeypatch.setattr(pipeline, "index_revision_pages", index)
    vision = AsyncMock(side_effect=AssertionError("Do not submit a verified blank page to vision"))
    monkeypatch.setattr(pipeline, "_answer_with_vlm", vision)
    await pdf_index.index_pdf_revision(ctx, ref, pipeline)
    _, pages, coverage = index.await_args.args
    assert coverage["blank_pages"] == [3, 5] and coverage["blank_page_count"] == 2
    assert coverage["archived_pages"] == coverage["indexed_pages"] == 3 and coverage["failed_pages"] == [6]
    assert pages[2] == pages[4] == "" and LATE_KEY in pages[3]
    assert [s["anchor"]["value"] for s in pipeline._revision_sections(pages, coverage)] == ["1", "2", "4"]
    monkeypatch.setattr(pdf, "PDF_CHUNK_PAGES", 1)
    assert [first for first, _, _, _ in pipeline._iter_prompt_chunks(pages, [], skip_pages=frozenset((3, 5)))] == [1, 2, 4, 6]
    assert "### Page 4\n" in pdf.render_pages_with_figures(pages, [], skip_pages=frozenset((3, 5)))
    row = SimpleNamespace(id=doc.file_id, sha256=doc.sha256, size_bytes=len(raw), storage_key="storage",
                          description={"coverage": coverage})
    assert (await pipeline.read_segment(file_row=row, args={"page_start": 5, "question": "Inspect"},
                                        storage=None)).extras["archived_transcription"] == "blank_only"
    result = await pipeline.read_segment(file_row=row, args={"page_start": 5, "page_end": 6, "question": "Inspect"},
                                         storage=None)
    assert result.error and result.extras["failed_pages"] == [6]
    vision.assert_not_awaited()


async def test_all_blank_pdf_is_catalogued_without_ocr_or_text_summary(tmp_path, monkeypatch):
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    buf = io.BytesIO()
    writer.write(buf)
    raw = buf.getvalue()
    doc = DocumentRef(file_id="test-file", entry_id="test-entry", sha256=sha256(raw))
    export = WExport.model_validate(dict(
        source_sha256=doc.sha256, parser_commit=WEKNORA_COMMIT, runtime_versions={},
        has_native_text=[False], document=dict(content="", images={}, source_blocks=[], metadata=dict(
            page_count=1, scanned_page_count=0, text_page_count=1, image_source_types="{}")),
    ))
    check = AsyncMock()
    request = AsyncMock(side_effect=AssertionError("An all-blank PDF must not invoke OCR"))
    monkeypatch.setattr(paddle_ocr, "_request", request)
    assert await paddle_ocr.recognize_pages(raw, project_pages(export, source_sha256=doc.sha256),
                                           before_send=check) == {}
    request.assert_not_awaited()
    check.assert_not_awaited()
    ref = build_pdf_revision(raw, document=doc, filename="blank.pdf", archive=RevisionArchive(tmp_path),
                             enabled=True, parser=lambda _: export)
    monkeypatch.setattr(pdf_index, "get_settings", lambda: SimpleNamespace(library_home=tmp_path))
    index = AsyncMock(side_effect=AssertionError("There is no searchable page text"))
    ctx = PipelineContext(doc.file_id, "storage", doc.sha256, len(raw), None, "pdf", "/", [])
    result = await pdf_index.index_pdf_revision(ctx, ref, SimpleNamespace(index_revision_pages=index))
    c = result.description["coverage"]
    assert (c["parse_status"], c["indexed_partial"], c["failed_pages"]) == ("parsed", False, [])
    assert (c["total_pages"], c["blank_page_count"], c["indexed_pages"], c["archived_pages"]) == (1, 1, 0, 0)
    assert result.description["sections"] == []
    index.assert_not_awaited()


def test_annotations_and_unknown_drawing_commands_are_not_blank_evidence():
    writer = PdfWriter()
    annotated = writer.add_blank_page(width=100, height=100)
    annotation = DictionaryObject({NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/Text")})
    annotated[NameObject("/Annots")] = ArrayObject([writer._add_object(annotation)])
    unknown = writer.add_blank_page(width=100, height=100)
    _commands(writer, unknown, b"q UnrecognizedOperator Q")
    with io.BytesIO() as buf:
        writer.write(buf)
        assert not verified_blank_pages(buf.getvalue(), (WPage(1, False, ()), WPage(2, False, ())))
