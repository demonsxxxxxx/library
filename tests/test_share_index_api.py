from __future__ import annotations

import asyncio
import io
import os
import sqlite3
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from docx import Document
from fastapi import FastAPI

from library.api import routes_share_index as routes
from library.config import Settings
from library.share_index.connector import ConnectorError, SourceFile
from library.share_index import docreader, memory

ORIGIN = "https://library.test"
TOKEN = "synthetic-owner-token"
SECRET = "not-a-real-disk-password_!"
HEADERS = {"Authorization": f"Bearer {TOKEN}", "Origin": ORIGIN}
URL = "/v1/share-index"


def _docx(text: str) -> bytes:
    out = io.BytesIO()
    doc = Document()
    doc.add_paragraph(text)
    doc.save(out)
    return out.getvalue()


class FakeConnector:
    def __init__(self):
        self.items = [SourceFile("案例/项目.docx", _docx("旧版 蓝色文件夹"), 1)]
        self.fail_before: str | None = None
        self.fail_after: str | None = None
        self.wait: asyncio.Event | None = None
        self.expected_password = SECRET
        self.calls = 0
        self.released = asyncio.Event()

    @asynccontextmanager
    async def connect(self, username, password):
        assert (username, password) == ("owner", self.expected_password)
        self.calls += 1
        try:
            if self.fail_before:
                raise ConnectorError(self.fail_before)

            async def files():
                if self.wait is not None:
                    await self.wait.wait()
                for item in self.items:
                    yield item
                if self.fail_after:
                    raise ConnectorError(self.fail_after)

            yield files()
        finally:
            self.released.set()


@pytest.fixture
async def candidate(tmp_path: Path, monkeypatch):
    cfg = Settings(
        library_home=str(tmp_path), library_api_token=TOKEN, share_index_owner_only=True,
        share_index_origin=ORIGIN, share_index_socket=str(tmp_path / "fake.sock"),
        share_index_source_id="approved-route", share_index_source_label="Private fixture",
    )
    fake = FakeConnector()
    monkeypatch.setattr(routes, "get_settings", lambda: cfg)
    monkeypatch.setattr(routes, "BrokerConnector", lambda *_: fake)
    monkeypatch.setattr(routes, "_check_secret_memory_policy", lambda: None)
    monkeypatch.setattr(routes, "_acquire_lease", lambda _: io.BytesIO())
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    try:
        yield app, cfg, fake, tmp_path
    finally:
        await routes.stop_share_index()


def _client(app, **kwargs):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN, **kwargs)


async def _start(client):
    return await client.post(URL + "/runs", json={"username": "owner", "password": SECRET})


async def _done(client):
    async with asyncio.timeout(15):
        while True:
            r = await client.get(URL)
            assert r.status_code == 200
            value = r.json()
            if value["phase"] not in {"connecting", "scanning", "publishing"}:
                return value
            await asyncio.sleep(0.025)


async def _search(client, word):
    response = await client.post(URL + "/search", json={"query": word})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return response.json()["hits"]


async def test_credentials_are_gated_and_never_echoed(candidate):
    app, cfg, fake, _ = candidate
    async with _client(app) as client:
        assert (await client.get(URL)).status_code == 401
        body = {"username": "owner", "password": SECRET}
        assert (await client.post(URL + "/runs", json=body)).status_code == 403
        assert (await client.post(URL + "/runs", json=body, headers={
            **HEADERS, "Origin": "https://elsewhere.test",
        })).status_code == 403
        assert (await client.post(
            "http://library.test" + URL + "/runs", json=body,
            headers={**HEADERS, "X-Forwarded-Proto": "https"},
        )).status_code == 403
        for invalid in [{**body, "host": "arbitrary"}, {"username": "owner", "password": [SECRET]}]:
            r = await client.post(URL + "/runs", json=invalid, headers=HEADERS)
            assert r.status_code == 400 and SECRET not in r.text
        r = await client.post(URL + "/runs", content=b"x" * 5000, headers={
            **HEADERS, "Content-Type": "application/json",
        })
        assert r.status_code == 413
        cfg.share_index_owner_only = False
        assert (await client.get(URL, headers=HEADERS)).status_code == 404
        cfg.share_index_owner_only = True
        cfg.library_api_token = None
        assert (await client.get(URL, headers=HEADERS)).status_code == 404
    assert fake.calls == 0


