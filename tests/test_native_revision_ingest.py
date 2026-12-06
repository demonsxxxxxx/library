"""Exercise native archival through the upload API and its real ingest handler."""
import io
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from PIL import Image
from sqlalchemy import select

from library.config import get_settings
from library.db.engine import dispose_engine
from library.db.models import Task
from library.db.session import session_scope
from library.document_revisions.archive import RevisionArchive, _archive_path, sha256
from library.document_revisions.models import DocumentRef
from library.document_revisions.native import parse_native
from library.main import app
from library.pipelines.base import PipelineResult
from library.pipelines.docx import DocxPipeline
from library.pipelines.pdf import PdfPipeline
from library.repositories.tasks import mark_running
from library.storage import reset_storage_cache
from library.tasks.handlers.ingest_file import handle_ingest_file
from library.tasks.ingest_guard import IngestCancelled

from test_pdf_document_revision import mixed_pdf


def word_sample():
    doc = Document()
    doc.add_heading("归档校验", 1)
    doc.add_paragraph("开头 🧪")
    table = doc.add_table(3, 2)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "合并表头"
    table.cell(1, 0).merge(table.cell(2, 0)).text = "合并行"
    table.cell(1, 1).text = "表格定位-389"
    table.cell(2, 1).text = "第二行"
    image = io.BytesIO()
    Image.new("RGB", (20, 20), "blue").save(image, "PNG")
    for _ in range(2):
        doc.add_picture(io.BytesIO(image.getvalue()))
    doc.add_paragraph("长" * 80500)
    doc.add_paragraph("尾段-917")
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue(), image.getvalue()


def add_field(para, cached):
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "DOCPROPERTY PrivateFieldCode")
    para._p.append(field)
    if cached is not None:
        for part in cached:
            field.append(para.add_run(part)._r)


@pytest.mark.parametrize("has_cache", [True, False])
def test_simple_fields_in_body_and_table(tmp_path, has_cache):
    doc = Document()
    p = doc.add_heading("金额：", 1)
    add_field(p, ["12", "3"] if has_cache else None)
    p.add_run(" 元")
    cell = doc.add_table(1, 1).cell(0, 0).paragraphs[0]
    cell.add_run("数量：")
    add_field(cell, ["4", "2"])
    cell.add_run(" 箱")
    buffer = io.BytesIO()
    doc.save(buffer)
    data = buffer.getvalue()
    src = DocumentRef(file_id="f", entry_id="e", sha256=sha256(data))
    ref = parse_native(data, document=src, filename="fields.docx", format="docx").publish(RevisionArchive(tmp_path))
    rev = RevisionArchive(tmp_path).read(ref, allowed={ref})
    assert rev.content.startswith("# 金额：" + ("123" if has_cache else "") + " 元")
    assert "PrivateFieldCode" not in rev.content
    assert rev.tables[0].grid.cells[0].text == "数量：42 箱"
    assert rev.find_literal("数量：42 箱").hits[0].locator.table == 1
    if has_cache:
        assert rev.find_literal("123").hits[0].locator.paragraph == 1
        assert rev.manifest.status == "parsed"
    else:
        assert rev.manifest.status == "partial"
        assert "simple_field_display_unavailable" in rev.manifest.coverage.warnings


def test_word_archive_round_trip_and_table_integrity(tmp_path):
    data, png = word_sample()
    doc = DocumentRef(file_id="file", entry_id="entry", sha256=sha256(data))
    def publish():
        return parse_native(data, document=doc, filename="sample.docx", format="docx").publish(RevisionArchive(tmp_path))
    ref, newer = publish(), publish()
    assert ref != newer
    archive = RevisionArchive(tmp_path)
    rev = archive.read(ref, allowed={ref})
    assert rev.content.startswith("# 归档校验") and rev.content.endswith("尾段-917")
    hit, = rev.find_literal("尾段-917").hits
    assert hit.locator.paragraph == 6 and archive.read_hit(ref, hit, allowed={ref}) == hit
    assert rev.find_literal("表格定位-389").hits[0].locator.table == 1
    assert rev.manifest.coverage.units == "document" and rev.manifest.status == "partial"
    assert rev.manifest.coverage.warnings == ("image_preserved_not_transcribed",)
    asset, = rev.manifest.assets
    assert asset.mime == "image/png" and rev.content.count("kb-asset://" + asset.asset_id) == 2
    assert archive.read_asset(ref, asset.asset_id, allowed={ref}) == png
    table, = rev.tables
    assert [(c.rowspan,c.colspan) for c in table.grid.cells if "合并" in c.text] == [(1,2),(2,1)]
    with pytest.raises(PermissionError):
        archive.read(ref, allowed={newer})
    with pytest.raises(ValueError, match="checksum"):
        parse_native(data+b"x", document=doc, filename="sample.docx", format="docx")
    sidecar = _archive_path(tmp_path / "document-revisions" / str(newer.revision_id) / "tables" / "table-1.json")
    sidecar.write_bytes(b"{}")
    with pytest.raises(ValueError, match="table checksum"):
        archive.read(newer, allowed={newer})
    assert archive.read(ref, allowed={ref}).content == rev.content


