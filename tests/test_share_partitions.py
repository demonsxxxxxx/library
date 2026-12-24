"""Real private SQLite catalogue; stand in only for the SMB wire and its clock."""

import asyncio
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from library.share_index import partitions
from library.share_index.body import BodyQueue, Plan
from library.share_index.extract import DOCREADER_REVISION
from library.share_index.catalogue import CatalogueStore
from library.share_index.connector import BodyScope, CatalogueSession, ConnectorError
from library.share_index.service import ShareIndexer
from tools.share_content_rollback import restore_paths

PLAN = Plan(BodyScope("active", ("data",)), workers=4, incremental=True)
P = "active/P/data"
Q = "active/P2/data"
A = P + "/one.docx"
B = Q + "/two.docx"


def open_store(path):
    store = CatalogueStore(path, "fixture")
    store.bodies = BodyQueue(store, PLAN)
    return store


@pytest.fixture
def store(tmp_path):
    s = open_store(tmp_path)
    with s._transaction() as db:
        db.execute(
            "INSERT INTO saved_grant VALUES(1,?,'active',?)", (b"fixture", time.time() + 600)
        )
    return s


class Listing(CatalogueSession):
    def __init__(self, tree, fail=False):
        self.tree = tree
        self.seen = []
        self.fail = fail

    async def listing(self, path):
        self.seen.append(path)
        if path not in self.tree:
            raise ConnectorError("source_changed")
        return [
            (
                path + "/" + name if path else name,
                stamp is None,
                0 if stamp is None else 100,
                stamp or 1,
            )
            for name, stamp in self.tree[path].items()
        ]

    async def finish(self):
        if self.fail:
            raise ConnectorError("source_read")


def fixture_tree():
    return {
        "": {"active": None},
        "active": {"P": None, "P2": None},
        "active/P": {"data": None},
        "active/P2": {"data": None},
        P: {"one.docx": 1},
        Q: {"two.docx": 1},
    }


async def tick(s, tree, fail=False):
    assert s.begin("tick") and s.phase("tick", "scanning")
    session = Listing(tree, fail)
    try:
        await partitions.refresh_slice(s, session, "tick", time.monotonic() + 60)
    except ConnectorError:
        s.phase("tick", "failed", "source_read")
        raise
    return session.seen


async def populate(store):
    tree = fixture_tree()
    for _ in range(4):
        await tick(store, tree)
    assert store.status()["catalogue"]["files"] == 2
    gen, entries = store.bodies.batch()
    store.bodies.publish(
        (
            gen,
            [(p, n, t, "same", "ready", "administrative field", p == B) for p, n, t in entries],
            0,
            0,
        )
    )
    assert store.bodies.status()["unique_texts"] == 1
    assert {hit["path"] for hit in store.search("administrative field")} == {A, B}
    return tree


def due(store, *paths):
    with store._transaction() as db:
        db.execute("UPDATE directory_clock SET due=?", (time.time() + 10000,))
        db.executemany("UPDATE directory_clock SET due=0 WHERE path=?", [(p,) for p in paths])


async def test_resumption_and_atomic_delta(store, tmp_path, monkeypatch):
    tree = await populate(store)
    s = open_store(tmp_path)
    assert s.status()["refresh"]["slices"] == 4
    monkeypatch.setattr(s.bodies, "plan_jobs", lambda *_: pytest.fail("full rebuild on delta"))
    due(s, P)
    tree[P] = {"one.docx": 2, "new.pdf": 5}
    with pytest.raises(ConnectorError):
        await tick(s, tree, True)
    assert s.status()["refresh"]["slices"] == 4
    assert len(s.search("administrative field")) == 2
    assert await tick(s, tree) == [P]
    state = s.status()
    assert state["catalogue"]["modified"] == state["catalogue"]["added"] == 1
    assert state["catalogue"]["missing"] == 0 and state["catalogue"]["files"] == 3
    assert state["parsing"]["counts"] == {"ready": 1, "pending": 2}
    assert [x["path"] for x in s.search("administrative field")] == [B]
    assert not s.search("/P/ :: administrative field")
    due(s, "active")
    del tree["active"]["P2"]
    await tick(s, tree)
    assert s.status()["catalogue"]["missing"] == 1
    assert s.status()["parsing"]["unique_texts"] == 0
    assert not s.search("administrative field")
    assert s.status()["catalogue"]["files"] == 2
    s.clear()
    assert s.status()["refresh"]["directories"] == 0