async def test_explicit_private_http_origin(candidate):
    app, cfg, fake, _ = candidate
    cfg.share_index_origin = "http://library.test:8091"
    headers = {**HEADERS, "Origin": cfg.share_index_origin}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=cfg.share_index_origin, headers=headers,
    ) as client:
        assert (await client.get(URL)).status_code == 200
        body = {"username": "owner", "password": SECRET}
        for address in ("https://library.test:8091", "http://library.test:8092", "http://other.test:8091"):
            r = await client.post(address + URL + "/runs", json=body)
            assert r.status_code == 403 and SECRET not in r.text
        r = await client.post(URL + "/runs", json=body, headers={"Origin": "https://library.test:8091"})
        assert r.status_code == 403 and fake.calls == 0
        assert (await client.post(URL + "/runs", json=body, headers={"Authorization": ""})).status_code == 401
        assert (await _start(client)).status_code == 202
        assert (await _done(client))["indexed"] == 1
        assert await _search(client, "蓝色文件夹")


async def test_full_refresh_read_only_after_disconnect_and_updates(candidate):
    app, _, fake, tmp = candidate
    raw = fake.items[0].body
    fake.wait = asyncio.Event()
    async with _client(app, headers=HEADERS) as client:
        r = await _start(client)
        assert r.status_code == 202 and SECRET not in r.text
        assert (await _start(client)).status_code == 409
    fake.wait.set()  # The initiating HTTP client has closed.
    async with _client(app, headers=HEADERS) as client:
        assert (await _done(client))["indexed"] == 1
        assert fake.released.is_set()
        initial = (await _search(client, "蓝色文件夹"))[0]
        assert (await _search(client, "蓝"))[0]["id"] == initial["id"]
        text_url = URL + f"/documents/{initial['id']}"
        assert "旧版" in (await client.get(text_url)).json()["text"]
        assert (await client.get(text_url + "/download")).status_code == 404
        assert (await _start(client)).status_code == 202
        assert (await _done(client))["unchanged"] == 1
        fake.items = [SourceFile("案例/项目.docx", _docx("新版 绿色档案盒"), 2)]
        assert (await _start(client)).status_code == 202
        assert (await _done(client))["indexed"] == 1
        assert not (await _search(client, "蓝色文件夹"))
        assert (await _search(client, "绿色档案盒"))[0]["id"] == initial["id"]
        assert "旧版" not in (await client.get(text_url)).json()["text"]
        fake.fail_after = "source_read"
        fake.items = []
        assert (await _start(client)).status_code == 202
        failed = await _done(client)
        assert (failed["phase"], failed["error"]) == ("failed", "source_read")
        assert failed["last_success"] and await _search(client, "绿色档案盒")
        for file in tmp.rglob("*"):
            if file.is_file():
                saved = file.read_bytes()
                assert SECRET.encode() not in saved and raw not in saved
                assert b"word/document.xml" not in saved
        calls = fake.calls
        assert (await client.delete(URL + "/index")).json()["phase"] == "idle"
        assert not (await _search(client, "绿色档案盒")) and fake.calls == calls


async def test_narrower_successful_listing_cannot_replace_the_last_index(candidate):
    app, _, fake, _ = candidate
    changed = SourceFile("案例/另一份.docx", _docx("Stable source text"), 1)
    fake.items.append(changed)
    async with _client(app, headers=HEADERS) as client:
        assert (await _start(client)).status_code == 202
        complete = await _done(client)
        assert complete["phase"] == "succeeded" and complete["indexed"] == 2

        # A complete stream can still hide an indexed path after an ACL change.
        fake.items = [SourceFile(changed.path, _docx("New unconfirmed text"), 2)]
        assert (await _start(client)).status_code == 202
        narrowed = await _done(client)
        assert (narrowed["phase"], narrowed["error"]) == ("failed", "source_visibility_changed")
        assert narrowed["last_success"] == complete["last_success"]
        assert await _search(client, "蓝色文件夹")
        assert await _search(client, "Stable source text")
        assert not await _search(client, "New unconfirmed text")

        assert (await client.delete(URL + "/index")).json()["phase"] == "idle"
        assert (await _start(client)).status_code == 202
        assert (await _done(client))["phase"] == "succeeded"
        assert not await _search(client, "蓝色文件夹")
        assert await _search(client, "New unconfirmed text")


