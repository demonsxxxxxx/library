"""Regression: reader upgrades must not withdraw published catalogue evidence."""

import json
import sqlite3
import time
from hashlib import sha256

import pytest

from library.share_index import ocr_queue, publication
from library.share_index.body import BodyQueue, Plan
from library.share_index.catalogue import CatalogueStore
from library.share_index.connector import ConnectorError
from library.share_index.extract import DOCREADER_REVISION as NEW
from test_share_body import A, SCOPE, Session, publish, run

PDF = "active/Alpha/data/old.pdf"
COPY = "active/Beta/data/copy.pdf"
OLD = 4
COMMIT = "71c32af9273482e0dad013d0e3bea2f4d719516c"
PLAN = Plan(SCOPE)
RAW = b"source-pdf"
DIGEST = sha256(RAW).hexdigest()
NATIVE = "[Page 1]\nNative evidence"


def reopen(directory, plan=PLAN):
    s = CatalogueStore(directory, "scope")
    s.bodies = BodyQueue(s, plan)
    return s


@pytest.fixture
def prior(tmp_path, monkeypatch):
    monkeypatch.delenv("LIBRARY_PRIVATE_OCR_QUEUE", raising=False)
    s = reopen(tmp_path)
    publish(s, {PDF: (RAW, 1), A: (b"word", 1)})
    old_key = json.dumps([SCOPE.root, SCOPE.branches, None, COMMIT, OLD])
    with s._transaction() as db:
        db.execute(
            "INSERT INTO saved_grant VALUES(1,?,'active',?)", (b"fixture", time.time() + 600)
        )
        db.execute("UPDATE body_plan SET generation='one',policy=?", (old_key,))
        db.execute("INSERT INTO directory_cursor VALUES(1,'one',?,22)", (old_key,))
        for path, data, text, suffix in (
            (PDF, RAW, NATIVE, ".pdf"),
            (A, b"word", "Old title", ".docx"),
        ):
            digest = sha256(data).hexdigest()
            db.execute(
                "INSERT INTO body_job VALUES(?,?,'1',4,'ready',1,?,0)", (path, len(data), digest)
            )
            db.execute(
                "INSERT INTO body_content(digest,parser,suffix,text) VALUES(?,4,?,?)",
                (digest, suffix, text),
            )
        db.execute("""CREATE TABLE body_ocr(
            digest TEXT PRIMARY KEY, parser INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
            total INTEGER NOT NULL DEFAULT 0, seen INTEGER NOT NULL DEFAULT 0,
            sent INTEGER NOT NULL DEFAULT 0, extra TEXT NOT NULL DEFAULT '{}',
            evidence TEXT NOT NULL DEFAULT '[]', attempts INTEGER NOT NULL DEFAULT 0,
            due REAL NOT NULL DEFAULT 0, updated REAL NOT NULL DEFAULT 0)""")
        db.execute("CREATE INDEX ocr_due ON body_ocr(state,due)")
        db.execute(
            """INSERT INTO body_ocr VALUES(?,4,'pending',3,2,1,?,?,0,0,17)""",
            (
                DIGEST,
                json.dumps({"2": "Second page OCR"}),
                json.dumps(
                    [{"page": 1, "route": "native"}, {"page": 2, "route": "scan", "added": True}]
                ),
            ),
        )
    monkeypatch.setenv("LIBRARY_PRIVATE_OCR_QUEUE", "1")
    return tmp_path


def test_adopt_preserves_paths_and_checkpoint(prior):
    for _ in range(2):
        s = reopen(prior)
        assert len(s.search("Old title")) == 1
        assert s.search("::Native evidence")[0]["excerpt"].endswith("1 页")
        assert not s.search("Second page OCR")
        assert not s.bodies.batch()
        assert s.bodies.status()["counts"] == {"ready": 2}
        assert s.bodies.status()["unique_texts"] == 2
        with s._transaction() as db:
            assert (
                db.execute(
                    "SELECT slices FROM directory_cursor WHERE policy=?", (PLAN.key,)
                ).fetchone()[0]
                == 22
            )
            assert ocr_queue.enroll(db) == 0
    task = s.bodies.ocr
    row = task.next()
    assert (row["parser"], row["seen"], row["sent"], row["updated"]) == (4, 2, 1, 17)
    task.save(row, 3, 3, {1: "Native evidence"}, "", {"page": 3, "route": "blank"}, False)
    s = reopen(prior)
    assert not s.bodies.ocr.next()
    assert s.search("Second page OCR")[0]["excerpt"].endswith("2 页")
    assert not s.bodies.cached((DIGEST, NEW, ".pdf"))
    s.pause_grant(revoke=True)
    assert not s.search("::Native evidence") and not s.search("Old title")