async def test_lost_source_refresh_parent_and_respect_revoke(store):
    tree = await populate(store)
    due(store, P)
    del tree[P], tree["active/P"]["data"]
    with pytest.raises(ConnectorError):
        await tick(store, tree)
    assert store.status()["catalogue"]["files"] == 2
    assert "active/P" in await tick(store, tree)
    assert store.status()["catalogue"]["missing"] == 1
    assert store.begin("stale") and store.phase("stale", "scanning")
    gen, _ = partitions.select_slice(store, "stale", time.time())
    assert store.phase("stale", "publishing")
    store.pause_grant(revoke=True)
    with pytest.raises(ConnectorError):
        partitions.apply_slice(store, "stale", gen, {Q: []}, time.time())
    assert store.status()["catalogue"]["files"] == 1
    assert not store.search("administrative field")


async def test_empty_root_and_removed_parent(store):
    tree = await populate(store)
    due(store, "")
    with pytest.raises(ConnectorError):
        await tick(store, {"": {}})
    assert store.status()["catalogue"]["files"] == 2
    due(store, "active", "active/P", P)
    del tree["active"]["P"], tree["active/P"], tree[P]
    assert await tick(store, tree) == ["active"]
    assert store.status()["catalogue"]["files"] == 1
    assert [h["path"] for h in store.search("administrative field")] == [B]


async def test_known_directory_edit_reaches_first_batch_and_drains(store):
    tree = await populate(store)
    tree[P].update({f"old{i}.pdf": 1 for i in range(150)})
    due(store, P)
    await tick(store, tree)
    with store._transaction() as db:
        db.execute("DELETE FROM body_edits")  # Pre-existing background queue.
    tree[Q]["revision.docx"] = 2
    due(store, Q)
    await tick(store, tree)
    gen, rows = store.bodies.batch()
    assert rows[0][0] == Q + "/revision.docx" and len(set(r[0] for r in rows)) == 96
    assert rows[1][0].startswith(P + "/old")
    p, n, t = rows[0]
    store.bodies.publish((gen, [(p, n, t, "new", "ready", "revised field", False)], 0, 0))
    assert store.bodies.status()["pending_edits"] == 0 and store.search("revised field")


async def test_service_scheduled_slice_vs_manual_full(store):
    tree = await populate(store)
    due(store, Q)
    sessions = []

    @asynccontextmanager
    async def connect(user, password):
        assert store.grant_status() == ("blocked", None)
        sessions.append(Listing(tree))
        yield sessions[-1]

    index = ShareIndexer(
        store,
        SimpleNamespace(connect=connect),
        "private",
        grant=SimpleNamespace(account="fixture", open=lambda _: "synthetic"),
        check_memory=lambda: None,
    )
    try:
        index.sync_now(scheduled=True)
        await asyncio.wait_for(index._job, 5)
        assert sessions[-1].seen == [Q]
        assert index.status()["phase"] == "succeeded"
        assert index.status()["sync"]["interval_minutes"] == 10
        index.sync_now()
        await asyncio.wait_for(index._job, 5)
        assert set(sessions[-1].seen) == set(tree)
        assert index.status()["phase"] == "succeeded"
        assert store.bodies.batch() is None
        assert len(store.search("administrative field")) == 2
    finally:
        await index.stop()