@pytest.mark.parametrize("code", ["authentication", "mount_denied"])
async def test_access_failure_is_redacted_and_rate_limited(candidate, caplog, code):
    app, _, fake, _ = candidate
    fake.fail_before = code
    async with _client(app, headers=HEADERS) as client:
        assert (await _start(client)).status_code == 202
        final = await _done(client)
        assert (final["phase"], final["error"]) == ("failed", code)
        r = await _start(client)
        assert r.status_code == 429
        assert fake.calls == 1 and SECRET not in r.text and SECRET not in caplog.text


async def test_unavailable_owner_lease_fails_before_index_open(candidate, monkeypatch):
    app, _, fake, tmp = candidate

    def occupied(_directory):
        raise BlockingIOError

    monkeypatch.setattr(routes, "_acquire_lease", occupied)
    async with _client(app, headers=HEADERS) as client:
        assert (await _start(client)).status_code == 503
    assert fake.calls == 0
    assert not (tmp / "private-share-index" / "index.sqlite3").exists()


async def test_changed_memory_policy_rejects_new_credentials(candidate, monkeypatch):
    app, _, fake, _ = candidate
    async with _client(app, headers=HEADERS) as client:
        assert (await client.get(URL)).status_code == 200

        def unsafe():
            raise OSError

        monkeypatch.setattr(routes, "_check_secret_memory_policy", unsafe)
        response = await _start(client)
        assert response.status_code == 503 and SECRET not in response.text
    assert fake.calls == 0


def test_isolated_memory_opt_in_requires_initialization(monkeypatch):
    cfg = Settings(share_index_isolated_memory=True)
    monkeypatch.setattr(routes, "get_settings", lambda: cfg)
    monkeypatch.setattr(memory.sys, "platform", "linux")
    monkeypatch.setattr(memory, "_protected_pid", None)
    with pytest.raises(OSError, match="was not initialized"):
        routes._check_secret_memory_policy()


@pytest.mark.parametrize("guard_works", [True, False])
def test_isolated_parser_protects_before_reading_original(monkeypatch, guard_works):
    events = []

    def guard():
        events.append("guard")
        if not guard_works:
            raise OSError("cannot lock memory")

    class Input:
        @property
        def buffer(self):
            events.append("read")
            return io.BytesIO(b"fixture")

    class Output:
        buffer = io.BytesIO()

    monkeypatch.setattr(memory, "protect_process", guard)
    monkeypatch.setattr(docreader, "_limits", lambda: None)
    monkeypatch.setattr(sys, "addaudithook", lambda _: None)
    monkeypatch.setattr(docreader, "_project", lambda checkout, suffix, body, **kw: body)
    monkeypatch.setattr(sys, "argv", ["docreader.py", ".docx", "fixture", "--isolated-memory"])
    monkeypatch.setattr(sys, "stdin", Input())
    monkeypatch.setattr(sys, "stdout", Output())
    assert docreader._main() == (0 if guard_works else 7)
    assert events == (["guard", "read"] if guard_works else ["guard"])
    assert Output.buffer.getvalue() == (b"fixture" if guard_works else b"")


async def test_clear_cancels_active_run(candidate):
    app, _, fake, _ = candidate
    fake.wait = asyncio.Event()
    async with _client(app, headers=HEADERS) as client:
        assert (await _start(client)).status_code == 202
        async with asyncio.timeout(5):
            while (await client.get(URL)).json()["phase"] != "scanning":
                await asyncio.sleep(0.01)
        assert (await client.delete(URL + "/index")).json()["phase"] == "idle"
        assert fake.released.is_set()
        assert not (await _search(client, "蓝色文件夹"))


