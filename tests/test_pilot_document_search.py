"""Use real native archives, SQLite, ingestion, and HTTP. No external models."""
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import update

from library.agent.tools import ToolContext
from library.agent.tools.recall_knowledge import recall_knowledge
from library.config import get_settings
from library.db.engine import dispose_engine
from library.db.models import File, FileEntry, Folder, revision_passages
from library.db.session import session_scope
from library.document_revisions.passages import read_passage, search_passages
from library.main import app
from library.pipelines.base import PipelineResult
from library.pipelines.docx import DocxPipeline
from library.pipelines.pdf import PdfPipeline
from library.storage import reset_storage_cache
from library.tasks.handlers.ingest_file import handle_ingest_file

from test_native_revision_ingest import word_sample
from test_pdf_document_revision import mixed_pdf
from test_word_revision_recall import _manifest, _read


@pytest.fixture
async def pilot(tmp_path, monkeypatch):
    options = dict(
        LIBRARY_HOME=str(tmp_path), DB_BACKEND="sqlite", STORAGE_BACKEND="local",
        LLM_DEFAULT_API_KEY="fixture", WORKER_ENABLED="false", SEMANTIC_RECALL_ENABLED="false",
        DOCUMENT_INGEST_PARSER="configured", OFFICE_INGEST_PARSER="library", PDF_INGEST_PARSER="library",
        DOCUMENT_REVISION_INGEST_ENABLED="true", WORD_REVISION_RECALL_ENABLED="true",
        PDF_REVISION_RECALL_ENABLED="true", PDF_REVISION_APPLE_VISION_ENABLED="false",
        PILOT_DOCUMENT_SEARCH_ENABLED="true",
    )
    for key, value in options.items():
        monkeypatch.setenv(key, value)

    async def summary(self, **kwargs):
        return PipelineResult(summary="Label only", description={"coverage": {"indexed_partial": True}},
                              kind="text", extra=None, entry_extra=None, entry_catalog_path=None)

    monkeypatch.setattr(DocxPipeline, "run", summary)
    monkeypatch.setattr(PdfPipeline, "run", summary)
    await dispose_engine()
    get_settings.cache_clear()
    reset_storage_cache()
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            yield client
    finally:
        await dispose_engine()
        get_settings.cache_clear()
        reset_storage_cache()


async def upload(client, word=True):
    name = "原件.docx" if word else "Appendix.pdf"
    mime = ("application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            if word else "application/pdf")
    data = word_sample()[0] if word else mixed_pdf()
    path = ("/星澜工程/验收_50%/" if word else "/其他工程/") + name
    response = await client.post("/v1/upload", params={"remote_path": path}, files={"file": (name, data, mime)})
    assert response.status_code == 201, response.text
    ids = response.json()
    await handle_ingest_file({"file_id": ids["file_id"]})
    return ids


async def hits(client, q):
    res = await client.get("/v1/search", params={"q": q})
    assert res.status_code == 200, res.text
    entries = res.json()["entries"]
    assert all("description" not in e and "summary" not in e and "body" not in e for e in entries)
    return [e["entry_id"] for e in entries]


@pytest.mark.asyncio
async def test_project_search_after_native_upload(pilot):
    word = await upload(pilot)
    pdf = await upload(pilot, word=False)
    for term in ["原件", "星澜工程", r"星澜工程\验收_50%\原件", "尾段-917", "表格定位-389",
                 "星澜工程 表格定位-389 尾段-917", "验收_50% 原件 尾段"]:
        assert await hits(pilot, term) == [word["entry_id"]], term
    assert await hits(pilot, "其他工程 retention-key-6304") == [pdf["entry_id"]]
    assert not await hits(pilot, "星澜工程 RETENTION-KEY-6304")
    assert not await hits(pilot, "其他工程 尾段-917")
    assert not await hits(pilot, "验收_5_%")
    assert not await hits(pilot, "表格定位%389")
    assert not await hits(pilot, "SCAN-VERIFY-8127")  # OCR is off.
    assert len(await hits(pilot, "Label only")) == 2
    for q in ["x" * 257, " ".join(map(str, range(17))), "bad\x00value"]:
        assert (await pilot.get("/v1/search", params={"q": q})).status_code == 422


@pytest.mark.asyncio
async def test_native_table_quote_is_verified_and_reopenable(pilot):
    ids = await upload(pilot)
    marker = "表格定位-389"
    async with session_scope() as db:
        entry = await db.get(FileEntry, ids["entry_id"])
        file = await db.get(File, ids["file_id"])
        assert file.description["coverage"]["indexed_partial"] is True
        hit, = await search_passages(db, [marker], 5)
        args = hit["revision_read"]
        segment = read_passage(entry, file, args, {})
        assert marker in segment.text
        evidence = segment.extras["revision_evidence"]
        assert evidence["locator"] == {"type": "docx", "table": 1}
        start = evidence["content_range"][0] + segment.text.index(marker)
        result = await _read(db, entry, [args])
        manifest, err = _manifest(entry, result, [dict(
            quote=marker, revision_id=args["revision_id"], source_map_id=args["source_map_id"],
        )])
        assert err is None and manifest, err
    route = (f"/v1/file-entries/{ids['entry_id']}/word-evidence/"
             f"{args['revision_id']}/{args['source_map_id']}")
    res = await pilot.get(route, params={"source_range": f"{start}:{start + len(marker)}"})
    assert res.status_code == 200, res.text
    assert res.json()["quote"] == marker


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["sha", "revision", "deleted", "folder", "lifecycle", "status", "off"])
async def test_do_not_search_stale_or_disabled_passages(pilot, invalid, monkeypatch):
    ids = await upload(pilot)
    assert await hits(pilot, "尾段-917") == [ids["entry_id"]]
    async with session_scope() as db:
        entry = await db.get(FileEntry, ids["entry_id"])
        file = await db.get(File, ids["file_id"])
        if invalid == "sha":
            await db.execute(update(revision_passages).values(source_sha="a"*64))
        elif invalid == "revision":
            await db.execute(update(revision_passages).values(revision_id="expired"))
        elif invalid == "deleted":
            entry.deleted_at = datetime.now(timezone.utc)
        elif invalid == "folder":
            folder = await db.get(Folder, entry.folder_id)
            parent = await db.get(Folder, folder.parent_id)
            parent.deleted_at = datetime.now(timezone.utc)
        elif invalid == "lifecycle":
            entry.lifecycle = "archived"
        elif invalid == "status":
            file.ingest_status = "failed"
        else:
            monkeypatch.setenv("WORD_REVISION_RECALL_ENABLED", "false")
            get_settings.cache_clear()
        await db.commit()
    assert not await hits(pilot, "尾段-917")


