"""Upload, parse once, archive, feed the actual summary boundary, and retry."""
import json
import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from library.config import get_settings
from library.db.engine import dispose_engine
from library.db.models import File, Task
from library.db.session import session_scope
from library.document_revisions import ingest
from library.document_revisions.archive import RevisionArchive, sha256
from library.document_revisions.models import DocumentRef
from library.document_revisions.sharded_ingest import checkpoint_path
from library.document_revisions.weknora import WEKNORA_COMMIT, WeKnoraBuiltin
from library.llm.types import ChatResponse, TokenUsage
from library.main import app
from library.pipelines import pdf as pdf_module
from library.repositories.tasks import mark_running
from library.storage import reset_storage_cache
from library.tasks.handlers.ingest_file import handle_ingest_file
from library.tasks.handlers.prune import handle_prune
from test_pdf_document_revision import frozen_export, mixed_pdf


async def test_encrypted_pdf_ingest_cancels_without_attempting_parse(tmp_path, monkeypatch):
    from io import BytesIO

    from pypdf import PdfWriter

    from library.tasks.runner import TaskRunner

    for key, value in dict(LIBRARY_HOME=str(tmp_path), STORAGE_BACKEND="local", DB_BACKEND="sqlite",
            WORKER_ENABLED="false", LLM_DEFAULT_API_KEY="fixture", PDF_INGEST_PARSER="weknora-builtin",
            PDF_INGEST_SHARDING_ENABLED="false").items():
        monkeypatch.setenv(key, value)

    def forbidden(*_args, **_kwargs):
        pytest.fail("encrypted original sent to parser")

    monkeypatch.setattr(WeKnoraBuiltin, "__call__", forbidden)
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.encrypt("fixture password")
    output = BytesIO()
    writer.write(output)
    get_settings.cache_clear()
    reset_storage_cache()
    await dispose_engine()
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://fixture") as http:
            r = await http.post("/v1/upload", params={"remote_path": "/encrypted.pdf"},
                                files={"file": ("encrypted.pdf", output.getvalue(), "application/pdf")})
            assert r.status_code == 201
            file_id = r.json()["file_id"]
            async with session_scope() as db:
                task, = (await db.scalars(select(Task).where(Task.kind == "ingest_file"))).all()
                now = datetime.now(timezone.utc)
                await mark_running(db, ids=[task.id], now=now, lease_until=now+timedelta(minutes=5), worker_id="test")
                await db.commit()
            await TaskRunner()._process(task.id, "test")
            async with session_scope() as db:
                ended = await db.get(Task, task.id)
                assert (ended.status, ended.last_error) == ("cancelled", "encrypted_document_skipped")
                file = await db.get(File, file_id)
                assert file.ingested_at is None and file.deleted_at is None
    finally:
        await dispose_engine()
        get_settings.cache_clear()
        reset_storage_cache()


async def test_prune_removes_only_expired_terminal_pdf_checkpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARY_HOME", str(tmp_path))
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("WORKER_ENABLED", "false")
    monkeypatch.setenv("LLM_DEFAULT_API_KEY", "fixture")
    get_settings.cache_clear()
    await dispose_engine()
    now = datetime.now(timezone.utc)
    checkpoints = {
        "cancelled-pdf": ("cancelled", now - timedelta(days=3)),
        "dead-pdf": ("dead", now - timedelta(days=3)),
        "recent-dead": ("dead", now),
        "retry-pdf": ("pending", None),
        "running-pdf": ("running", None),
    }
    try:
        async with app.router.lifespan_context(app):
            async with session_scope() as db:
                for task_id, (status, finished) in checkpoints.items():
                    db.add(Task(id=task_id, kind="ingest_file", payload={}, status=status,
                                scheduled_at=now, created_at=now, finished_at=finished))
                    dest = checkpoint_path(tmp_path, task_id)
                    dest.mkdir(parents=True)
                    (dest / "settings.json").write_text("{}", encoding="utf-8")
                await db.commit()
            await handle_prune({"targets": ["tasks"], "retention_days": {"tasks": 2}})
            async with session_scope() as db:
                for task_id in checkpoints:
                    preserved = task_id not in {"dead-pdf", "cancelled-pdf"}
                    assert checkpoint_path(tmp_path, task_id).exists() == preserved
                    assert ((await db.get(Task, task_id)) is not None) == preserved
    finally:
        await dispose_engine()
        get_settings.cache_clear()
        reset_storage_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixture", "live", "misconfigured", "chunked", "paddle", "sharded"])