async def test_clear_rejects_refresh_until_cleanup_finishes(candidate, monkeypatch):
    app, _, fake, _ = candidate
    fake.wait = asyncio.Event()
    async with _client(app, headers=HEADERS) as client, asyncio.timeout(10):
        assert (await _start(client)).status_code == 202
        while (await client.get(URL)).json()["phase"] != "scanning":
            await asyncio.sleep(0.01)
        old_job = routes._service._job
        old_job_done = asyncio.Event()
        finish_cleanup = asyncio.Event()
        gather = asyncio.gather

        async def pause_after_old_job(*jobs, **kwargs):
            result = await gather(*jobs, **kwargs)
            if jobs == (old_job,):
                old_job_done.set()
                await finish_cleanup.wait()
            return result

        monkeypatch.setattr(asyncio, "gather", pause_after_old_job)
        clearing = asyncio.create_task(client.delete(URL + "/index"))
        try:
            await old_job_done.wait()
            blocked = await _start(client)
            assert (blocked.status_code, blocked.json()) == (409, {"detail": "busy"})
            assert fake.calls == 1
        finally:
            finish_cleanup.set()
            cleared = await clearing
        assert cleared.json()["phase"] == "idle"
        fake.wait.set()
        assert (await _start(client)).status_code == 202
        assert (await _done(client))["phase"] == "succeeded"
        assert await _search(client, "蓝色文件夹")


@pytest.fixture
async def scheduled(candidate):
    app, cfg, fake, tmp = candidate
    cfg.library_home = str(tmp / "data")
    cfg.share_index_account = "owner"
    key = tmp / "separate-test-key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    cfg.share_index_key_file = str(key)
    return app, cfg, fake, tmp


async def _save(client, password=SECRET):
    return await client.post(URL + "/authorization", json={"username": "owner", "password": password})


async def test_authorization_view_is_live_and_skips_catalogue_statistics(scheduled, monkeypatch):
    app, cfg, fake, _ = scheduled
    cfg.share_index_catalogue = True
    monkeypatch.setattr(routes, "BrokerConnector", lambda *args, **kwargs: fake)
    url = URL + "?view=authorization"
    async with _client(app) as client:
        assert (await client.get(url, headers={"Host": "other.test"})).status_code == 403
        client.headers["Origin"] = ORIGIN
        assert (await client.get(url)).status_code == 401
        client.headers.update(HEADERS)
        assert (await client.get(url, headers={"X-Share-Source": "wrong"})).status_code == 412
        full = (await client.get(URL)).json()
        assert full["catalogue"]["source_id"] == cfg.share_index_source_id
        assert "interval_minutes" in full["sync"]
        client.headers["X-Share-Source"] = cfg.share_index_source_id
        store = routes._service.store
        monkeypatch.setattr(store, "status", lambda: pytest.fail("ran full catalogue statistics"))

        async def check(expected):
            response = await client.get(url)
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == {
                "catalogue": {"source_id": cfg.share_index_source_id},
                "sync": {"state": expected},
            }

        await check("empty")
        assert store.begin("test") and store.phase("test", "scanning")
        assert store.activate_grant("test", b"fixture", 1)
        await check("active")
        envelope = store.reserve_grant()
        await check("blocked")
        assert store.activate_grant("test", envelope, 1)
        await check("active")
        store.pause_grant()
        await check("paused")
        store.pause_grant(revoke=True)
        await check("empty")
        assert fake.calls == 0


