"""One-archive reuse must preserve the private catalogue's publication fences."""

from contextlib import asynccontextmanager
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from library.share_index.connector import ConnectorError
from library.share_index.service import ShareIndexer
from test_share_body import Session, publish, run, pdf, store as store_fixture
from tools.share_pdf_revision import apply_one

store = store_fixture


@pytest.mark.parametrize(
    "problem",
    [
        "success",
        "different",
        "revoked",
        "missing_receipt",
        "changed",
        "inactive",
        "retry",
        "native",
    ],
)
async def test_reuse_same_scan_only(store, problem, monkeypatch):
    path = "active/Alpha/data/scan.pdf"
    raw = pdf()
    publish(store, {path: (raw, 43)})
    await run(store, Session({path: raw}))
    with store._transaction() as db:
        key, status = db.execute("SELECT rowid,status FROM body_job").fetchone()
    assert status == "no_text"
    retry = problem in ("retry", "native")
    if retry:
        with store._transaction() as db:
            db.execute("UPDATE body_job SET status='pending'")
        if problem == "native":

            async def native(*args, **kwargs):
                return "Already has visible text"

            monkeypatch.setattr("library.share_index.body.extract", native)
    rid = uuid4()
    projection = dict(
        size=len(raw),
        digest=sha256(raw).hexdigest(),
        revision=str(rid),
        text="[Page 2]\nFig. 1: Sample caption",
    )

    def finish():
        if problem == "missing_receipt":
            raise ConnectorError("interrupted")
        if problem == "revoked":
            store.pause_grant(revoke=True)
        if problem == "changed":
            with store._transaction() as db:
                db.execute("UPDATE items SET modified='44'")

    @asynccontextmanager
    async def connect(account, password):
        assert store.grant_status() == ("blocked", None)
        yield Session({path: None if problem == "different" else raw}, end=finish)

    service = ShareIndexer(
        store,
        SimpleNamespace(connect=connect),
        "fixture",
        grant=SimpleNamespace(account="a", open=lambda _: "fixture"),
        check_memory=lambda: None,
    )
    if problem == "inactive":
        store.pause_grant()
    if problem in ("success", "retry"):
        due = store.grant_status()
        await apply_one(service, key, rid, projection, retry=retry)
        assert store.grant_status() == due
        assert store.search("Sample caption") == [dict(id=path, path=path, excerpt="正文匹配")]
        with pytest.raises(ValueError):
            await apply_one(service, key, rid, projection)
        store.pause_grant(revoke=True)
        assert not store.search("Sample caption")
    else:
        with pytest.raises((ConnectorError, ValueError)):
            await apply_one(service, key, rid, projection, retry=retry)
        with store._transaction() as db:
            assert db.execute("SELECT count(*) FROM body_content").fetchone()[0] == 0
            assert db.execute("SELECT status FROM body_job").fetchone()[0] == (
                "pending" if retry else "no_text"
            )
