"""User-selected endpoint: import -> on-demand recognition -> verify original page."""
import httpx
import pytest
from PIL import Image
from io import BytesIO
from pathlib import Path
import json
from library.api import routes_pdf_revisions as api
from library.config import Settings, VisionDestination, get_settings
from library.document_revisions.archive import RevisionArchive, sha256
from library.document_revisions.models import DocumentRef
from library.document_revisions.layout import Layout
from library.db.engine import dispose_engine
from library.storage import reset_storage_cache
from library.main import app
from test_pdf_document_revision import FIXTURES, frozen_export, mixed_pdf


async def test_long_pdf_keeps_text_without_starting_layout(tmp_path, monkeypatch):
    from types import SimpleNamespace

    pdf = mixed_pdf()
    doc = DocumentRef(entry_id="e", file_id="f", sha256=sha256(pdf))
    native = frozen_export(pdf)
    # Stand-in for a long worker reply; the real 200-page worker is tested separately.
    extra = 197
    native.has_native_text.extend([False] * extra)
    native.document.metadata.text_page_count += extra
    native.document.metadata.page_count = 200
    handle = SimpleNamespace(size_bytes=len(pdf), sha256=doc.sha256, display_name="long.pdf")

    async def source(_):
        async def stream():
            yield pdf

        handle.stream = stream()
        return doc, handle

    settings = Settings(
        _env_file=None, library_home=str(tmp_path), pdf_revision_viewer_enabled=True,
        pdf_revision_weknora_python="fixture", pdf_revision_weknora_source="fixture",
        pdf_revision_docling_python="fixture", pdf_revision_hf_cache="fixture",
    )
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setattr(api, "_source", source)
    monkeypatch.setattr(api, "WeKnoraBuiltin", lambda *_: lambda _: native)
    monkeypatch.setattr(api, "local_layout", lambda *_: pytest.fail("layout limit must be checked first"))
    created = await api.recognize("e", api.BuildOptions())
    viewed = await api.view("e", created["revision_id"])
    assert viewed["layout"].warning == "layout_page_limit"
    assert not viewed["layout"].complete
    assert viewed["coverage"].total == 200
    assert any("RETENTION-KEY-6304" in segment["text"] for segment in viewed["segments"])


def test_visual_grant_binds_original_and_destination(monkeypatch):
    doc = DocumentRef(entry_id="e", file_id="f", sha256="a" * 64)
    dest = VisionDestination(provider="openai-compatible", model="fixture", base_url="http://127.0.0.1:1234/v1")
    s = Settings(_env_file=None, pdf_revision_viewer_enabled=True, pdf_revision_vision_grants={doc.sha256: dest},
                 llm_vision_model=dest.model, llm_vision_provider=dest.provider, llm_vision_base_url=dest.base_url)
    monkeypatch.setattr(api, "get_settings", lambda: s)
    assert api._allowed(doc)
    assert not api._allowed(doc.model_copy(update={"sha256": "b" * 64}))
    s.llm_vision_base_url = "http://127.0.0.1:1235/v1"
    assert not api._allowed(doc)


