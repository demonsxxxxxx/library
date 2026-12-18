"""Local files only: generation publication, source rechecks and scope collisions."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from docx import Document

from library.source_catalog import manifest
from library.source_catalog.forms import SourceSession
from library.source_catalog.manifest import Inventory, Item, SourceUnavailable

PROJECT = "进行中/EX123B（中国BLA）"
DRAFT = PROJECT + "/内部撰写版本"
QUESTION = "我要写 EX123B 中国 BLA，生产情况信息表应该用哪版？"
FOLLOW = "这次写生产表，在哪一格查是哪家单位负责生产？"


@pytest.fixture
def source(tmp_path):
    base = tmp_path / "source"
    base.mkdir()
    return base, Inventory(base, tmp_path / "state")


def _add(base: Path, version="V3", path=DRAFT, *, date="20260403", code="EX123B", heading=None):
    folder = base / path
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f"{code}药品生产情况信息表-{version}-{date}.docx"
    doc = Document()
    doc.add_heading(heading or "药品生产情况信息表")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "生产单位"
    table.cell(0, 1).text = "fixture-private-value"
    table.cell(1, 0).text = "生产地址"
    doc.save(file)
    return file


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


def test_live_draft_and_natural_followup_only_read_winners(source, monkeypatch):
    base, inv = source
    _add(base, "V1", date="20260201")
    for branch in ("模板", "备份", "客户反馈", "00-CDE递交版", "客户交付", "交付版本"):
        _add(base, "V9", DRAFT + "/" + branch)
    _add(base, "V9", PROJECT + "/用途未知")
    _add(base, "V9", DRAFT + "/美国BLA")
    _add(base, "V8", DRAFT, code="EX123")
    _add(base, "V9", DRAFT.replace("BLA", "IND"))
    _add(base, "V9", DRAFT.replace("EX123B", "EX123E"))
    inv.refresh()
    winner = _add(base, path=DRAFT + "/V3")
    opened = []
    read = inv.read

    def spy(item, limit):
        opened.append(item.path)
        return read(item, limit)

    monkeypatch.setattr(inv, "read", spy)
    session = SourceSession(inv)
    answer = session.ask(QUESTION)
    assert answer.originals == (winner.relative_to(base).as_posix(),)
    assert "V3" in answer.message and "2026-04-03" in answer.message
    versions = "".join(answer.register)
    assert "内部稿 V1" in versions and "内部稿 V3" in versions and "V9" not in versions
    assert "无法确认" in session.ask("那已经递交的是哪版？").message
    position = session.ask(FOLLOW)
    assert "第1行第1列" in position.message and "生产地址" in position.message
    assert "private-value" not in position.message
    assert opened == list(answer.originals) * 2
    assert not SourceSession(inv).ask(FOLLOW).originals
    _add(base, "V4", date="20260404")
    assert "重新选版" in session.ask(FOLLOW).message
    assert "V4" in session.ask(QUESTION).message


@pytest.mark.parametrize("problem", ["broken", "duplicate", "wrong_title", "missing", "date", "folder", "title_version"])
def test_unverified_or_missing_draft_never_promotes_older_file(source, problem):
    base, inv = source
    _add(base, "V1", date="20260201")
    headings = {"wrong_title": "其他资料", "title_version": "药品生产情况信息表（V1）"}
    winner = _add(base, heading=headings.get(problem))
    inv.refresh()
    if problem == "broken":
        winner.write_bytes(b"not a document")
    if problem == "duplicate":
        _add(base, path=DRAFT + "/copy")
    if problem == "missing":
        winner.unlink()
    if problem == "date":
        _add(base, "V4", date="20260301")
    if problem == "folder":
        _add(base, "V4", path=DRAFT + "/V5")
    answer = SourceSession(inv).ask(QUESTION)
    assert not answer.originals and "V1" not in answer.message


def test_cross_phase_natural_question_cannot_choose_highest_version(source):
    base, inv = source
    _add(base, 'V9', path=DRAFT + '/01-第一阶段')
    _add(base, 'V1', path=DRAFT + '/02-第二阶段')
    inv.refresh()
    answer = SourceSession(inv).ask(QUESTION)
    assert not answer.originals and '交付阶段' in answer.message


def test_same_name_size_time_replacement_and_access_loss(source, monkeypatch):
    base, inv = source
    winner = _add(base)
    inv.refresh()
    session = SourceSession(inv)
    assert session.ask(QUESTION).originals
    info = winner.stat()
    winner.write_bytes(b"X" * info.st_size)
    os.utime(winner, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert "重新选版" in session.ask(FOLLOW).message
    _add(base)
    assert session.ask(QUESTION).originals

    def denied(*args):
        raise PermissionError("fixture-secret")

    monkeypatch.setattr(inv, "read", denied)
    answer = session.ask(FOLLOW)
    assert "权限" in answer.message and "fixture" not in answer.message
    assert not answer.originals and "V3" not in answer.message


def test_ambiguous_scope_appears_after_scan(source):
    base, inv = source
    _add(base)
    inv.refresh()
    session = SourceSession(inv)
    assert session.ask(QUESTION).originals
    _add(base, path=DRAFT.replace("进行中", "已完成"))
    assert not session.ask(FOLLOW).originals
    assert not session.ask(QUESTION).originals
    inv.refresh()
    assert "唯一" in session.ask(QUESTION).message


@pytest.mark.parametrize("target", ["EX123 中国 BLA", "EX123B 中国 IND", "EX123B 中美 BLA",
                                    "EX123B 中国 BLA 和美国 BLA", "EX123B 中国 BLA 和 EX123E 中国 BLA"])
def test_no_alias_or_mixed_scope_inference(source, target):
    base, inv = source
    _add(base)
    inv.refresh()
    assert not SourceSession(inv).ask(QUESTION.replace("EX123B 中国 BLA", target)).originals