async def test_authorization_view_during_sync_and_revoke(scheduled, monkeypatch):
    app, cfg, fake, _ = scheduled
    cfg.share_index_catalogue = True
    entered = asyncio.Event()

    @asynccontextmanager
    async def pending_login(*_):
        entered.set()
        await asyncio.Event().wait()
        yield

    monkeypatch.setattr(fake, "connect", pending_login)
    monkeypatch.setattr(routes, "BrokerConnector", lambda *args, **kwargs: fake)
    headers = {**HEADERS, "X-Share-Source": cfg.share_index_source_id}
    async with _client(app, headers=headers) as client, asyncio.timeout(10):
        await client.get(URL)
        service = routes._service
        assert service.store.begin("previous") and service.store.phase("previous", "scanning")
        assert service.store.activate_grant("previous", service.grant.seal(SECRET), 1)
        assert service.store.phase("previous", "succeeded")
        assert (await client.post(URL + "/sync")).status_code == 202
        await entered.wait()
        url = URL + "?view=authorization"
        assert (await client.get(url)).json()["sync"]["state"] == "blocked"
        assert (await client.delete(URL + "/authorization")).status_code == 200
        assert (await client.get(url)).json()["sync"]["state"] == "empty"


async def test_old_mode_never_saves_and_new_routes_require_owner(candidate):
    app, _, fake, _ = candidate
    async with _client(app) as client:
        for method, path in [("POST", "/authorization"), ("DELETE", "/authorization"),
                             ("POST", "/sync"), ("POST", "/pause")]:
            assert (await client.request(method, URL + path)).status_code == 403
            assert (await client.request(method, URL + path, headers={"Origin": ORIGIN})).status_code == 401
            assert (await client.request(method, URL + path, headers=HEADERS)).status_code == 404
        assert "sync" not in (await client.get(URL, headers=HEADERS)).json()
    assert not fake.calls


async def test_explicit_save_rotation_pause_resume_clear_and_revoke(scheduled, caplog):
    app, cfg, fake, tmp = scheduled
    async with _client(app, headers=HEADERS) as client:
        wrong = await client.post(URL + "/authorization", json={"username": "other", "password": SECRET})
        assert wrong.status_code == 400 and SECRET not in wrong.text and fake.calls == 0
        assert (await _start(client)).status_code == 202
        assert (await _done(client))["sync"]["state"] == "empty"
        start = await _save(client)
        assert start.status_code == 202 and SECRET not in start.text
        assert start.headers["cache-control"] == "no-store"
        assert (await _done(client))["sync"]["state"] == "active"
        fake.expected_password = "新 synthetic-test-密码!"
        assert (await _save(client, fake.expected_password)).status_code == 202
        assert (await _done(client))["phase"] == "succeeded"
        paused = (await client.post(URL + "/pause")).json()
        assert paused["sync"] == {"state": "paused", "next_run": None, "interval_minutes": 30}
        assert (await client.post(URL + "/sync")).status_code == 202
        result = await _done(client)
        assert result["unchanged"] == 1 and result["sync"]["next_run"] and fake.calls == 4
        data = Path(cfg.library_home)
        for item in data.rglob("*"):
            if item.is_file():
                blob = item.read_bytes()
                assert SECRET.encode() not in blob and fake.expected_password.encode() not in blob
                assert Path(cfg.share_index_key_file).read_bytes() not in blob
        assert SECRET not in caplog.text and fake.expected_password not in caplog.text
        assert (await client.delete(URL + "/index")).json()["sync"]["state"] == "paused"
        assert not await _search(client, "蓝色文件夹")
        assert (await client.delete(URL + "/authorization")).json()["sync"]["state"] == "empty"
        assert (await client.post(URL + "/sync")).status_code == 412
        assert fake.calls == 4


async def test_due_grant_runs_at_startup_without_a_browser(scheduled):
    app, cfg, fake, _ = scheduled
    async with app.router.lifespan_context(app):
        async with _client(app, headers=HEADERS) as client:
            assert (await _save(client)).status_code == 202
        await routes._service._job
        assert routes._service.status()["phase"] == "succeeded"
        db_path = routes._service.store.path
    assert not routes._service
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE saved_grant SET due=1")
    db.close()
    fake.released.clear()
    fake.items = [SourceFile("案例/项目.docx", _docx("下一版 绿色档案盒"), 2)]
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(fake.released.wait(), 10)
        await routes._service._job
        assert fake.calls == 2 and routes._service.status()["phase"] == "succeeded"
        assert routes._service.store.search("绿色档案盒")
        assert not routes._service.store.search("蓝色文件夹")
        assert routes._service.store.grant_status()[1] > 1


