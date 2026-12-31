"""A successful broker handshake must survive transient contention at commit."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from types import SimpleNamespace

import pytest
from test_share_body import A, Session, publish
from test_share_body import store as store_fixture

from library.share_index import service
from library.share_index.connector import ConnectorError

store = store_fixture


def indexer(store, connect):
    grant = SimpleNamespace(account="fixture", open=lambda _: "synthetic")
    return service.ShareIndexer(
        store, SimpleNamespace(connect=connect), "test", grant=grant, check_memory=lambda: None
    )


def hold_reader(db):
    db.execute("BEGIN")
    assert db.execute("SELECT state FROM saved_grant").fetchone() == ("blocked",)


async def test_verified_read_recovers_from_long_reader_without_second_login(store):
    publish(store, {A: (b"x", 1)})
    due = store.grant_status()[1]
    session = Session({})
    logins = []
    with closing(sqlite3.connect(store.path.as_uri() + "?mode=ro", uri=True)) as reader:

        @asynccontextmanager
        async def connect(account, password):
            logins.append(account)
            hold_reader(reader)
            # Releasing on the event loop also catches a long synchronous timeout.
            release = asyncio.get_running_loop().call_later(2.8, reader.rollback)
            try:
                yield session
            finally:
                release.cancel()
                reader.rollback()

        index = indexer(store, connect)
        index._body_batch(due)
        await asyncio.wait_for(index._job, 8)

    assert logins == ["fixture"]
    assert store.grant_status() == ("active", due)
    assert session.paths == [A]
    assert store.bodies.status()["error"] is None


@pytest.mark.parametrize("fault", ["authentication", "busy", "revoke"])
async def test_no_reconnect_or_read_when_verification_fails(store, monkeypatch, fault):
    publish(store, {A: (b"x", 1)})
    session = Session({})
    logins = []
    if fault == "busy":
        monkeypatch.setattr(service, "READY_WRITE_SECONDS", 0.2)
    with closing(sqlite3.connect(store.path.as_uri() + "?mode=ro", uri=True)) as reader:

        def revoke():
            reader.rollback()
            store.pause_grant(revoke=True)

        @asynccontextmanager
        async def connect(account, password):
            logins.append(account)
            if fault == "authentication":
                raise ConnectorError(fault)
            hold_reader(reader)
            timer = (
                asyncio.get_running_loop().call_later(0.1, revoke) if fault == "revoke" else None
            )
            try:
                yield session
            finally:
                if timer:
                    timer.cancel()
                reader.rollback()

        index = indexer(store, connect)
        index._body_batch(store.grant_status()[1])
        await asyncio.wait_for(index._job, 3)

    assert logins == ["fixture"] and not session.paths
    assert store.grant_status() == ("empty" if fault == "revoke" else "blocked", None)
    assert store.bodies.status()["error"] == ("interrupted" if fault == "revoke" else fault)


async def test_scan_grant_and_phase_commit_together_after_contention(store):
    due = store.grant_status()[1]
    envelope = store.reserve_grant()
    assert store.begin("scan")
    index = indexer(store, None)
    with closing(sqlite3.connect(store.path.as_uri() + "?mode=ro", uri=True)) as reader:
        hold_reader(reader)
        pending = asyncio.create_task(index._scan_ready("scan", envelope, due))
        try:
            await asyncio.sleep(0.08)
            assert not pending.done()
            assert store.status()["phase"] == "connecting"
            assert store.grant_status() == ("blocked", None)
        finally:
            reader.rollback()
            assert await pending
    assert store.status()["phase"] == "scanning"
    assert store.grant_status() == ("active", due)


async def test_non_busy_write_failure_is_not_retried(store):
    store.reserve_grant()
    attempts = []

    def invalid_write(db):
        attempts.append(1)
        db.execute("UPDATE saved_grant SET state='active',due=1")
        db.execute("SELECT * FROM nonexistent_table")

    with pytest.raises(sqlite3.OperationalError) as failure:
        await indexer(store, None)._write_ready(invalid_write)
    assert failure.value.sqlite_errorcode == sqlite3.SQLITE_ERROR
    assert attempts == [1]
    assert store.grant_status() == ("blocked", None)