async def test_weknora_replaces_ingest_extraction(tmp_path, monkeypatch, mode):
    python = os.environ.get("LIBRARY_TEST_WEKNORA_PYTHON", "")
    source = os.environ.get("LIBRARY_TEST_WEKNORA_SOURCE", "")
    if mode == "live" and not (python and source):
        pytest.skip("supply the pinned local W installation for live ingest")
    for key, value in dict(LIBRARY_HOME=str(tmp_path), STORAGE_BACKEND="local", DB_BACKEND="sqlite",
            WORKER_ENABLED="false", LLM_DEFAULT_API_KEY="fixture", PDF_INGEST_PARSER="weknora-builtin",
            DOCUMENT_REVISION_INGEST_ENABLED="false", PDF_REVISION_VIEWER_ENABLED="false",
            PDF_REVISION_WEKNORA_SOURCE=source or "fixture", PDF_REVISION_PADDLE_OCR_ENABLED=str(mode == "paddle"),
            PDF_REVISION_PADDLE_OCR_ENDPOINT="https://ocr.example.invalid/layout-parsing",
            PDF_INGEST_SHARDING_ENABLED=str(mode == "sharded"), PDF_INGEST_SHARD_MAX_PAGES="2",
            PDF_REVISION_WEKNORA_PYTHON="" if mode == "misconfigured" else python or "fixture").items():
        monkeypatch.setenv(key, value)
    calls, prompts = [], []
    real = WeKnoraBuiltin.__call__
    def parse(self, data):
        calls.append(len(data))
        if mode == "sharded":
            import io
            from pypdf import PdfReader
            from library.document_revisions.weknora import WExport

            pages = PdfReader(io.BytesIO(data)).pages
            if len(calls) == 2:
                raise RuntimeError("test shard interruption")
            content = ""
            blocks = []
            for n, page in enumerate(pages, 1):
                text = page.extract_text() or ""
                if text.strip():
                    blocks.append({"start": len(content), "end": len(content) + len(text),
                                   "locator": {"type": "pdf", "page": n}})
                    content += text
            return WExport.model_validate({
                "source_sha256": sha256(data), "parser_commit": WEKNORA_COMMIT,
                "runtime_versions": {}, "has_native_text": [bool(p.extract_text().strip()) for p in pages],
                "document": {"content": content, "images": {}, "source_blocks": blocks,
                             "metadata": {"page_count": len(pages), "scanned_page_count": 0,
                                          "text_page_count": len(pages), "image_source_types": "{}"}},
            })
        return real(self, data) if mode == "live" else frozen_export(data)
    def forbidden(*_args, **_kwargs):
        pytest.fail("legacy/native extractor invoked with component selected")
    monkeypatch.setattr(WeKnoraBuiltin, "__call__", parse)
    monkeypatch.setattr(ingest, "parse_native", forbidden)
    monkeypatch.setattr(pdf_module.PdfPipeline, "run", forbidden)
    monkeypatch.setattr(pdf_module, "_ocr_pdf_pages", forbidden)
    ocr_calls = []
    if mode == "paddle":
        async def post(request, **_kwargs):
            import base64
            import io
            from pypdf import PdfReader
            from test_pdf_document_revision import SCAN_TEXT

            assert str(request.url) == "https://ocr.example.invalid/layout-parsing"
            body = json.loads(request.content)
            assert body.keys() == {"file", "fileType", "visualize", "restructurePages"}
            assert body["fileType"] == 0 and not body["restructurePages"] and not body["visualize"]
            pages = PdfReader(io.BytesIO(base64.b64decode(body["file"], validate=True))).pages
            assert len(pages) == 1 and not pages[0].extract_text().strip()
            ocr_calls.append(1)
            return httpx.Response(200, request=request, json={"errorCode": 0, "result": {
                "dataInfo": {"numPages": 1}, "layoutParsingResults": [{"markdown": {"text": SCAN_TEXT},
                    "prunedResult": {"width": 612, "height": 792, "parsing_res_list": [
                        {"block_label": "text", "block_content": SCAN_TEXT, "block_bbox": [1, 2, 600, 100]},
                    ]},
                }],
            }})
        monkeypatch.setattr(httpx.AsyncClient, "send", _mock_ocr_send(httpx.AsyncClient.send, post))
    if mode == "chunked":
        monkeypatch.setattr(pdf_module, "MAX_PAGES", 1)
    class Summary:
        async def complete(self, request):
            parts = [m.content if isinstance(m.content, str) else "".join(b.text for b in m.content)
                     for m in request.messages]
            prompts.append("\n".join(parts))
            if len(prompts) == 1:
                raise RuntimeError("test summary interruption")
            return ChatResponse(text="<summary>fixture result</summary>", tool_calls=[],
                                stop_reason="end_turn", usage=TokenUsage())
    def client(profile):
        assert profile == "ingest"  # parse and image handling must not acquire a vision client
        return Summary()
    monkeypatch.setattr(pdf_module, "get_chat_client", client)
    get_settings.cache_clear()
    reset_storage_cache()
    await dispose_engine()
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://fixture") as http:
            data = mixed_pdf()
            r = await http.post("/v1/upload", params={"remote_path":"/mixed.pdf"},
                                files={"file":("mixed.pdf",data,"application/pdf")})
            assert r.status_code == 201, r.text
            ids = r.json()
            doc = DocumentRef(file_id=ids["file_id"], entry_id=ids["entry_id"], sha256=sha256(data))
            archive = RevisionArchive(tmp_path)
            async with session_scope() as db:
                task, = (await db.scalars(select(Task).where(Task.kind=="ingest_file"))).all()
                now = datetime.now(timezone.utc)
                await mark_running(db, ids=[task.id], now=now, lease_until=now+timedelta(minutes=5), worker_id="test")
                await db.commit()
            payload = {"file_id":doc.file_id,"_task_id":task.id,"_task_owner":"test"}
            if mode == "misconfigured":
                with pytest.raises(ValueError, match="WeKnora ingest requires"):
                    await handle_ingest_file(payload)
                assert not calls and not prompts and not archive.versions(doc)
                async with session_scope() as db:
                    assert (await db.get(File, doc.file_id)).ingest_status == "failed"
                return
            if mode == "sharded":
                with pytest.raises(RuntimeError, match="shard interruption"):
                    await handle_ingest_file(payload)
                assert not prompts and not archive.versions(doc)
                assert len(list(checkpoint_path(tmp_path, task.id).glob("part-*/ready.json"))) == 1
            with pytest.raises(RuntimeError, match="summary interruption"):
                await handle_ingest_file(payload)
            ref, = archive.versions(doc)
            await handle_ingest_file(payload)
            rev = archive.read(ref, allowed={ref})
            assert rev.manifest.parser.version == WEKNORA_COMMIT and rev.manifest.delivery_id == task.id
            assert len(calls) == (3 if mode == "sharded" else 1) and archive.versions(doc) == [ref]
            if mode == "sharded":
                assert calls[1] == calls[2]
                assert not checkpoint_path(tmp_path, task.id).exists()
            assert len(prompts) == (3 if mode == "chunked" else 2) and prompts[0] == prompts[1]
            for marker, page in [("GRID-REF-5281",1), ("RETENTION-KEY-6304",3)]:
                assert rev.find_literal(marker).hits[0].locator.page == page
                assert marker in prompts[1].split(f"### Page {page}\n")[1].split("### Page ")[0]
            if mode == "paddle":
                assert len(ocr_calls) == 1  # the same delivery's summary retry must not call OCR again
                assert rev.manifest.coverage.pages[1].engine == "paddle_ocr"
                assert rev.find_literal("SCAN-VERIFY-8127").hits[0].locator.page == 2
                assert "SCAN-VERIFY-8127" in prompts[-1]
            else:
                assert "SCAN-VERIFY-8127" not in prompts[-1]
                assert "### Page 2\n[No verified transcription" in prompts[1]
            assert "kb-asset://" not in prompts[-1]
            async with session_scope() as db:
                file = await db.get(File, doc.file_id)
                assert file.ingest_status == "done" and file.summary == "fixture result" and file.kind == "text"
                coverage = file.description["coverage"]
                assert coverage["revision_id"] == str(ref.revision_id) and coverage["parser"] == rev.manifest.parser.name
                assert coverage["indexed_partial"] and coverage["total_pages"] == 3
                assert coverage["indexed_pages"] == (3 if mode == "paddle" else 2)
                assert coverage["failed_pages"] == ([] if mode == "paddle" else [2])
                assert coverage["partial_pages"] == ([1, 2, 3] if mode == "paddle" else [1, 3])
                assert [s["anchor"]["value"] for s in file.description["sections"]] == (
                    ["1", "2", "3"] if mode == "paddle" else ["1", "3"])
                quote = "RETENTION-KEY-6304"
                hit, = rev.find_literal(quote).hits
                assert hit.locator.page == 3
                assert archive.read_hit(ref, hit, allowed={ref}) == hit
    finally:
        await dispose_engine()
        get_settings.cache_clear()
        reset_storage_cache()


def _mock_ocr_send(original, handler):
    async def send(client, request, **kwargs):
        if request.url.host == "ocr.example.invalid":
            response = await handler(request)
            await response.aread()
            return response
        return await original(client, request, **kwargs)
    return send