def test_scope_and_source_change_still_fence(prior):
    s = reopen(prior, Plan(SCOPE, "Beta"))
    assert not s.search("Old title") and not s.search("::Native evidence")
    assert not s.bodies.ocr.next()
    s = reopen(prior)
    row = s.bodies.ocr.next()
    publish(s, {A: (b"new word", 2)}, "two")
    assert not s.search("Old title")
    with pytest.raises(ConnectorError):
        s.bodies.ocr.save(row, 3, 3, {}, "", {"page": 3}, False)
    assert [x[0] for x in s.bodies.batch()[1]] == [A]
    with s._transaction() as db:
        assert not db.execute("SELECT 1 FROM body_content").fetchone()
        assert not db.execute("SELECT 1 FROM body_ocr").fetchone()


def test_bad_copy_rolls_back_ddl(prior):
    with sqlite3.connect(prior / "index.sqlite3") as db:
        db.execute("INSERT INTO body_ocr(digest,parser) VALUES(NULL,4)")
    with pytest.raises(sqlite3.IntegrityError):
        reopen(prior)
    with sqlite3.connect(prior / "index.sqlite3") as db:
        assert db.execute("SELECT seen FROM body_ocr WHERE digest=?", (DIGEST,)).fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM body_ocr").fetchone() == (2,)
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='prior_ocr'").fetchone()
        assert COMMIT in db.execute("SELECT policy FROM body_plan").fetchone()[0]


async def test_alias_is_new_work_and_versions_do_not_overwrite_each_other(prior, monkeypatch):
    s = reopen(prior)
    publish(s, {PDF: (RAW, 1), COPY: (RAW, 1), A: (b"word", 1)}, "two")

    async def parse(*args, **kw):
        return "[Page 1]\nNew native"

    monkeypatch.setattr("library.share_index.body.extract", parse)
    await run(s, Session({COPY: RAW}))
    assert [r["path"] for r in s.search("New native")] == [COPY]
    assert [r["path"] for r in s.search("Native evidence")] == [PDF]
    task = s.bodies.ocr
    old = task.next()
    task.fail(old, "ocr_error")
    new = task.next()
    assert new["parser"] == NEW and new["seen"] == 0 and new["attempts"] == 0
    task.save(new, 1, 1, {1: "New native"}, "New OCR", {"page": 1, "added": True}, True)
    assert [r["path"] for r in s.search("New OCR")] == [COPY]
    progress = s.bodies.status()["ocr"]
    assert progress["counts"] == {"pending": 1}  # R4 retry is still due.
    assert progress["checked_pages"] == 2 and progress["layout_pages"] == 2
    with s._transaction() as db:
        assert db.execute("SELECT seen FROM body_ocr WHERE parser=4").fetchone()[0] == 2
        db.execute("UPDATE body_ocr SET due=0 WHERE parser=4")
    task.save(task.next(), 3, 3, {1: "Native evidence"}, "", {"page": 3}, False)
    assert [r["path"] for r in s.search("Second page OCR")] == [PDF]
    progress = s.bodies.status()["ocr"]
    assert progress["counts"] == {"enriched": 1}
    assert progress["checked_pages"] == 3 and progress["layout_pages"] == 2
    with s._transaction() as db:
        db.execute("DELETE FROM body_job WHERE path=?", (COPY,))
        assert [r[0] for r in db.execute("SELECT parser FROM body_ocr")] == [4]
        db.execute("INSERT INTO content_fts(content_fts,rank) VALUES('integrity-check',1)")


