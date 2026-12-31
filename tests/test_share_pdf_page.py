"""Exercise the private MCP session with real SQLite and PDFium, simulated SMB."""

import asyncio
import base64
import io
import json
from contextlib import asynccontextmanager
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image
from test_share_agent import call, request
from test_share_body import publish, store as fixture

from library.api import routes_share_index as routes
from library.config import Settings
from library.mcp_server import handle_message, run_stdio_server
from library.share_index.connector import CatalogueSession, ConnectorError
from library.share_index.service import ShareIndexer
from tools.share_agent import PageAccess, _session

store = fixture
PDF = "active/Alpha/data/报销制度.pdf"
QUERY = "报销制度在哪里？"
PAGE = "share_read_page"


@pytest.fixture
async def owner(store):
    frames = [Image.new("RGB", (180, 220), color) for color in ("red", "green", "blue")]
    fp = io.BytesIO()
    frames[0].save(fp, format="PDF", save_all=True, append_images=frames[1:])
    raw = fp.getvalue()
    digest = sha256(raw).hexdigest()
    publish(store, {PDF: (raw, 42)})
    generation, jobs = store.bodies.batch()
    [(path, size, stamp)] = jobs
    store.bodies.publish(
        (generation, [(path, size, stamp, digest, "ready", "[Page 1]\n私有补文", False)], 0, 0)
    )
    state = SimpleNamespace(read=0, finished=0, allowed=True, fault="", data=raw, login=0)

    class Wire(CatalogueSession):
        async def read_selected(self, path, size, modified):
            assert (path, size, modified) == (PDF, len(raw), 42)
            state.read += 1
            if state.fault == "missing":
                return None
            return state.data

        async def finish(self):
            if state.fault == "receipt":
                raise ConnectorError("private wire detail")
            if state.fault == "revoked":
                store.pause_grant(revoke=True)
            if state.fault == "policy":
                state.allowed = False
            state.finished += 1

    @asynccontextmanager
    async def connect(user, password):
        assert store.grant_status()[0] == "blocked"
        state.login += 1
        if state.fault == "login":
            raise ConnectorError("private wire detail")
        if state.fault == "waiting":
            state.connecting.set()
            await state.proceed.wait()
        if state.fault == "late_ready":
            store.pause_grant(revoke=True)
        yield Wire(None, None)

    def dispatch(r):
        if r.method == "GET":
            return httpx.Response(
                200,
                json={
                    "catalogue": {"source_id": store.source},
                    "sync": {"state": store.grant_status()[0]},
                },
            )
        return httpx.Response(200, json={"hits": store.search(json.loads(r.content)["query"])})

    grant = SimpleNamespace(account="fixture", open=lambda _: "fixture")
    service = ShareIndexer(
        store,
        SimpleNamespace(connect=connect),
        "fixture",
        isolated_memory=True,
        grant=grant,
        check_memory=lambda: None,
    )
    policy = PageAccess(service, lambda p, d: state.allowed and p == PDF and d == digest)
    async with httpx.AsyncClient(
        base_url="http://test", transport=httpx.MockTransport(dispatch)
    ) as client:

        def session(pages=policy):
            return _session(
                client, store.path, store.source, store.bodies.plan, lambda *_: False, pages=pages
            )

        with session() as s:
            (hit,) = (await call(s, "share_search", query=QUERY))["hits"]
            assert hit["page_readable"] and not hit["readable"]
            yield s, hit["id"], state, session


async def test_page_stdio_reopen_and_revoke(owner, store):
    s, key, state, _ = owner
    batch = [
        {"jsonrpc": "2.0", "id": 0, "method": "tools/list"},
        request(PAGE, candidate_id=key, page=2),
    ]
    output = io.StringIO()
    assert (
        await run_stdio_server(
            stdin=io.StringIO("".join(json.dumps(r) + "\n" for r in batch)),
            stdout=output,
            session_tools=s,
        )
        == 0
    )
    replies = {v["id"]: v["result"] for v in map(json.loads, output.getvalue().splitlines())}
    assert {t["name"] for t in replies[0]["tools"]} == {"share_search", "share_read", PAGE}
    assert not replies[1]["isError"], replies[1]["content"][0]
    text, image = replies[1]["content"]
    meta = json.loads(text["text"])
    assert meta["page"] == 2 and meta["candidate_id"] == key
    assert image["mimeType"] == "image/jpeg" and image["type"] == "image"
    picture = Image.open(io.BytesIO(base64.b64decode(image["data"], validate=True)))
    red, green, blue = picture.getpixel((100, 100))
    assert max(picture.size) == 1400 and green > max(red, blue)
    assert "私有补文" not in output.getvalue() and PDF not in output.getvalue()
    eid = meta["evidence_id"]
    assert await s.verify([(eid, "私有补文")]) is None
    assert await s.verify_page(eid, 1) is None
    assert await s.verify_page(eid, 2) == dict(
        path=PDF, digest=sha256(state.data).hexdigest(), page=2
    )
    assert state.read == state.finished == 2
    store.pause_grant(revoke=True)
    assert await s.verify_page(eid, 2) is None
    assert state.login == 2


async def test_directory_only_pdf_cannot_open_a_page_or_borrow_evidence(owner, store):
    session, _, state, _ = owner
    outside = "archive/其它目录/报销制度.pdf"
    publish(store, {outside: (state.data, 42)})
    hits = (await call(session, "share_search", query=QUERY))["hits"]
    assert [hit["relative_path"] for hit in hits] == [PDF, outside]
    hit = hits[1]
    assert hit["path_only"] and not hit["page_readable"] and not hit["readable"]
    assert await call(session, PAGE, candidate_id=hit["id"], page=1) == {
        "error": "unavailable_candidate"
    }
    assert await session.verify_page(hit["id"], 1) is None
    assert not state.login and not state.read and not session.page_evidence


