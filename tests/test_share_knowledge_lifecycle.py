"""Exercise knowledge invalidation in the private catalogue's SQLite transactions."""

import time
from contextlib import contextmanager
from dataclasses import replace

import pytest

from library.share_index.connector import ConnectorError
from library.share_index.knowledge import Fragment, KnowledgeIndex
from test_share_partitions import A, B, P, Q, Listing, due, open_store, populate, tick
from test_share_partitions import store as fixture

store = fixture
FIRST = Fragment(
    id="one",
    scope="园区",
    subject="东门",
    title="门岗用语",
    revision="shared",
    locator="p1",
    text="工牌对应出入凭证。",
    origin="synthetic",
    allowed=True,
)
SECOND = replace(FIRST, id="two", subject="西门")
NOTE = replace(FIRST, id="note", locator="p1-note", text="访客须登记。")
TEXT = FIRST.text + "\n" + NOTE.text


def alias(doc):
    return dict(id=doc.id, role="术语", aliases=[["工牌", "出入凭证"]], refs=[], quote=doc.text)


def check_rows(db, paths, links):
    rows = db.execute("SELECT path FROM knowledge_task ORDER BY path")
    assert [r[0] for r in rows] == sorted(paths)
    assert db.execute("SELECT count(*) FROM knowledge_link").fetchone()[0] == links


async def shared_pair(store, left=A, right=B):
    """Publish two paths to one body. Keep the second compilation in flight."""
    tree = await populate(store)
    tree[P] = {left.rsplit("/", 1)[1]: 2}
    tree[Q] = {right.rsplit("/", 1)[1]: 2}
    due(store, P, Q)
    await tick(store, tree)
    gen, entries = store.bodies.batch()
    text = "[Page 1]\n" + TEXT if left.endswith(".pdf") else TEXT
    rows = [(p, n, t, FIRST.revision, "ready", text, p == right) for p, n, t in entries]
    store.bodies.publish((gen, rows, 0, 0))
    assert store.bodies.status()["unique_texts"] == 1

    idx = KnowledgeIndex(store.bodies, rules="r1")
    idx.refresh(left, [FIRST])
    idx.refresh(right, [SECOND])
    jobs = {job.id: job for job in idx.claim(limit=20)}
    idx.publish(jobs[FIRST.id], alias(FIRST))
    assert idx.links(FIRST.scope, FIRST.subject, "工牌")
    return tree, idx, jobs[SECOND.id]


@pytest.mark.parametrize("stamp", [None, 3], ids=["missing", "modified"])
async def test_same_generation_invalidation_rolls_back_with_the_slice(store, monkeypatch, stamp):
    tree, idx, second = await shared_pair(store)
    idx.publish(second, alias(SECOND))
    tree[P] = {} if stamp is None else {"one.docx": stamp}
    due(store, P)
    apply_changes = store.bodies.apply_changes
    injected = ConnectorError("source_read")

    def abort(db, generation):
        apply_changes(db, generation)
        check_rows(db, [B], 1)
        raise injected

    with monkeypatch.context() as patch:
        patch.setattr(store.bodies, "apply_changes", abort)
        with pytest.raises(ConnectorError) as error:
            await tick(store, tree)
        assert error.value is injected
    with store._transaction() as db:
        check_rows(db, [A, B], 2)

    assert await tick(store, tree) == [P]
    with store._transaction() as db:
        check_rows(db, [B], 1)
    assert idx.links(FIRST.scope, FIRST.subject, "工牌") == []
    assert idx.links(SECOND.scope, SECOND.subject, "工牌")


async def test_full_publication_invalidates_changed_path_before_body_reconcile(store, tmp_path):
    tree, idx, second = await shared_pair(store)
    idx.publish(second, alias(SECOND))
    tree[P]["one.docx"] = 3
    assert store.begin("full") and store.phase("full", "scanning")
    generation = store.start_generation("full")
    assert await store.scan_part(Listing(tree), generation, "full", time.monotonic() + 60)
    assert store.phase("full", "publishing")
    store.publish_catalogue("full", generation)
    with store._transaction() as db:
        check_rows(db, [B], 1)

    reopened = open_store(tmp_path)
    assert reopened.bodies.reconcile() == generation
    current = KnowledgeIndex(reopened.bodies, rules="r1")
    assert current.links(FIRST.scope, FIRST.subject, "工牌") == []
    assert current.links(SECOND.scope, SECOND.subject, "工牌")
    assert current.claim(limit=20) == []