@pytest.mark.parametrize("code", ["authentication", "mount_denied", "unavailable"])
async def test_pre_ready_failure_blocks_until_new_password_even_across_restart(scheduled, code):
    app, _, fake, _ = scheduled
    async with _client(app, headers=HEADERS) as client:
        assert (await _save(client)).status_code == 202
        await _done(client)
        fake.fail_before = code
        assert (await client.post(URL + "/sync")).status_code == 202
        failed = await _done(client)
        assert failed["error"] == code and failed["sync"]["state"] == "blocked"
        assert failed["sync"]["next_run"] is None
        await routes.stop_share_index()
        assert (await client.post(URL + "/sync")).status_code == 412 and fake.calls == 2
        fake.fail_before = None
        assert (await _save(client)).status_code == 202
        assert (await _done(client))["sync"]["state"] == "active"


async def test_failed_initial_auth_never_persists_and_failed_update_blocks_old(scheduled):
    app, _, fake, _ = scheduled
    async with _client(app, headers=HEADERS) as client:
        fake.fail_before = "authentication"
        await _save(client)
        assert (await _done(client))["sync"]["state"] == "empty"
        await routes.stop_share_index()
        fake.fail_before = None
        await _save(client)
        assert (await _done(client))["sync"]["state"] == "active"
        fake.fail_before = "authentication"
        fake.expected_password = "rejected-new-fixture"
        await _save(client, fake.expected_password)
        assert (await _done(client))["sync"]["state"] == "blocked"
        await routes.stop_share_index()
        assert (await client.post(URL + "/sync")).status_code == 412 and fake.calls == 3


async def test_revoke_during_sync_keeps_previous_search_and_stops_future_access(scheduled):
    app, _, fake, _ = scheduled
    async with _client(app, headers=HEADERS) as client, asyncio.timeout(10):
        await _save(client)
        await _done(client)
        fake.wait = asyncio.Event()
        fake.released.clear()
        assert (await client.post(URL + "/sync")).status_code == 202
        while (await client.get(URL)).json()["phase"] != "scanning":
            await asyncio.sleep(0.01)
        assert (await client.post(URL + "/sync")).status_code == 409
        result = (await client.delete(URL + "/authorization")).json()
        assert result["sync"]["state"] == "empty" and result["phase"] == "interrupted"
        assert fake.released.is_set()
        await routes.stop_share_index()
        assert await _search(client, "蓝色文件夹")
        assert (await client.post(URL + "/sync")).status_code == 412 and fake.calls == 2


async def test_lost_key_never_reaches_broker_and_can_revoke(scheduled):
    app, cfg, fake, _ = scheduled
    async with _client(app, headers=HEADERS) as client:
        await _save(client)
        await _done(client)
        Path(cfg.share_index_key_file).write_bytes(os.urandom(32))
        assert (await client.post(URL + "/sync")).status_code == 503
        assert (await client.get(URL)).json()["sync"]["state"] == "blocked"
        assert (await client.delete(URL + "/authorization")).status_code == 200
        Path(cfg.share_index_key_file).unlink()
        assert (await _save(client)).status_code == 503 and fake.calls == 1
        assert (await _start(client)).status_code == 202
        assert (await _done(client))["phase"] == "succeeded"


def test_sealed_grant_authenticates_key_account_source_origin_and_payload(tmp_path):
    from library.share_index.grant import GrantUnavailable, OwnerGrant, _gcm

    # NIST AES-256-GCM zero-key / zero-IV known-answer test.
    assert _gcm(bytes(32), bytes(12), b"", bytes(16)).hex() == (
        "cea7403d4d606b6e074ec5d3baf39d18d0d1c8a799996bf0265b98b5d48ab919"
    )
    key = tmp_path / "key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    home = tmp_path / "index"
    grant = OwnerGrant(key, home, "v1", ORIGIN, "user")
    sealed = grant.seal(SECRET)
    assert grant.open(sealed) == SECRET and grant.seal(SECRET) != sealed
    for data in (sealed[:-1], sealed[:15] + bytes([sealed[15] ^ 1]) + sealed[16:], b""):
        with pytest.raises(GrantUnavailable):
            grant.open(data)
    for fields in [("v2", ORIGIN, "user"), ("v1", ORIGIN, "other"), ("v1", "http://example.test", "user")]:
        with pytest.raises(GrantUnavailable):
            OwnerGrant(key, home, *fields).open(sealed)
    with pytest.raises(GrantUnavailable):
        OwnerGrant(key, tmp_path, "v1", ORIGIN, "user").seal(SECRET)


