from __future__ import annotations

import asyncio
import io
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
from library.share_index import extract, memory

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
        self.calls = 0
        self.released = asyncio.Event()

    @asynccontextmanager
    async def connect(self, username, password):
        assert (username, password) == ("owner", SECRET)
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

    monkeypatch.setattr(extract.runpy, "run_path", lambda _: {"protect_process": guard})
    monkeypatch.setattr(extract, "_limits", lambda: None)
    monkeypatch.setattr(extract, "_extract", lambda body, suffix: body)
    monkeypatch.setattr(sys, "argv", ["extract.py", ".docx", "--isolated-memory"])
    monkeypatch.setattr(sys, "stdin", Input())
    monkeypatch.setattr(sys, "stdout", Output())
    assert extract._main() == (0 if guard_works else 2)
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
