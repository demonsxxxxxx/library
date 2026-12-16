"""Local inventory checkpoints, metadata deltas and publish query plans."""
from __future__ import annotations

from pathlib import Path

import pytest

from library.source_catalog import manifest
from library.source_catalog.manifest import Inventory, Item, SourceUnavailable


@pytest.fixture
def source(tmp_path):
    base = tmp_path / "source"
    base.mkdir()
    return base, Inventory(base, tmp_path / "state")


def test_checkpoint_interruption_and_delta(source, monkeypatch):
    base, inv = source
    root = base / "A"
    root.mkdir()
    (root / "old").write_bytes(b"one")
    (root / "move").write_bytes(b"two-two")
    (root / "stable").write_bytes(b"stable")
    first = inv.refresh()
    assert first["files"] == first["added"] == 3
    (root / "move").rename(root / "moved")
    (root / "old").write_bytes(b"four")
    (root / "new").write_bytes(b"5")
    assert inv.refresh(batches=1)["state"] == "paused"
    with pytest.raises(SourceUnavailable):
        inv.folders()
    with monkeypatch.context() as patch:
        def denied(*args):
            raise PermissionError("unavailable")
        patch.setattr(manifest, "_listing", denied)
        with pytest.raises(PermissionError):
            inv.refresh(resume=True)
    with inv.connection() as db:
        assert db.execute("SELECT published FROM binding").fetchone()[0] == first["generation"]
        assert dict(db.execute("SELECT path,status FROM changes")) == dict.fromkeys(
            ["A/old", "A/move", "A/stable"], "added")
    reopened = Inventory(base, inv.file.parent)
    delta = reopened.refresh(resume=True)
    assert [delta[k] for k in ("files", "added", "modified", "not_seen", "possible_moves", "unchanged")] == [4, 2, 1, 1, 1, 1]
    assert reopened.refresh()["unchanged"] == 4
    with inv.connection() as db:
        assert db.execute("SELECT count(DISTINCT generation) FROM items").fetchone()[0] == 2
    with pytest.raises(SourceUnavailable):
        reopened.refresh(resume=True)


def test_move_lookup_scales_with_changed_paths_and_rejects_ambiguous_pairs(source):
    _, inv = source
    with inv.connection() as db:
        def stage(paths):
            generation = inv._start(db, False)
            with db:
                db.execute("DELETE FROM queue")
                db.executemany("INSERT INTO items VALUES(?,?,0,?,?)", (
                    (generation, path, size, "10") for path, size in paths
                ))
            return generation

        stable = [(f"stable/{i}.pdf", 5) for i in range(1000)]
        first = stage(stable + [("old", 1), ("ambiguous", 2), ("modified", 3)])
        inv._publish(db, first, None)
        second = stage(stable + [("new", 1), ("copy1", 2), ("copy2", 2), ("modified", 1)])
        statements = []
        db.set_trace_callback(statements.append)
        result = inv._publish(db, second, None)
        db.set_trace_callback(None)
        assert result["possible_moves"] == 1
        assert result["unchanged"] == len(stable)
        assert result["modified"] == 1

        # Scanning both generations here makes SQLite spool every long path to temp storage.
        query, = (sql for sql in statements if "GROUP BY i.size" in sql)
        plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + query)]
        assert any("SEARCH i USING PRIMARY KEY" in step and "path=?" in step for step in plan), plan


def test_unusual_metadata_is_inventory_only(source, monkeypatch):
    base, inv = source
    unusual = Item("name\x7f.docx", False, 11, -11637568811298830500)
    monkeypatch.setattr(manifest, "_listing", lambda *_: [unusual])
    assert inv.refresh()["files"] == 1
    with inv.connection() as db:
        assert db.execute("SELECT modified FROM items").fetchone()[0] == str(unusual.modified)
    with pytest.raises(SourceUnavailable):
        inv.read(unusual, 100)
    with pytest.raises(SourceUnavailable):
        inv.read(Item("../out", False, 1, 1), 10)
    with pytest.raises(ValueError):
        Inventory(base, base / "state")
    other = base.parent / "other"
    other.mkdir()
    with pytest.raises(ValueError):
        Inventory(other, inv.file.parent)