def select(s, path):
    with s._transaction() as db:
        rowid = db.execute("SELECT rowid FROM body_job WHERE path=?", (path,)).fetchone()[0]
    publication.request(s.bodies, rowid)


def finished_pdf(prior):
    s = reopen(prior)
    task = s.bodies.ocr
    with pytest.raises(ValueError, match="checkpoint"):
        select(s, PDF)
    task.save(task.next(), 3, 3, {1: "Native evidence"}, "", {"page": 3}, False)
    return s


@pytest.mark.parametrize("result", ["parse", "no_text", "review", "ready", "changed"])
async def test_word_refresh(prior, monkeypatch, result):
    s = reopen(prior)
    select(s, A)

    async def parse(*a, **kw):
        if result == "parse":
            raise ocr_queue.ExtractError("parse")
        if result == "no_text":
            return ""
        if result == "review":
            return "Lost the original"
        return "Old title\nNew paragraph"

    monkeypatch.setattr("library.share_index.body.extract", parse)
    assert s.search("Old title")
    await run(s, Session({A: b"edit" if result == "changed" else b"word"}))
    assert bool(s.search("Old title")) == (result != "changed")
    assert bool(s.search("New paragraph")) == (result == "ready")
    assert not s.search("Lost the original")
    with s._transaction() as db:
        assert db.execute("SELECT parser FROM body_job WHERE path=?", (A,)).fetchone()[0] == (
            NEW if result in ("ready", "changed") else OLD
        )
        if result in ("review", "parse", "no_text"):
            assert db.execute("SELECT state FROM reader_refresh").fetchone()[0] == result
            assert not db.execute("SELECT 1 FROM body_content WHERE parser=?", (NEW,)).fetchone()


@pytest.mark.parametrize("result", ["ready", "review", "limit", "revoke", "removed", "replaced"])
async def test_pdf_refresh(prior, monkeypatch, result):
    s = finished_pdf(prior)
    select(s, PDF)

    async def parse(*a, **kw):
        return NATIVE + "\nNew paragraph"

    monkeypatch.setattr("library.share_index.body.extract", parse)
    await run(s, Session({PDF: RAW}))
    s = reopen(prior)
    assert s.search("Second page OCR") and not s.search("New paragraph")
    assert s.bodies.status()["unique_texts"] == 2  # The candidate is not published yet.
    task = s.bodies.ocr
    row = task.next()
    assert row["parser"] == NEW and row["seen"] == 0
    native = {1: "Native evidence\nNew paragraph"}
    row = task.save(row, 1, 3, native, "", {"page": 1}, False)
    if result == "replaced":
        await task.process(row, b"x" * len(RAW), isolated_memory=False)
        assert not s.search("Second page OCR") and not s.search("New paragraph")
        assert s.search("Old title")
        assert [entry[0] for entry in s.bodies.batch()[1]] == [PDF]
        assert task.next() is None
        return
    if result == "removed":
        publish(s, {A: (b"word", 1)}, "two")
        s.bodies.reconcile()
        assert not s.search("Second page OCR")
        with s._transaction() as db:
            for table in ("body_ocr", "reader_refresh", "body_content"):
                assert not db.execute(f"SELECT 1 FROM {table} WHERE digest=?", (DIGEST,)).fetchone()
        return
    if result == "revoke":
        s.pause_grant(revoke=True)
        assert not s.search("Second page OCR") and task.next() is None
        with pytest.raises(ConnectorError):
            task.save(row, 2, 3, native, "", {"page": 2}, False)
        return
    if result == "limit":
        task.fail(row, "limit")
    else:
        row = task.save(
            row,
            2,
            3,
            native,
            "Second page OCR" if result == "ready" else "Different",
            {"page": 2, "added": True},
            True,
        )
        assert s.search("Second page OCR") and not s.search("New paragraph")
        task.save(row, 3, 3, native, "", {"page": 3}, False)
    assert s.search("Second page OCR")[0]["excerpt"].endswith("2 页")
    assert bool(s.search("New paragraph")) == (result == "ready")
    assert task.next() is None
    with s._transaction() as db:
        assert db.execute("SELECT count(*) FROM body_ocr").fetchone()[0] == 1
        assert (
            db.execute("SELECT count(*) FROM body_content WHERE suffix='.pdf'").fetchone()[0] == 1
        )
        assert db.execute("SELECT parser FROM body_job WHERE path=?", (PDF,)).fetchone()[0] == (
            NEW if result == "ready" else OLD
        )


