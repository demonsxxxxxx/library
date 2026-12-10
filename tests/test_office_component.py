"""Synthetic Office upload -> actual handler -> verified revision, no external IO."""
import io
import os
import struct
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import httpx
import pytest
from docx import Document
from openpyxl import Workbook
from openpyxl.drawing.image import Image as WorksheetImage
from PIL import Image
from pptx import Presentation
from pptx.util import Inches

from library.config import get_settings
from library.db.engine import dispose_engine
from sqlalchemy import select

from library.db.models import File, Task
from library.repositories.tasks import mark_running
from library.db.session import session_scope
from library.document_revisions import office, weknora_office
from library.document_revisions.anydoc_source import Original
from library.document_revisions.archive import RevisionArchive, sha256
from library.document_revisions.layout import LayoutPage
from library.document_revisions.models import EMF_MIME, DocumentRef
from library.document_revisions.paddle_ocr import OcrPage
from library.main import app
from library.pipelines import _text_indexer
from library.pipelines.base import PipelineResult
from library.pipelines.docx import DocxPipeline
from library.pipelines.spreadsheet import SpreadsheetPipeline
from library.pipelines.pptx import PptxPipeline
from library.storage import reset_storage_cache
from library.tasks.handlers.ingest_file import handle_ingest_file


def sample(fmt):
    buf = io.BytesIO()
    if fmt == "docx":
        doc = Document()
        doc.add_paragraph("OfficeAnchor")
        doc.add_paragraph("repeat")
        doc.add_paragraph("repeat")
        doc.save(buf)
    elif fmt == "xlsx":
        wb = Workbook()
        ws = wb.active
        ws.title = "Test"
        for addr, value in [("A1","header"),("A2","OfficeAnchor"),("A3","OfficeAnchor")]:
            ws[addr] = value
        wb.save(buf)
    else:
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1)).text="OfficeAnchor"
        prs.save(buf)
    return buf.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["docx", "xlsx", "pptx"])
