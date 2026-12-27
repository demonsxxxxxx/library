"""Synthetic current-source and worker checks for the private knowledge store."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import sqlite3

import pytest

from library.share_index.knowledge import Fragment, KnowledgeIndex
from test_share_partitions import A, open_store, populate
from test_share_partitions import store as fixture

store = fixture
DOC = Fragment(
    id="a",
    scope="园区",
    subject="前台",
    title="登记",
    revision="same",
    locator="第 1 段",
    text="工牌对应出入凭证。",
    origin="synthetic",
    allowed=True,
)
NOTE = replace(DOC, id="b", locator="第 2 段", text="出入凭证核验见 BK-123。")
BODY = "📄 说明\n" + DOC.text + "\n" + NOTE.text
ROW = dict(id="a", role="术语", quote=DOC.text, aliases=[["工牌", "出入凭证"]], refs=[])
REF = dict(id="b", role="导航", quote=NOTE.text, aliases=[], refs=["BK-123"])


@pytest.fixture
async def index(store):
    await populate(store)
    with store._transaction() as db:
        assert not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name LIKE 'knowledge_%'"
        ).fetchone()
        db.execute("DELETE FROM body_content WHERE digest='same'")
        db.execute(
            """INSERT INTO body_content(digest,parser,suffix,text)
            SELECT digest,parser,'.docx',? FROM body_job WHERE path=?""",
            (BODY, A),
        )
    return KnowledgeIndex(store.bodies, rules="1")


def test_reopen_and_recompile_only_changed_fragment(index, tmp_path):
    assert index.refresh(A, [DOC, NOTE]) == 2
    one, two = index.claim(limit=2)
    clues = index.publish(one, {**ROW, "aliases": [*ROW["aliases"], ["工牌", "不存在"]]})
    assert clues.rejected == ("alias",)
    index.publish(two, REF)
    other = KnowledgeIndex(open_store(tmp_path).bodies, rules="1")
    assert other.refresh(A, [NOTE, DOC]) == 0
    assert other.claim(limit=10) == []
    (link,) = other.links(DOC.scope, DOC.subject, "工牌")
    assert (link.kind, link.target, link.path, link.revision, link.locator) == (
        "alias",
        "出入凭证",
        A,
        DOC.revision,
        DOC.locator,
    )
    assert BODY[link.start : link.start + link.length] == DOC.text
    assert not other.links("其他", DOC.subject, "工牌")
    assert not other.links(DOC.scope, "其他", "工牌")
    assert other.refresh(A, [replace(DOC, title="新标题"), NOTE]) == 1
    assert not other.links(DOC.scope, DOC.subject, "工牌")
    (reference,) = other.links(DOC.scope, DOC.subject, "BK-123")
    assert reference.kind == "reference"
    assert BODY[reference.start : reference.start + reference.length] == NOTE.text
    (pending,) = other.claim(limit=10)
    assert pending.id == DOC.id
    with pytest.raises(ValueError):
        other.publish(one, ROW)
    other.publish(pending, ROW)


def test_rules_change_invalidates_claim_and_completed_link(index, store):
    index.refresh(A, [DOC, NOTE])
    old, other = index.claim(limit=2)
    index.publish(other, REF)
    changed = KnowledgeIndex(store.bodies, rules="2")
    assert not changed.links(DOC.scope, DOC.subject, "BK-123")
    assert changed.refresh(A, [DOC, NOTE]) == 2
    with pytest.raises(ValueError):
        index.publish(old, ROW)
    assert not index.links(DOC.scope, DOC.subject, "BK-123")
    assert len(changed.claim(limit=3)) == 2


def test_expired_worker_cannot_commit_before_or_after_retry(index, store, monkeypatch):
    clock = 100.0
    monkeypatch.setattr("library.share_index.knowledge.time.time", lambda: clock)
    index.refresh(A, [DOC])
    (old,) = index.claim(limit=1, lease_seconds=2)
    clock = 102.0
    with pytest.raises(ValueError):
        index.publish(old, ROW)
    (fresh,) = index.claim(limit=1)
    assert fresh.id == old.id and fresh.token != old.token
    for invalid in (old, replace(fresh, fingerprint="mismatch")):
        with pytest.raises(ValueError):
            index.publish(invalid, ROW)
    with pytest.raises(ValueError, match="literal"):
        index.publish(fresh, {**ROW, "quote": "拼接的引文"})
    assert not index.links(DOC.scope, DOC.subject, "工牌")
    index.publish(fresh, ROW)
    with pytest.raises(ValueError):
        index.publish(fresh, ROW)
    with store._transaction() as db:
        assert tuple(
            db.execute("SELECT attempts,verified,token FROM knowledge_task").fetchone()
        ) == (2, 1, None)


def test_concurrent_claims_are_disjoint(index):
    index.refresh(A, [DOC, NOTE])
    with ThreadPoolExecutor(max_workers=3) as pool:
        batches = list(pool.map(lambda _: index.claim(limit=1), range(3)))
    assert sorted(job.id for batch in batches for job in batch) == [DOC.id, NOTE.id]


@pytest.mark.parametrize(
    "change", [dict(origin="mixed"), dict(origin="ocr"), dict(origin="native"), dict(allowed=False)]
)
def test_unapproved_fragment_ends_visibility_and_invalidates_work(index, change):
    index.refresh(A, [DOC, NOTE])
    old, other = index.claim(limit=2)
    index.publish(other, REF)
    assert index.refresh(A, [replace(doc, **change) for doc in (DOC, NOTE)]) == 0
    assert not index.links(DOC.scope, DOC.subject, "BK-123")
    assert not index.claim(limit=2)
    with pytest.raises(ValueError):
        index.publish(old, ROW)


def test_bad_refresh_or_interrupted_write_rolls_back(index, store):
    index.refresh(A, [DOC])
    (job,) = index.claim(limit=1)
    for broken in ([DOC, DOC], [replace(DOC, text="缺失")], [replace(DOC, revision="other")]):
        with pytest.raises(ValueError):
            index.refresh(A, broken)
    with store._transaction() as db:
        db.execute("""CREATE TRIGGER stop_completion BEFORE UPDATE OF verified ON knowledge_task
            WHEN NEW.verified=1 BEGIN SELECT RAISE(ABORT,'injected failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        index.publish(job, ROW)
    with store._transaction() as db:
        assert not db.execute("SELECT 1 FROM knowledge_link").fetchone()
        db.execute("DROP TRIGGER stop_completion")
    index.publish(job, ROW)
    store.clear()
    assert not index.links(DOC.scope, DOC.subject, "工牌")
    with store._transaction() as db:
        assert not db.execute("SELECT 1 FROM knowledge_task").fetchone()
        assert not db.execute("SELECT 1 FROM knowledge_link").fetchone()


def test_revocation_survives_error_elsewhere_in_inventory(index):
    index.refresh(A, [DOC, NOTE])
    first, second = index.claim(limit=2)
    index.publish(first, ROW)
    with pytest.raises(ValueError):
        index.refresh(
            A,
            [
                replace(DOC, allowed=False),
                replace(NOTE, allowed=False),
                replace(DOC, id="bad", revision=""),
            ],
        )
    assert not index.links(DOC.scope, DOC.subject, "工牌")
    with pytest.raises(ValueError):
        index.publish(second, REF)


def test_owner_restart_releases_claims_but_second_worker_does_not(index, store, tmp_path):
    index.refresh(A, [DOC, NOTE])
    first, old = index.claim(limit=2)
    index.publish(first, ROW)
    assert KnowledgeIndex(store.bodies, rules="1").claim(limit=2) == []
    owner = open_store(tmp_path)
    # Merely opening the search catalogue must not invalidate compiler work.
    with owner._transaction() as db:
        token = db.execute("SELECT token FROM knowledge_task WHERE id=?", (old.id,)).fetchone()[0]
        assert token == old.token
    reopened = KnowledgeIndex(owner.bodies, rules="1")
    assert reopened.links(DOC.scope, DOC.subject, "工牌")
    with pytest.raises(ValueError):
        reopened.publish(old, REF)
    (pending,) = reopened.claim(limit=1)
    assert pending.id == old.id and pending.token != old.token
    reopened.publish(pending, REF)


def test_lookup_and_publish_join_current_path_by_primary_key(index, store, monkeypatch):
    from contextlib import contextmanager

    statements = []
    transaction = store._transaction

    @contextmanager
    def traced():
        with transaction() as db:
            db.set_trace_callback(statements.append)
            yield db

    index.refresh(A, [DOC])
    monkeypatch.setattr(store, "_transaction", traced)
    (job,) = index.claim(limit=1)
    index.publish(job, ROW)
    assert index.links(DOC.scope, DOC.subject, "工牌")
    sql = [s for s in statements if s.lstrip().startswith("SELECT") and "knowledge_task t" in s]
    assert len(sql) == 3
    with transaction() as db:
        for statement in sql:
            plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + statement)]
            assert any(
                "SEARCH i USING PRIMARY KEY" in step and "path=?" in step for step in plan
            ), plan