@pytest.mark.parametrize("conflict", [False, True])
async def test_migrate_legacy_text_once_or_rollback(store, tmp_path, conflict):
    tree = fixture_tree()
    for _ in range(4):
        await tick(store, tree)
    with store._transaction() as db:
        db.execute("UPDATE body_job SET digest='same',status='ready',attempts=1")
        db.executemany(
            "INSERT INTO documents VALUES(?,?,?,?,?,?,?)",
            [
                (
                    str(i),
                    p,
                    "same",
                    1,
                    100,
                    DOCREADER_REVISION,
                    "other text" if conflict and i else "administrative field",
                )
                for i, p in enumerate((A, B))
            ],
        )
    if conflict:
        with pytest.raises(ValueError, match="inconsistent"):
            open_store(tmp_path)
        with store._transaction() as db:
            assert db.execute("SELECT count(*) FROM documents").fetchone()[0] == 2
            assert db.execute("SELECT count(*) FROM body_content").fetchone()[0] == 0
        return
    for _ in range(2):
        s = open_store(tmp_path)
        assert s.bodies.batch() is None
        assert s.status()["parsing"]["unique_texts"] == 1
        assert len(s.search("administrative field")) == 2
        assert [item["path"] for item in s.search("/P/ :: administrative field")] == [A]
        with s._transaction() as db:
            assert db.execute("SELECT count(*) FROM documents").fetchone()[0] == 0
            assert (
                db.execute(
                    "SELECT count(*) FROM content_fts WHERE content_fts MATCH 'administrative'"
                ).fetchone()[0]
                == 1
            )


async def test_reader_change_keeps_completed_rows_but_cannot_serve_or_reuse_them(store, tmp_path):
    tree = await populate(store)
    with store._transaction() as db:
        db.execute("UPDATE body_plan SET policy='previous-reader'")
        db.execute("UPDATE body_content SET parser=3")
        db.execute("UPDATE body_job SET parser=3")
        db.execute("UPDATE body_job SET status='pending',digest=NULL WHERE path=?", (B,))
    reopened = open_store(tmp_path)
    assert not reopened.search("administrative field")
    gen, entries = reopened.bodies.batch()
    assert [row[0] for row in entries] == [B]
    assert reopened.bodies.status()["counts"] == {"legacy": 1, "pending": 1}
    assert not reopened.bodies.cached(("same", DOCREADER_REVISION, ".docx"))
    assert not reopened.search("administrative field")
    with reopened._transaction() as db:
        assert (
            db.execute("SELECT text FROM body_content WHERE parser=3").fetchone()[0]
            == "administrative field"
        )
    path, size, stamp = entries[0]
    reopened.bodies.publish(
        (gen, [(path, size, stamp, "same", "ready", "current field", False)], 0, 0)
    )
    assert [hit["path"] for hit in reopened.search("current field")] == [B]
    assert not reopened.search("administrative field")
    tree[P]["one.docx"] = 2
    due(reopened, P)
    await tick(reopened, tree)
    assert [row[0] for row in reopened.bodies.batch()[1]] == [A]
    assert reopened.bodies.status()["counts"] == {"pending": 1, "ready": 1}
    with reopened._transaction() as db:
        assert not db.execute("SELECT 1 FROM body_content WHERE parser=3").fetchone()


async def test_recovery_preserves_current_paths_and_revocation(store, tmp_path):
    await populate(store)
    store.pause_grant(revoke=True)
    with store._transaction() as db:
        assert restore_paths(db) == 2
        assert not db.execute("SELECT 1 FROM saved_grant").fetchone()
        assert {r[0] for r in db.execute("SELECT path FROM documents")} == {A, B}
        assert (
            db.execute(
                "SELECT count(*) FROM body_fts WHERE body_fts MATCH 'administrative'"
            ).fetchone()[0]
            == 2
        )
    assert open_store(tmp_path).bodies.status()["unique_texts"] == 1


async def test_incomplete_recovery_rolls_back(store):
    await populate(store)
    with store._transaction() as db:
        db.execute("DELETE FROM items WHERE path=?", (B,))
    with store._transaction() as db:
        with pytest.raises(ValueError, match="published sources"):
            restore_paths(db)
        assert not db.execute("SELECT 1 FROM documents").fetchone()
        assert db.execute("SELECT count(*) FROM body_content").fetchone()[0] == 1