@pytest.mark.asyncio
@pytest.mark.parametrize(("damaged_history", "native_ocr"), [(False, False), (True, False), (False, True)])
async def test_uploads_publish_before_summary_and_delivery_retry_reuses_revision(tmp_path, monkeypatch,
                                                                                damaged_history, native_ocr):
    calls = []
    def recognize_page(data, page):
        calls.append(page)
        return "ocr", "SCAN-VERIFY-8127"
    monkeypatch.setattr("library.document_revisions.local_pdf_ocr.read_page", recognize_page)
    monkeypatch.setenv("PDF_REVISION_APPLE_VISION_ENABLED", str(native_ocr))
    for key, val in dict(LIBRARY_HOME=str(tmp_path), DB_BACKEND="sqlite", STORAGE_BACKEND="local",
            LLM_DEFAULT_API_KEY="fixture", WORKER_ENABLED="false", DOCUMENT_REVISION_INGEST_ENABLED="true").items():
        monkeypatch.setenv(key, val)
    await dispose_engine()
    get_settings.cache_clear()
    reset_storage_cache()
    async def summary(self, **kwargs):
        raise RuntimeError("summary unavailable")
    async def ok(self, **kwargs):
        return PipelineResult(summary="test summary only", description={}, kind="text", extra=None,
                              entry_extra=None, entry_catalog_path=None)
    archive = RevisionArchive(tmp_path)
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local",
        ) as client:
            for fmt, data, pipeline in [("docx", word_sample()[0], DocxPipeline), ("pdf", mixed_pdf(), PdfPipeline)]:
                if damaged_history and fmt != "docx":
                    continue  # Table-sidecar corruption is covered on the format that emitted it.
                name = f"sample.{fmt}"
                response = await client.post("/v1/upload", params={"remote_path": "/"+name},
                    files={"file": (name,data,"application/pdf" if fmt=="pdf" else
                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
                assert response.status_code == 201, response.text
                ids = response.json()
                doc = DocumentRef(file_id=ids["file_id"],entry_id=ids["entry_id"],sha256=sha256(data))
                assert not archive.versions(doc)
                async with session_scope() as db:
                    task, = [t for t in (await db.scalars(select(Task).where(Task.kind=="ingest_file"))).all()
                             if t.payload.get("file_id")==doc.file_id]
                    now = datetime.now(timezone.utc)
                    await mark_running(db, ids=[task.id], now=now, lease_until=now+timedelta(minutes=5), worker_id="test")
                    await db.commit()
                delivery = dict(file_id=doc.file_id, _task_id=task.id, _task_owner="test")
                with pytest.raises(IngestCancelled):
                    await handle_ingest_file({**delivery, "_task_owner":"not-the-owner"})
                assert not archive.versions(doc)
                history = set()
                if damaged_history:
                    old = parse_native(data, document=doc, filename=name, format=fmt).publish(archive, "old-task")
                    history.add(old)
                    old_dir = _archive_path(tmp_path / "document-revisions" / str(old.revision_id))
                    (old_dir / "tables/table-1.json").write_bytes(b"damaged")
                    old_snapshot = {p.relative_to(old_dir): p.read_bytes() for p in old_dir.rglob("*") if p.is_file()}
                monkeypatch.setattr(pipeline, "run", summary)
                with pytest.raises(RuntimeError, match="summary unavailable"):
                    await handle_ingest_file(delivery)
                ref, = set(archive.versions(doc)) - history
                if damaged_history:
                    assert old_snapshot == {p.relative_to(old_dir): p.read_bytes() for p in old_dir.rglob("*") if p.is_file()}
                    with pytest.raises(ValueError, match="table checksum"):
                        archive.read(old, allowed={old})
                    # A corrupt matching delivery must NOT be reused or silently replaced.
                    sidecar = _archive_path(tmp_path / "document-revisions" / str(ref.revision_id) / "tables/table-1.json")
                    good = sidecar.read_bytes()
                    sidecar.write_bytes(b"damaged")
                    with pytest.raises(ValueError, match="table checksum"):
                        await handle_ingest_file(delivery)
                    assert set(archive.versions(doc)) == history | {ref}
                    sidecar.write_bytes(good)
                monkeypatch.setattr(pipeline, "run", ok)
                await handle_ingest_file(delivery)
                assert set(archive.versions(doc)) == history | {ref}
                rev = RevisionArchive(tmp_path).read(ref, allowed={ref})
                assert rev.manifest.delivery_id == task.id and rev.manifest.parser.name == "library-native"
                marker = "尾段-917" if fmt == "docx" else "RETENTION-KEY-6304"
                assert len(rev.find_literal(marker).hits) == 1 and "test summary only" not in rev.content
                if fmt == "pdf":
                    assert rev.find_literal(marker).hits[0].locator.page == 3
                    assert rev.manifest.coverage.failed == (() if native_ocr else (2,))
                    assert rev.manifest.coverage.image_count > 0
                    assert calls == ([2] if native_ocr else [])
                    if native_ocr:
                        assert rev.find_literal("SCAN-VERIFY-8127").hits[0].locator.page == 2
                original = await client.get(f"/v1/file-entries/{doc.entry_id}/content")
                assert original.content == data
    finally:
        await dispose_engine()
        get_settings.cache_clear()
        reset_storage_cache()
