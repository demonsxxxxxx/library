"""The bounded queue uses real DOCX inputs and an isolated task database."""

from __future__ import annotations

import sys
from io import BytesIO

import pytest
from docx import Document

from library.config import get_settings
from library.db.engine import dispose_engine, get_engine
from library.db.models import Base
from library.source_catalog.__main__ import main
from library.source_catalog.manifest import Inventory
from library.source_catalog.sync import SourceSync
from tools.project_queue_poc import SampleInventory, queue_round, sample


def word(label):
    buffer = BytesIO()
    doc = Document()
    doc.add_paragraph(label)
    doc.save(buffer)
    return buffer.getvalue()


async def test_exact_project_before_result_cap_and_authorization(tmp_path, monkeypatch, capsys):
    root = tmp_path / "source"
    target = "B_%"
    data = word("common label")
    for project, count in [("A", 25), ("B_1", 1), (target, 1), ("B_%2", 1)]:
        folder = root / "projects" / project
        folder.mkdir(parents=True)
        for n in range(count):
            (folder / f"{n}.docx").write_bytes(data)
    home = tmp_path / "private"
    state_dir = home / "source-catalogue"
    sync = SourceSync(Inventory(root, state_dir), "projects")
    sync.refresh(day="01", owner="test")
    while state := await sync.derive_one():
        assert state == "ready"
    first = sync.find("common label")
    assert len(first) == 25 and all(p.startswith("projects/A/") for p in first)
    path = f"projects/{target}/0.docx"
    assert sync.find("common label", project=target) == [path]
    with monkeypatch.context() as cli:
        cli.setenv("LIBRARY_HOME", str(home))
        cli.setenv("SOURCE_SYNC_ENABLED", "true")
        cli.setenv("SOURCE_SYNC_ROOT", str(root))
        cli.setenv("SOURCE_SYNC_SCOPE", "projects")
        cli.setattr(
            sys,
            "argv",
            [
                "source_catalog",
                "--source",
                str(root),
                "--state",
                str(state_dir),
                "find",
                "--project",
                target,
                "common label",
            ],
        )
        get_settings.cache_clear()
        try:
            assert main() == 0
            assert capsys.readouterr().out.strip() == str(root / path)
        finally:
            get_settings.cache_clear()
    assert sync.find("common label", project="B") == []
    for invalid in ("", ".", "..", "A/../B", "A/B", "A\\B"):
        with pytest.raises(ValueError):
            sync.find("common label", project=invalid)
    seen = []

    def deny(item, limit):
        seen.append(item.path)
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(sync.inv, "read", deny)
        assert not sync.find("common label", project=target)
    assert seen == [path]
    (root / path).write_bytes(word("changed label"))
    assert not sync.find("common label", project=target)
    assert sync.find("common label", project="B_1") == ["projects/B_1/0.docx"]


async def test_queue_reuses_renamed_bytes_and_retires_removed_or_replaced_paths(
    tmp_path, monkeypatch
):
    root = tmp_path / "share"
    current = root / "A" / "Delivery"
    current.mkdir(parents=True)
    other = root / "B" / "Data"
    other.mkdir(parents=True)
    data = word("shared title")
    (current / "old.docx").write_bytes(data)
    (other / "shared.docx").write_bytes(data)
    (current / "replace.docx").write_bytes(word("former value"))
    (current / "remove.docx").write_bytes(word("removed title"))
    (other / "outside.docx").write_bytes(word("never read"))
    # Pin the allowed names for both rounds, including the two future additions.
    chosen = {
        f"A/Delivery/{n}.docx": "ordinary" for n in ("old", "new", "replace", "remove", "add")
    }
    chosen["B/Data/shared.docx"] = "ordinary"
    catalogue = Inventory(root, tmp_path / "catalogue")
    catalogue.refresh()
    sync = SourceSync(SampleInventory(catalogue, root, tmp_path / "sample", chosen), "selected")
    for name, value in dict(
        LIBRARY_HOME=str(tmp_path / "app"),
        DB_BACKEND="sqlite",
        SOURCE_SYNC_ENABLED="true",
        SOURCE_SYNC_ROOT=str(root),
        SOURCE_SYNC_SCOPE="selected",
        WORKER_SCHEDULER_ENABLED="false",
        LLM_DEFAULT_API_KEY="",
    ).items():
        monkeypatch.setenv(name, value)
    await dispose_engine()
    get_settings.cache_clear()
    try:
        async with get_engine().begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        first = await queue_round(sync, chosen, [("A/Delivery/old.docx", "B/Data/shared.docx")])
        assert first["calls"]["read"] == 4 and first["calls"]["parsed"] == 3
        assert first["results"]["pairs"] == {"identical": 1, "both_ready": 1}
        assert not sync.find("never read")
        assert sync.find("shared title", project="A") == ["selected/A/Delivery/old.docx"]
        (current / "old.docx").rename(current / "new.docx")
        (current / "replace.docx").write_bytes(word("replacement value") + b" " * 64)
        (current / "remove.docx").unlink()
        (current / "add.docx").write_bytes(word("added title"))
        assert not sync.find("shared title", project="A")
        catalogue.refresh()
        second = await queue_round(sync, chosen, [("A/Delivery/new.docx", "B/Data/shared.docx")])
        assert second["calls"]["parsed"] == 2
        assert second["status"]["delta"] == {"added": 2, "not_seen": 2, "modified": 1}
        assert second["results"]["pairs"] == {"identical": 1, "both_ready": 1}
        assert sync.find("shared title", project="A") == ["selected/A/Delivery/new.docx"]
        assert sync.find("shared title", project="B") == ["selected/B/Data/shared.docx"]
        assert not sync.find("former value") and not sync.find("removed title")
        assert sync.find("replacement value") == ["selected/A/Delivery/replace.docx"]
        assert sync.find("added title") == ["selected/A/Delivery/add.docx"]
    finally:
        await dispose_engine()
        get_settings.cache_clear()


def test_sample_only_in_named_branches_and_excludes_history(tmp_path):
    root = tmp_path / "share"
    focus = "A/Delivery/Draft"
    for folder in (focus, "A/Delivery/历史", "B/Data", "C/Management", "C/Other/Data"):
        path = root / folder
        path.mkdir(parents=True)
        (path / "form.docx").write_bytes(b"metadata only")
    inv = Inventory(root, tmp_path / "catalogue")
    inv.refresh()
    _, counts, selected, _ = sample(inv, ["Delivery", "Data"], focus)
    assert counts["registered"] == 5 and counts["in_branches"] == 3 and counts["held"] == 1
    assert selected == {focus + "/form.docx": "focus", "B/Data/form.docx": "added"}