@pytest.mark.parametrize("changed", ["none", "raster", "policy", "review"])
async def test_layout_is_reused_only_on_exact_match(prior, monkeypatch, changed):
    s = reopen(prior)
    calls = []
    jpeg = "YQ=="

    async def raster(*a, raster, **kw):
        return json.dumps(
            [3, [[1, "native", None], [2, "native", None], [3, "scan", jpeg]][raster[0] - 1 :]]
        )

    async def recognize(blob):
        calls.append(blob)
        return dict(text="New OCR", review=changed == "review")

    async def parse(*a, **kw):
        return NATIVE + "\n\n[Page 2]\nSecond page OCR"

    monkeypatch.setattr(ocr_queue, "recognize", recognize)
    monkeypatch.setattr(ocr_queue, "extract", raster)
    monkeypatch.setattr("library.share_index.body.extract", parse)
    task = s.bodies.ocr
    await task.process(task.next(), RAW, isolated_memory=False)
    assert len(calls) == 1
    select(s, PDF)
    await run(s, Session({PDF: RAW}))
    if changed == "policy":
        monkeypatch.setattr(ocr_queue, "LAYOUT_POLICY", "different")
    if changed == "raster":
        jpeg = "Yg=="
    await task.process(task.next(), RAW, isolated_memory=False)
    assert len(calls) == (1 if changed == "none" else 2)
    assert s.search("New OCR")[0]["excerpt"].endswith("3 页")
    assert task.next() is None
    with s._transaction() as db:
        assert db.execute("SELECT parser FROM body_job WHERE path=?", (PDF,)).fetchone()[0] == (
            OLD if changed == "review" else NEW
        )
        db.execute("DELETE FROM body_job WHERE path=?", (PDF,))
        assert not db.execute("SELECT 1 FROM layout_cache").fetchone()


async def test_pending_candidate_keeps_checkpoint_when_serving_alias_moves(prior, monkeypatch):
    s = finished_pdf(prior)

    async def parse(*a, **kw):
        return NATIVE + "\nMore evidence"

    monkeypatch.setattr("library.share_index.body.extract", parse)
    publish(s, {PDF: (RAW, 1), COPY: (RAW, 1)}, "two")
    await run(s, Session({COPY: RAW}))
    select(s, PDF)
    await run(s, Session({PDF: RAW}))
    publish(s, {PDF: (RAW, 1)}, "three")
    assert not s.bodies.batch()
    task = s.bodies.ocr
    row = task.next()
    assert row["path"] == PDF and row["parser"] == NEW
    assert not s.search("More evidence")
    native = {1: "Native evidence\nMore evidence"}
    row = task.save(row, 1, 3, native, "", {"page": 1}, False)
    row = task.save(row, 2, 3, native, "Second page OCR", {"page": 2, "added": True}, True)
    task.save(row, 3, 3, native, "", {"page": 3}, False)
    assert [r["path"] for r in s.search("More evidence")] == [PDF]


async def test_publication_rollback_when_promotion_interrupted(prior, monkeypatch):
    s = reopen(prior)
    select(s, A)

    async def parse(*a, **kw):
        return "Old title\nExtra field"

    monkeypatch.setattr("library.share_index.body.extract", parse)
    with s._transaction() as db:
        db.execute("""CREATE TRIGGER crash BEFORE UPDATE OF parser ON body_job
            WHEN NEW.parser!=OLD.parser BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        await run(s, Session({A: b"word"}))
    s = reopen(prior)
    assert s.search("Old title") and not s.search("Extra field")
    with s._transaction() as db:
        assert db.execute("SELECT state FROM reader_refresh").fetchone()[0] == "pending"
        db.execute("DROP TRIGGER crash")
    await run(s, Session({A: b"word"}))
    assert s.search("Extra field")