async def test_revoke_during_connect_cannot_reactivate_after_late_ready(scheduled, monkeypatch):
    app, _, fake, _ = scheduled
    entered = asyncio.Event()
    original = fake.connect

    @asynccontextmanager
    async def slow_ready(username, password):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Even a connector that races cancellation cannot publish a grant.
            async with original(username, password) as files:
                yield files

    monkeypatch.setattr(fake, "connect", slow_ready)
    async with _client(app, headers=HEADERS) as client, asyncio.timeout(10):
        assert (await _save(client)).status_code == 202
        await entered.wait()
        assert (await client.get(URL)).json()["sync"]["state"] == "empty"
        done = (await client.delete(URL + "/authorization")).json()
        assert done["phase"] == "interrupted" and done["sync"]["state"] == "empty"
        assert not await _search(client, "蓝色文件夹")


async def test_unattended_refresh_rechecks_policy_before_decryption(scheduled, monkeypatch):
    app, _, fake, _ = scheduled
    async with _client(app, headers=HEADERS) as client:
        assert (await _save(client)).status_code == 202
        await _done(client)

        def unavailable():
            raise OSError

        def never_open(_):
            pytest.fail("secret accessed after the process lost memory protection")

        monkeypatch.setattr(routes, "_check_secret_memory_policy", unavailable)
        monkeypatch.setattr(routes._service.grant, "open", never_open)
        assert (await client.post(URL + "/sync")).status_code == 503
        assert (await client.get(URL)).json()["sync"]["state"] == "blocked"
        assert fake.calls == 1


async def test_source_change_drops_previous_secret_and_results(scheduled):
    app, cfg, fake, _ = scheduled
    async with _client(app, headers=HEADERS) as client:
        await _save(client)
        await _done(client)
        await routes.stop_share_index()
        cfg.share_index_source_id = "other-approved-route"
        assert (await client.get(URL)).json()["sync"]["state"] == "empty"
        assert (await client.post(URL + "/sync")).status_code == 412
        assert not await _search(client, "蓝色文件夹") and fake.calls == 1


async def test_scheduled_refresh_does_not_require_an_open_page(scheduled, monkeypatch):
    from library.share_index import service

    app, _, fake, _ = scheduled
    # Shorten only the interval. Exercise the actual timer / run / broker path.
    monkeypatch.setattr(service, "REFRESH_SECONDS", 1)
    fake.items = []
    async with app.router.lifespan_context(app), asyncio.timeout(8):
        async with _client(app, headers=HEADERS) as client:
            assert (await _save(client)).status_code == 202
        await routes._service._job
        fake.released.clear()
        fake.fail_before = "mount_denied"
        await fake.released.wait()
        await routes._service._job
        assert fake.calls == 2
        assert routes._service.store.grant_status() == ("blocked", None)
        assert routes._service.status()["error"] == "mount_denied"