def activate(store, envelope):
    assert store.begin("resume") and store.phase("resume", "scanning")
    assert store.activate_grant("resume", envelope, time.time() + 600)
    assert store.phase("resume", "succeeded")


async def test_regrant_cannot_restore_old_links_or_publish_an_identical_old_job(store):
    _, idx, stale = await shared_pair(store)
    store.pause_grant(revoke=True)
    with store._transaction() as db:
        check_rows(db, [], 0)
    assert idx.links(FIRST.scope, FIRST.subject, "工牌") == []
    assert idx.claim(limit=20) == []

    activate(store, b"renewed")
    assert idx.links(FIRST.scope, FIRST.subject, "工牌") == []
    idx.refresh(B, [SECOND])
    (current,) = idx.claim(limit=20)
    assert current.id == stale.id
    with pytest.raises(ValueError):
        idx.publish(stale, alias(SECOND))
    idx.publish(current, alias(SECOND))
    assert idx.links(SECOND.scope, SECOND.subject, "工牌")


async def test_blocked_grant_fences_new_work_and_keeps_verified_links(store):
    _, idx, stale = await shared_pair(store)
    idx.refresh(A, [FIRST, NOTE])
    envelope = store.reserve_grant()
    assert envelope and store.grant_status()[0] == "blocked"
    assert idx.links(FIRST.scope, FIRST.subject, "工牌") == []
    assert idx.claim(limit=20) == []
    with pytest.raises(ValueError):
        idx.publish(stale, alias(SECOND))

    activate(store, envelope)
    assert idx.links(FIRST.scope, FIRST.subject, "工牌")
    jobs = {job.id: job for job in idx.claim(limit=20)}
    assert set(jobs) == {NOTE.id, SECOND.id}
    with pytest.raises(ValueError):
        idx.publish(stale, alias(SECOND))
    idx.publish(jobs[SECOND.id], alias(SECOND))
    assert idx.links(SECOND.scope, SECOND.subject, "工牌")


async def test_grant_rotation_and_same_grant_resume_with_recursive_triggers(store, monkeypatch):
    _, idx, _ = await shared_pair(store)
    transaction = store._transaction

    @contextmanager
    def recursive():
        with transaction() as db:
            db.execute("PRAGMA recursive_triggers=ON")
            yield db

    monkeypatch.setattr(store, "_transaction", recursive)
    for _ in range(2):
        active = store.reserve_grant()
        assert active
        activate(store, active)
        assert idx.links(FIRST.scope, FIRST.subject, "工牌")
    activate(store, b"rotated")
    with store._transaction() as db:
        check_rows(db, [], 0)


async def test_ocr_rewrite_invalidates_all_paths_at_the_same_digest(store, monkeypatch):
    monkeypatch.setenv("LIBRARY_PRIVATE_OCR_QUEUE", "1")
    reopened = open_store(store.path.parent)
    left, right = P + "/one.pdf", Q + "/two.pdf"
    _, idx, stale = await shared_pair(reopened, left, right)
    completion = reopened.bodies.ocr
    row = completion.next()
    assert row["digest"] == FIRST.revision
    native = {1: TEXT}
    row = completion.save(row, 1, 2, native, "", {"page": 1, "route": "native"}, False)
    with reopened._transaction() as db:
        check_rows(db, [left, right], 1)

    evidence = {"page": 2, "route": "scan", "added": True}
    completed = completion.save(row, 2, 2, native, "新增门岗说明", evidence, True)
    assert completed["state"] == "enriched" and completed["digest"] == FIRST.revision
    with reopened._transaction() as db:
        check_rows(db, [], 0)
    assert {hit["path"] for hit in reopened.search("::新增门岗说明")} == {left, right}
    with pytest.raises(ValueError, match="OCR-enriched"):
        idx.refresh(left, [FIRST])
    assert idx.links(FIRST.scope, FIRST.subject, "工牌") == []
    with pytest.raises(ValueError):
        idx.publish(stale, alias(SECOND))