@pytest.mark.parametrize("parser", ["docling-office", "anydoc", "weknora-office-builtin"])
async def test_office_upload_with_pinned_worker(tmp_path, monkeypatch, fmt, parser):
    anydoc = parser == "anydoc"
    weknora = parser == "weknora-office-builtin"
    python = os.environ.get("LIBRARY_TEST_WEKNORA_PYTHON" if weknora else
                            "LIBRARY_TEST_ANYDOC_PYTHON" if anydoc else "LIBRARY_TEST_OFFICE_PYTHON")
    checkout = os.environ.get("LIBRARY_TEST_WEKNORA_SOURCE", "")
    if not python or (weknora and not checkout):
        pytest.skip(f"supply pinned {parser} Python for live Office test")
    for key, value in dict(LIBRARY_HOME=str(tmp_path), DB_BACKEND="sqlite", STORAGE_BACKEND="local",
            WORKER_ENABLED="false", LLM_DEFAULT_API_KEY="fixture",
            DOCUMENT_INGEST_PARSER="weknora" if weknora else "configured",
            OFFICE_INGEST_PARSER="library" if weknora else parser,
            PDF_REVISION_WEKNORA_PYTHON=python, PDF_REVISION_WEKNORA_SOURCE=checkout,
            OFFICE_DOCLING_PYTHON=python, OFFICE_ANYDOC_PYTHON=python).items():
        monkeypatch.setenv(key,value)
    retry = anydoc and fmt == "docx"
    queries = []
    async def index(body, ctx, *, kind, pipeline, coverage):
        queries.append(body)
        if retry and len(queries) == 1:
            raise RuntimeError("summary interrupted")
        assert "OfficeAnchor" in body and coverage["parser"]==parser
        if weknora and fmt != "docx":
            assert coverage["ocr_backend"] == "paddle-layout-v1"
        else:
            assert "ocr_backend" not in coverage
        return PipelineResult("test", {"coverage":coverage}, kind, None, None, None)
    monkeypatch.setattr(_text_indexer,"index_extracted_text",index)
    for cls in (DocxPipeline, SpreadsheetPipeline, PptxPipeline):
        monkeypatch.setattr(cls,"run", lambda *a,**kw:pytest.fail("legacy parser ran"))
    get_settings.cache_clear()
    reset_storage_cache()
    await dispose_engine()
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://fixture") as client:
            data = sample(fmt)
            name = "sample."+fmt
            r = await client.post("/v1/upload",params={"remote_path":"/"+name},files={"file":(name,data,"application/octet-stream")})
            assert r.status_code==201, r.text
            ids=r.json()
            archive=RevisionArchive(tmp_path)
            doc=DocumentRef(entry_id=ids["entry_id"],file_id=ids["file_id"],sha256=sha256(data))
            payload={"file_id": doc.file_id}
            if retry:
                from library.document_revisions import anydoc as adapter
                async with session_scope() as db:
                    task, = (await db.scalars(select(Task).where(Task.kind=="ingest_file"))).all()
                    now = datetime.now(timezone.utc)
                    await mark_running(db, ids=[task.id], now=now, lease_until=now+timedelta(minutes=4), worker_id="test")
                    await db.commit()
                payload.update(_task_id=task.id, _task_owner="test")
                with pytest.raises(RuntimeError, match="summary interrupted"):
                    await handle_ingest_file(payload)
                first, = archive.versions(doc)
                monkeypatch.setattr(adapter, "parse_anydoc", lambda *a, **kw: pytest.fail("retry re-extracted original"))
            await handle_ingest_file(payload)
            if retry:
                assert archive.versions(doc) == [first] and queries[0] == queries[1]
            ref,=archive.versions(doc)
            rev=archive.read(ref,allowed={ref})
            assert rev.manifest.parser.ocr_backend == ("paddle-layout-v1" if weknora and fmt != "docx" else None)
            hits=rev.find_literal("OfficeAnchor").hits
            if fmt=="xlsx" and anydoc:
                assert len(hits)==2 and all(h.locator.cell is None for h in hits)
            elif fmt=="xlsx":
                assert [(h.locator.sheet,h.locator.cell) for h in hits]==[("Test","A2"),("Test","A3")]
            elif fmt=="docx":
                assert hits[0].locator.paragraph==1
                assert all(h.locator.paragraph is None for h in rev.find_literal("repeat").hits)
            else:
                assert (hits[0].locator.slide,hits[0].locator.shape)==(1,2)
                if weknora:
                    assert not rev.find_literal("Slide number:").hits
            async with session_scope() as db:
                file=await db.get(File,doc.file_id)
                assert file.ingest_status=="done" and file.description["coverage"]["revision_id"]==str(ref.revision_id)
    finally:
        await dispose_engine()
        get_settings.cache_clear()
        reset_storage_cache()


def test_office_rejects_wrong_source_before_worker():
    doc=DocumentRef(file_id="f",entry_id="e",sha256="a"*64)
    with pytest.raises(ValueError,match="mismatched"):
        office.parse_office(b"not original", document=doc,filename="f.xlsx",format="xlsx",python="",worker=lambda *_:pytest.fail("worker ran"))