async def test_catalogue_publication_delta_and_source_fence(scheduled, monkeypatch):
    from library.share_index.connector import CatalogueSession

    app, cfg, fake, _ = scheduled
    cfg.share_index_catalogue = True
    listings = {"": [("one", True, 0, 1), ("two", True, 0, 2)]}
    for name in ("one", "two"):
        listings[name] = [(f"{name}/{i}.jpg", False, 40_000_000, -11637568811298830500) for i in range(2600)]

    class Session(CatalogueSession):
        async def listing(self, path):
            return listings[path]

        async def finish(self):
            if fake.fail_after:
                raise ConnectorError(fake.fail_after)

    @asynccontextmanager
    async def connect(user, password):
        assert user == "owner" and password == SECRET
        fake.calls += 1
        yield Session(None, None)

    monkeypatch.setattr(fake, "connect", connect)
    monkeypatch.setattr(routes, "BrokerConnector", lambda *args, **kwargs: fake)
    async with _client(app, headers=HEADERS) as client:
        assert (await _save(client)).status_code == 412 and fake.calls == 0
        client.headers["X-Share-Source"] = cfg.share_index_source_id
        assert (await _save(client)).status_code == 202
        done = await _done(client)
        assert done["phase"] == "succeeded" and done["indexed"] == 5200
        assert done["catalogue"]["folders"] == 3 and done["sync"]["state"] == "active"
        assert len(await _search(client, "one/0.jpg")) == 1
        listings["one"][0] = ("one/new.jpg", False, 24, 3)
        listings["two"][1] = ("two/1.jpg", False, 3, 6)
        fake.fail_after = "source_read"
        assert (await client.post(URL + "/sync")).status_code == 202
        failed = await _done(client)
        assert failed["phase"] == "failed" and failed["last_success"] == done["last_success"]
        assert await _search(client, "one/0.jpg") and not await _search(client, "new.jpg")
        fake.fail_after = None
        assert (await client.post(URL + "/sync")).status_code == 202
        delta = (await _done(client))["catalogue"]
        assert delta == dict(source_id=cfg.share_index_source_id, files=5200, folders=3, added=1,
                             modified=1, missing=1, scanned=3)
        assert not await _search(client, "one/0.jpg") and await _search(client, "new.jpg")
        question = "帮我找一下《new.jpg》的原件"
        stale = await client.post(URL + "/search", json={"query": question}, headers={"X-Share-Source": "old"})
        assert stale.status_code == 412 and stale.headers["cache-control"] == "no-store"
        assert await _search(client, question) == [dict(id="one/new.jpg", path="one/new.jpg", excerpt="24 B")]
        assert (await client.delete(URL + "/index")).json()["catalogue"]["files"] == 0
        assert not await _search(client, question)
        assert not await _search(client, "new.jpg")


@pytest.mark.parametrize("failure,expected_connections", [
    ("renamed", 2), ("source_changed", 2), ("source_read", 1), ("mount_denied", 1),
])
async def test_catalogue_change_restarts_once_with_same_deadline(scheduled, monkeypatch, failure, expected_connections):
    from library.share_index.connector import CatalogueSession

    app, cfg, fake, _ = scheduled
    cfg.share_index_catalogue = True
    deadlines = []

    class Session(CatalogueSession):
        async def listing(self, path):
            if not path:
                deadlines.append(routes._service.store.grant_status()[1])
                return [("old" if fake.calls == 1 else "new", True, 0, 1)]
            if failure == "renamed" and path == "new":
                return [("new/item.docx", False, 30, 5)]
            raise ConnectorError("source_changed" if failure == "renamed" else failure)

        async def finish(self):
            pass

    @asynccontextmanager
    async def connect(username, password):
        assert (username, password) == ("owner", SECRET)
        fake.calls += 1
        yield Session(None, None)

    monkeypatch.setattr(fake, "connect", connect)
    monkeypatch.setattr(routes, "BrokerConnector", lambda *args, **kwargs: fake)
    headers = {**HEADERS, "X-Share-Source": cfg.share_index_source_id}
    async with _client(app, headers=headers) as client:
        assert (await _save(client)).status_code == 202
        result = await _done(client)
        assert fake.calls == expected_connections and len(set(deadlines)) == 1
        assert not await _search(client, "old")
        if failure == "renamed":
            assert result["phase"] == "succeeded" and result["catalogue"]["files"] == 1
            assert result["catalogue"]["folders"] == 2
            assert (await _search(client, "item"))[0]["path"] == "new/item.docx"
        else:
            assert result["error"] == failure and not result["last_success"]
            if failure == "mount_denied":
                assert result["sync"]["state"] == "blocked"
