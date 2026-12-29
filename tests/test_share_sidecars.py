from __future__ import annotations

from library.share_index.body import BodyQueue, Plan
from library.share_index.catalogue import CatalogueStore
from library.share_index.connector import BodyScope
from library.share_index.extract import DOCREADER_REVISION
from library.source_catalog.manifest import Inventory, Item
from library.source_catalog.sync import SourceSync, _eligible


def test_only_the_reserved_basename_is_skipped():
    scope = BodyScope("root", ("work",))
    for name, eligible in [
        ("._file.pdf", False),
        ("._other.DOCX", False),
        ("~$draft.docx", False),
        ("._folder/normal.pdf", True),
        ("note._final.pdf", True),
        (".hidden.docx", True),
        ("报告.pdf", True),
    ]:
        path = "root/P/work/" + name
        assert scope.accepts(path, 212) is eligible
        assert _eligible(Item(path, False, 212, 1)) == ("pending" if eligible else "metadata")


def test_existing_sidecar_is_retired_without_replanning_or_deleting_listing(tmp_path):
    plan = Plan(BodyScope("root", ("work",)), incremental=True)
    store = CatalogueStore(tmp_path, "fixture")
    queue = BodyQueue(store, plan)
    apple = "root/P/work/._name.pdf"
    real = "root/P/work/name.pdf"
    with store._transaction() as db:
        db.executemany("INSERT INTO items VALUES('gen',?,0,212,'1')", [(apple,), (real,)])
        db.execute("UPDATE binding SET published='gen'")
        db.execute("UPDATE state SET phase='succeeded'")
    gen, work = queue.batch()
    assert [r[0] for r in work] == [real]
    with store._transaction() as db:
        db.execute("UPDATE body_job SET status='ready', digest='real'")
        db.execute(
            "INSERT INTO body_content(digest,parser,suffix,text) VALUES('real',?,'.pdf','source text')",
            (DOCREADER_REVISION,),
        )
        db.execute(
            "INSERT INTO body_job(path,size,modified,parser,status,attempts) VALUES(?,212,'1',?,'parse',2)",
            (apple, DOCREADER_REVISION),
        )
        db.execute("INSERT INTO body_edits VALUES(?)", (apple,))
    reopened = BodyQueue(store, plan)
    assert reopened.batch() is None
    with store._transaction() as db:
        assert (
            db.execute("SELECT count(*) FROM items WHERE generation=?", (gen,)).fetchone()[0] == 2
        )
        assert db.execute("SELECT count(*) FROM body_edits").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM body_job").fetchone()[0] == 1
        assert (
            db.execute(
                "SELECT count(*) FROM content_fts WHERE content_fts MATCH 'source'"
            ).fetchone()[0]
            == 1
        )
        assert db.execute("SELECT policy FROM body_plan").fetchone()[0] == plan.key


def test_local_unchanged_sidecar_loses_old_work_on_next_sync(tmp_path):
    folder = tmp_path / "source" / "work"
    folder.mkdir(parents=True)
    path = folder / "._note.docx"
    path.write_bytes(b"sidecar")
    inv = Inventory(folder.parent, tmp_path / "state")
    sync = SourceSync(inv, "work")
    sync.refresh(day="2026-01-01", owner="first")
    with inv.connection() as db:
        db.execute("UPDATE current_source SET status='pending'")
    sync.refresh(day="2026-01-01", owner="second")
    assert sync.status()["counts"] == {"metadata": 1}
    assert sync._next() is None
    assert path.read_bytes() == b"sidecar"