async def test_xlsx_formatting_only_cells_do_not_spend_address_budget(tmp_path, monkeypatch):
    book = Workbook()
    sheet = book.active
    sheet.title = "Changes"
    sheet["A1"] = "Permit change"
    sheet["C1"] = -0.135
    sheet["C1"].number_format = "0.0%"
    sheet["A3"] = "=1+1"  # An uncached formula has content but no verified display value.
    sheet["B2"].number_format = "0.00"
    sheet["A1048564"].number_format = "0.00"
    buf = io.BytesIO()
    book.save(buf)
    data = buf.getvalue()
    doc = DocumentRef(file_id="f", entry_id="e", sha256=sha256(data))
    content = "A: Permit change,C: -13.5%\n"
    monkeypatch.setattr(weknora_office, "run_worker", lambda *_: dict(
        fmt="xlsx", parser="ExcelParser", commit=weknora_office.WEKNORA_COMMIT, sha256=doc.sha256,
        content=content, images={}, versions={}, source_blocks=[{
            "start": 0, "end": len(content),
            "locator": {"type": "sheet", "sheet": "Changes", "row_start": 1, "row_end": 1},
        }],
    ))
    limit = 3
    budget = Original.budget

    def small_budget(self, n=1):
        budget(self, n)
        if self.units > limit:
            raise ValueError("Office address verification limit exceeded")

    monkeypatch.setattr(Original, "budget", small_budget)
    kwargs = dict(document=doc, filename="changes.xlsx", fmt="xlsx", python="", checkout="",
                  before_send=AsyncMock(), paddle=False)
    parsed = await weknora_office.parse_weknora_office(data, **kwargs)
    archive = RevisionArchive(tmp_path)
    ref = parsed.publish(archive)
    revision = archive.read(ref, allowed={ref})
    assert revision.find_literal("Permit change").hits[0].locator.cell == "A1"
    assert revision.find_literal("-13.5%").hits[0].locator.cell == "C1"
    assert not revision.find_literal("=1+1").hits
    assert not revision.manifest.coverage.failed

    limit = 2
    with pytest.raises(ValueError, match="Office address verification limit exceeded"):
        await weknora_office.parse_weknora_office(data, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("slide_number", [1, 2])
async def test_weknora_office_image_only_slide_markers_are_not_native_text(monkeypatch, slide_number):
    from PIL import Image

    image = io.BytesIO()
    Image.new("RGB", (8, 8)).save(image, format="PNG")
    image.seek(0)
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    slide.shapes.add_picture(image, Inches(1), Inches(1))
    buf = io.BytesIO()
    prs.save(buf)
    data = buf.getvalue()
    doc = DocumentRef(file_id="f", entry_id="e", sha256=sha256(data))

    def parsed_output(*_):
        return dict(fmt="pptx", parser="MarkitdownParser", commit=weknora_office.WEKNORA_COMMIT,
                    sha256=doc.sha256, content=f"<!-- Slide number: {slide_number} -->\n\n", images={})

    monkeypatch.setattr(weknora_office, "run_worker", parsed_output)
    with pytest.raises(ValueError, match="no readable Office text"):
        await weknora_office.parse_weknora_office(
            data, document=doc, filename="sample.pptx", fmt="pptx", python="", checkout="",
            before_send=lambda: pytest.fail("OCR ran"), paddle=False,
        )


@pytest.mark.parametrize("ocr_result", ["no_text", "disabled", "emf", "timeout", "invalid_layout", "missing_image"])
async def test_xlsx_images_without_ocr_text_get_metadata_summary(tmp_path, monkeypatch, ocr_result):
    image = io.BytesIO()
    Image.new("RGB", (8, 8)).save(image, format="PNG")
    image.seek(0)
    book = Workbook()
    book.active.title = "肽图"
    if ocr_result != "missing_image":
        book.active.add_image(WorksheetImage(image), "A1")
    book.create_sheet("N端缺失")
    book.create_sheet("hidden").sheet_state = "hidden"
    buf = io.BytesIO()
    book.save(buf)
    data = buf.getvalue()
    if ocr_result == "emf":
        # An original EMF is an opaque attachment; its bytes must not reach OCR.
        emf = bytearray(108)
        struct.pack_into("<II", emf, 0, 1, 88)
        struct.pack_into("<IIII", emf, 40, 0x464D4520, 0x10000, len(emf), 2)
        struct.pack_into("<IIIII", emf, 88, 14, 20, 0, 0, 20)
        out = io.BytesIO()
        with ZipFile(buf) as original, ZipFile(out, "w") as updated:
            for entry in original.namelist():
                body = original.read(entry)
                if entry == "xl/media/image1.png":
                    entry, body = "xl/media/image1.emf", emf
                elif entry.endswith(".rels"):
                    body = body.replace(b"/media/image1.png", b"/media/image1.emf")
                elif entry == "[Content_Types].xml":
                    body = body.replace(b"image/png", b"image/x-emf").replace(b'Extension="png"', b'Extension="emf"')
                updated.writestr(entry, body)
        data = out.getvalue()
    doc = DocumentRef(file_id="f", entry_id="e", sha256=sha256(data))
    monkeypatch.setattr(weknora_office, "run_worker", lambda *_: dict(
        fmt="xlsx", parser="ExcelParser", commit=weknora_office.WEKNORA_COMMIT, sha256=doc.sha256,
        content="", source_blocks=[], images={}, versions={},
    ))
    warnings = ("paddle_ocr_timeout",) if ocr_result == "timeout" else ("paddle_ocr_no_text",)
    if ocr_result == "invalid_layout":
        warnings += ("paddle_ocr_layout_missing_or_invalid",)
    report = OcrPage(layout=LayoutPage(page=1, regions=[]), warnings=warnings)

    async def recognize(assets, *, before_send):
        await before_send()
        return dict.fromkeys(assets, report)

    ocr = AsyncMock(side_effect=recognize)
    monkeypatch.setattr(weknora_office, "recognize_images", ocr)
    kwargs = dict(document=doc, filename="166E 图谱.xlsx", fmt="xlsx", python="", checkout="",
                  before_send=AsyncMock(), paddle=ocr_result != "disabled")
    if ocr_result in {"timeout", "invalid_layout", "missing_image"}:
        with pytest.raises(ValueError, match="no readable Office text"):
            await weknora_office.parse_weknora_office(data, **kwargs)
        return

    parsed = await weknora_office.parse_weknora_office(data, **kwargs)
    assert ocr.await_count == int(ocr_result == "no_text")
    assert kwargs["before_send"].await_count == ocr.await_count
    archive = RevisionArchive(tmp_path)
    ref = parsed.publish(archive)
    revision = archive.read(ref, allowed={ref})
    assert revision.manifest.coverage.failed == ()
    assert revision.manifest.status == "partial"
    assert len(revision.manifest.assets) == 1
    if ocr_result == "emf":
        asset, = revision.manifest.assets
        assert asset.mime == EMF_MIME and archive.read_asset(ref, asset.asset_id, allowed={ref}) == bytes(emf)
    assert not revision.find_literal("肽图").hits

    class Storage:
        async def get(self, key):
            assert key == "test.xlsx"
            yield data[:20]
            yield data[20:]

    monkeypatch.setenv("LIBRARY_HOME", str(tmp_path))
    get_settings.cache_clear()
    text_index = AsyncMock(side_effect=AssertionError("metadata is not extracted text"))
    monkeypatch.setattr(_text_indexer, "index_extracted_text", text_index)
    ctx = SimpleNamespace(file_id=doc.file_id, sha256=doc.sha256, storage_key="test.xlsx")
    result = await office.index_office_revision(ctx, ref, "xlsx", storage=Storage())
    assert "166E 图谱" in result.summary and "肽图" in result.summary and "N端缺失" in result.summary
    assert "1 张" in result.summary and "未识别到正文" in result.summary
    assert result.description["coverage"]["indexed_chars"] == 0
    assert result.description["coverage"]["image_count"] == 1
    assert [s["anchor"] for s in result.description["sections"]] == [
        {"unit": "sheet", "value": "肽图"}, {"unit": "sheet", "value": "N端缺失"},
    ]
    assert "N端缺失" in result.extra and "hidden" not in result.extra
    text_index.assert_not_awaited()