@pytest.mark.asyncio
async def test_pilot_off_keeps_native_archive_unbound(pilot, monkeypatch):
    monkeypatch.setenv("PILOT_DOCUMENT_SEARCH_ENABLED", "false")
    get_settings.cache_clear()
    ids = await upload(pilot)
    assert await hits(pilot, "原件") == [ids["entry_id"]]
    assert not await hits(pilot, "尾段-917")
    async with session_scope() as db:
        file = await db.get(File, ids["file_id"])
        assert "revision_id" not in file.description["coverage"]


@pytest.mark.asyncio
async def test_agent_project_scope_and_source_reads(pilot):
    ids = await upload(pilot)
    await upload(pilot, word=False)
    ctx = ToolContext(session_id="fixture", conversation_id="fixture")
    async with session_scope() as db:
        result = await recall_knowledge(db, ctx, {"text": "星澜工程 表格定位-389", "limit": 1})
        assert result["candidate_entry_ids"] == result["verify_entry_ids"] == [ids["entry_id"]]
        assert not result["notes"] and not result["expansion_entry_ids"]
        entry = await db.get(FileEntry, ids["entry_id"])
        hit, = result["entries"]
        assert hit["folder_path"] == "/星澜工程/验收_50%"
        read = await _read(db, entry, [hit["revision_read"]])
        assert "表格定位-389" in read["results"][0]["reads"][0]["text"]
        common = await recall_knowledge(db, ctx, {"text": "星澜工程 Label"})
        assert common["candidate_entry_ids"] == [ids["entry_id"]]
        outside = await recall_knowledge(db, ctx, {"text": "星澜工程 RETENTION-KEY-6304"})
        assert not outside["entries"] and not outside["verify_entry_ids"]
        unscoped = await recall_knowledge(db, ctx, {"text": ["星澜工程", "RETENTION-KEY-6304"]})
        assert "project_folder_id" not in unscoped and len(unscoped["entries"]) == 1


@pytest.mark.asyncio
async def test_duplicate_project_names_need_clarification(pilot):
    await upload(pilot)
    pdf = await upload(pilot, word=False)
    ctx = ToolContext(session_id="fixture", conversation_id="fixture")
    async with session_scope() as db:
        other = await db.get(FileEntry, pdf["entry_id"])
        db.add(Folder(name="星澜工程", parent_id=other.folder_id))
        await db.commit()
        result = await recall_knowledge(db, ctx, {"text": "星澜工程 尾段-917"})
        assert not result["ok"] and "Multiple folders" in result["error"]