@pytest.mark.parametrize("when,expected_sends", [("wait", 0), ("retry", 1)])
async def test_visual_permission_checked_at_transport_boundary(monkeypatch, when, expected_sends):
    import asyncio
    from types import SimpleNamespace
    from openai import AsyncOpenAI, APIConnectionError
    from library.provider_clients import _check_ingest_request
    from library.document_revisions.pdf import VisionRequest

    doc = DocumentRef(entry_id="entry", file_id="file", sha256=sha256(b"source"))
    grant = VisionDestination(provider="openai-compatible", model="fixture", base_url="https://fixture.invalid/v1")
    settings = Settings(_env_file=None, pdf_revision_viewer_enabled=True, pdf_revision_vision_grants={doc.sha256:grant},
        llm_vision_provider=grant.provider, llm_vision_model=grant.model, llm_vision_base_url=grant.base_url)
    monkeypatch.setattr(api, "get_settings", lambda:settings)
    async def source(_):
        async def stream():
            yield b"source"
        return doc, SimpleNamespace(size_bytes=6, sha256=doc.sha256, stream=stream())
    monkeypatch.setattr(api, "_source", source)
    waiting, resume = asyncio.Event(), asyncio.Event()
    sent = []
    async def transport(req):
        sent.append(req.url)
        settings.pdf_revision_vision_grants.clear()
        return httpx.Response(500, json={"error":{"message":"retry"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport),event_hooks={"request":[_check_ingest_request]}) as http:
        sdk = AsyncOpenAI(api_key="fixture",base_url=grant.base_url,http_client=http,max_retries=1)
        async def complete(message, *, retry):
            waiting.set()
            await resume.wait()
            return await sdk.chat.completions.create(model="fixture", messages=[{"role":"user","content":"test"}])
        client = SimpleNamespace(complete=complete, model="fixture")
        monkeypatch.setattr(api,"get_chat_client",lambda _:client)
        call = asyncio.create_task(api._vision(doc,client,VisionRequest(model="fixture",page=1,jpeg=b"image")))
        await asyncio.wait_for(waiting.wait(), 3)
        if when == "wait":
            settings.pdf_revision_vision_grants.clear()
        resume.set()
        with pytest.raises((PermissionError, APIConnectionError)):
            await call
    assert len(sent) == expected_sends


@pytest.mark.asyncio
async def test_uploaded_pdf_dual_view_and_live_scope(tmp_path, monkeypatch):
    for key, val in dict(LIBRARY_HOME=str(tmp_path), DB_BACKEND="sqlite", STORAGE_BACKEND="local",
            LLM_DEFAULT_API_KEY="fixture", WORKER_ENABLED="false", LIBRARY_API_TOKEN="viewer-fixture",
            PDF_REVISION_VIEWER_ENABLED="true", PDF_REVISION_WEKNORA_PYTHON="fixture",
            PDF_REVISION_WEKNORA_SOURCE="fixture", PDF_REVISION_DOCLING_PYTHON="fixture",
            PDF_REVISION_HF_CACHE="fixture", PDF_REVISION_VISION_GRANTS="{}").items():
        monkeypatch.setenv(key, val)
    await dispose_engine()
    get_settings.cache_clear()
    reset_storage_cache()
    monkeypatch.setattr(api, "WeKnoraBuiltin", lambda *_: frozen_export)
    def fixture_layout(data, *_):
        assert data == mixed_pdf()
        value = json.loads((FIXTURES / "layout.json").read_bytes())
        value["source_sha256"] = sha256(data)
        return Layout.model_validate(value)

    monkeypatch.setattr(api, "local_layout", fixture_layout)
    monkeypatch.setattr(api, "get_chat_client", lambda *_: pytest.fail("unauthorized model call"))
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture",
        ) as client:
            assert (await client.get("/v1/file-entries/example/pdf-revisions")).status_code == 401
            client.headers["Authorization"] = "Bearer viewer-fixture"
            async def upload(name):
                resp = await client.post("/v1/upload", params={"remote_path": "/" + name},
                    files={"file": (name, mixed_pdf(), "application/pdf")})
                assert resp.status_code == 201, resp.text
                return "/v1/file-entries/" + resp.json()["entry_id"]
            item = await upload("one.pdf")
            other = await upload("two.pdf")
            path = item + "/pdf-revisions"
            assert (await client.get(path)).json() == {"versions": [], "vision_available": False}
            new = await client.post(path, json={"allow_vision": True})
            assert new.status_code == 201, new.text
            rid = new.json()["revision_id"]
            url = path + "/" + rid
            view = (await client.get(url)).json()
            table, = [r for r in view["layout"]["pages"][0]["regions"] if r["grid"]]
            assert (table["grid"]["rows"], table["grid"]["cols"]) == (3, 3)
            assert [c["text"] for c in table["grid"]["cells"] if c["row"] == 1] == ["North", "GRID-REF-5281", "19.625"]
            assert view["coverage"]["failed"] == [2]
            asset_id = next(s["asset_ids"][0] for s in view["segments"] if s["kind"] == "image")
            with monkeypatch.context() as scope:
                def forbidden(*_args, **_kwargs):
                    pytest.fail("page viewer must not load the full archive")

                scope.setattr(RevisionArchive, "_load", forbidden)
                meta = await client.get(url + "/meta")
                assert meta.json() == {"revision_id": rid, "total_pages": 3}
                first = (await client.get(url + "/view/1")).json()
                assert first["coverage"]["page"] == 1
                assert first["layout"]["regions"] == view["layout"]["pages"][0]["regions"]
                assert first["segments"] == [s for s in view["segments"] if s["page"] == 1]
                blank = (await client.get(url + "/view/2")).json()
                assert blank["coverage"]["status"] == "failed"
                assert all(s["kind"] == "image" for s in blank["segments"])
                assert (await client.get(url + "/view/4")).status_code == 404
                assert (await client.get(url + "/assets/" + asset_id)).status_code == 200
                page = await client.get(url + "/pages/2")
                assert page.status_code == 200 and Image.open(BytesIO(page.content)).format == "JPEG"
            assert (await client.get(url + "/pages/4")).status_code == 404
            assert (await client.get(url + "/assets/" + asset_id)).status_code == 200
            _, handle = await api._source(item.split("/")[-1])
            original_path = Path(get_settings().local_storage_root) / handle.storage_key
            original = original_path.read_bytes()
            original_path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
            try:
                for endpoint in (url, url+"/assets/"+asset_id, url+"/pages/2"):
                    assert (await client.get(endpoint)).status_code == 409
            finally:
                original_path.write_bytes(original)
            assert (await client.get(other + "/pdf-revisions/" + rid)).status_code == 404
            def broken_layout(*_):
                raise ValueError("unverified geometry")
            monkeypatch.setattr(api, "local_layout", broken_layout)
            second = (await client.post(path, json={})).json()["revision_id"]
            newer = (await client.get(path + "/" + second)).json()
            assert newer["layout"]["warning"] == "layout_failed" and newer["segments"] == view["segments"]
            assert (await client.get(path)).json()["versions"] == [second, rid]
            assert (await client.get(url)).json() == view
            get_settings().pdf_revision_viewer_enabled = False
            assert (await client.get(url)).status_code == 404
            get_settings().pdf_revision_viewer_enabled = True
            assert (await client.delete(item)).is_success
            assert (await client.get(url)).status_code == 404
    finally:
        await dispose_engine()
        get_settings.cache_clear()
        reset_storage_cache()