async def test_invalid_page_or_other_session_never_reads(owner):
    s, key, state, new_session = owner
    with new_session(None) as disabled:
        assert PAGE not in {t["name"] for t in disabled.list_tools()}
        assert await call(disabled, PAGE, candidate_id=key, page=1) == {"error": "unknown_tool"}
    with new_session() as other:
        assert "error" in await call(other, PAGE, candidate_id=key, page=1)
    for page in [0, -1, True, 1.0, 201, "2", None]:
        assert await call(s, PAGE, candidate_id=key, page=page) == {"error": "invalid_page"}
    assert "error" in await call(s, PAGE, candidate_id=key, page=1, path=PDF)
    assert "error" in await call(s, PAGE, candidate_id=PDF, page=1)
    assert state.login == 0
    assert await call(s, PAGE, candidate_id=key, page=4) == {"error": "invalid_page"}
    assert state.read == state.finished == 1 and not s.page_evidence


@pytest.mark.parametrize(
    "fault",
    ["login", "receipt", "missing", "revoked", "policy", "same_size", "rename", "replaced", "deny"],
)
async def test_original_guard(owner, store, fault):
    s, key, state, _ = owner
    state.fault = fault
    if fault == "same_size":
        state.data = b"x" * len(state.data)
    if fault == "deny":
        state.allowed = False
    if fault in ("rename", "replaced"):
        with store._transaction() as db:
            db.execute(
                "UPDATE items SET path='different.pdf'"
                if fault == "rename"
                else "UPDATE saved_grant SET envelope=x'0011'"
            )
    result = await handle_message(request(PAGE, candidate_id=key, page=1), session_tools=s)
    assert result["result"]["isError"] and len(result["result"]["content"]) == 1
    assert "private wire detail" not in str(result) and not s.page_evidence
    if fault in ("deny", "rename", "replaced"):
        assert state.login == 0
    if fault == "login":
        assert store.grant_status()[0] == "blocked"
        assert "error" in await call(s, PAGE, candidate_id=key, page=1)
        assert state.login == 1


async def test_grant_revoked_during_render(owner, store, monkeypatch):
    s, key, _, _ = owner

    async def render(*_):
        await asyncio.sleep(0)
        store.pause_grant(revoke=True)
        return b"JPEG"

    monkeypatch.setattr("tools.share_agent._render_page", render)
    assert await call(s, PAGE, candidate_id=key, page=1) == {"error": "source_changed"}
    assert not s.page_evidence


async def test_late_ready_cannot_restore_access(owner, store):
    session, key, state, _ = owner
    state.fault = "late_ready"
    assert await call(session, PAGE, candidate_id=key, page=1) == {"error": "source_changed"}
    assert store.grant_status()[0] == "empty" and not state.read


async def test_revoke_cancels_page_broker_job(owner, store):
    session, key, state, _ = owner
    state.fault = "waiting"
    state.connecting = asyncio.Event()
    state.proceed = asyncio.Event()
    request_task = asyncio.create_task(call(session, PAGE, candidate_id=key, page=1))
    async with asyncio.timeout(5):
        await state.connecting.wait()
        await session.pages.service.pause(revoke=True)
        assert await request_task == {"error": "source_changed"}
    assert store.grant_status()[0] == "empty" and not state.read
    assert not session.page_evidence and not session.candidates


async def test_owner_router_requires_credentials_when_delivering_and_reopening(
    owner, store, monkeypatch
):
    session, _, state, _ = owner
    location = "archive/人事/入职流程.xlsx"
    publish(store, {location: (b"fixture", 18)})
    origin = "https://library.test"
    settings = Settings(
        library_home=str(store.path.parent),
        library_api_token="fixture-token",
        share_index_owner_only=True,
        share_index_isolated_memory=True,
        share_index_catalogue=True,
        share_index_origin=origin,
        share_index_socket=str(store.path.parent / "fixture.sock"),
        share_index_source_id=store.source,
        share_index_source_label="fixture",
    )
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    monkeypatch.setattr(routes, "_service", session.pages.service)
    monkeypatch.setattr(routes, "_binding", routes._owner_binding(settings))
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    headers = {
        "Origin": origin,
        "X-Share-Source": store.source,
        "Authorization": "Bearer fixture-token",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=origin, headers=headers
    ) as client:
        session.client = client
        query = "入职流程在哪里？"
        (listing,) = (await call(session, "share_search", query=query))["hits"]
        assert listing["relative_path"] == location and listing["path_only"]
        assert not listing["page_readable"] and not listing["readable"]
        client.headers["X-Share-Source"] = "other"
        assert await call(session, "share_search", query=query) == {"error": "unavailable"}
        client.headers["X-Share-Source"] = store.source
        (hit,) = (await call(session, "share_search", query=QUERY))["hits"]
        assert hit["page_readable"]
        result = await handle_message(
            request(PAGE, candidate_id=hit["id"], page=1), session_tools=session
        )
        assert result["result"]["content"][1]["type"] == "image"
        meta = json.loads(result["result"]["content"][0]["text"])
        response = await client.get("/v1/share-index/documents/" + hit["id"])
        assert response.status_code == 404
        del client.headers["Authorization"]
        assert await session.verify_page(meta["evidence_id"], 1) is None
        assert await call(session, "share_search", query=query) == {"error": "unavailable"}
        assert state.login == 1 and not session.page_evidence
