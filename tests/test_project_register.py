"""Real local source reads, conflict handling, targeted PDF routing and stage isolation."""

from __future__ import annotations

import json
import sys
from io import BytesIO

import pytest
from docx import Document
from PIL import Image
from pypdf import PdfWriter

from library.source_catalog.__main__ import main
from library.source_catalog.manifest import Inventory, Item, SourceUnavailable
from library.source_catalog.register import inspect_pdf, register, search_current

PROJECT = "EX123B（中美IND）"
BRANCH = "Delivery"
DRAFT = "内部撰写版本"


def row(name):
    return Item(f"{PROJECT}/{BRANCH}/{DRAFT}/{name}", False, 123, 456)


def test_parallel_delivery_phases_cannot_each_supply_a_current_copy():
    entries = [row("01-第一阶段/V3/清单-V3.docx"), row("02-第二阶段/V1/清单-V1.docx")]
    rows = register(entries)
    assert all(r.decision == "review" and "交付阶段" in r.reason for r in rows.values())
    (scoped,) = register(entries, phase="02-第二阶段").values()
    assert (scoped.phase, scoped.version, scoped.decision) == ("02-第二阶段", "V1", "current")
    with pytest.raises(ValueError):
        register(entries, phase="../V3")


def test_final_marker_does_not_promote_an_older_draft():
    entries = [row("清单-V1.docx"), row("清单-final-20260102.docx")]
    assert [r.decision for r in register(entries).values()] == ["review", "review"]


def test_register_version_precedence_before_format_filters():
    entries = [
        row(s)
        for s in (
            "中国IND/V1/清单-V1-20260201.docx",
            "中国IND/V3/清单-V3-20260202.pdf",
            "美国IND/清单-V2-20260131.docx",
            "反馈/清单-V9.docx",
            "final/清单-V8.docx",
            "模板/清单-V10.docx",
            "备份/清单-V12.docx",
            "美国IND/EX123清单-V6.docx",
            "中国IND/美国IND/清单-V7.docx",
            "欧洲IND/清单-V7.docx",
        )
    ]
    values = list(register(entries).values())
    assert [r.decision for r in values] == [
        "superseded",
        "current",
        "current",
        "metadata",
        "metadata",
        "metadata",
        "metadata",
        "review",
        "review",
        "review",
    ]
    assert values[1].date == "2026-02-02" and values[1].project == "EX123B"
    assert [r.stage for r in values[:3]] == ["中国IND", "中国IND", "美国IND"]


@pytest.mark.parametrize(
    "other",
    [
        "V3/清单-V2-20260202.docx",
        "清单-V1-20260201.pdf",
        "清单-V10-20250101.docx",
        "清单-V10-20261301.docx",
        "清单.docx",
    ],
)
def test_conflicting_batch_keeps_both_unresolved(other):
    assert {r.decision for r in register([row("清单-V1-20260201.docx"), row(other)]).values()} == {
        "review"
    }


def add(root, name, text):
    target = root / row(name).path
    target.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    doc.add_paragraph(text)
    doc.save(target)
    return target


async def test_mixed_markets_and_missing_latest_do_not_open_old_documents(tmp_path, monkeypatch):
    root = tmp_path / "source"
    add(root, "01-中国IND/V1/清单-V1.docx", "historical")
    current = add(root, "01-中国IND/V10/清单-V10.docx", "common label")
    add(root, "02美国IND/清单-V11.docx", "common label")
    inv = Inventory(root, tmp_path / "state")
    inv.refresh()
    opened = []
    read = inv.read

    def spy(item, limit):
        opened.append(item.path)
        return read(item, limit)

    monkeypatch.setattr(inv, "read", spy)
    query = (inv, PROJECT, [BRANCH], "清单", "common label")
    assert (await search_current(*query))[0]["state"] == "review"
    assert not opened
    (hit,) = await search_current(*query, stage="中国IND")
    assert hit["version"] == "V10" and hit["stage"] == "中国IND" and hit["state"] == "match"
    assert opened == [current.relative_to(root).as_posix()]
    assert not await search_current(*query, stage="中国BLA")
    current.write_bytes(b"broken")
    assert await search_current(*query, stage="中国IND") == [{"state": "parse"}]
    current.unlink()
    with pytest.raises(SourceUnavailable):
        await search_current(*query, stage="中国IND")
    assert opened == [hit["path"]] * 2


def test_cli_current_keeps_version_and_source(tmp_path, monkeypatch, capsys):
    root = tmp_path / "source"
    state = tmp_path / "state"
    add(root, "中国IND/清单-V1.docx", "old label")
    add(root, "中国IND/清单-V2.docx", "current label")
    Inventory(root, state).refresh()
    args = ["owner", "--source", str(root), "--state", str(state)]
    scope = ["--project", PROJECT, "--branch", BRANCH]
    monkeypatch.setattr(sys, "argv", args + ["register"] + scope)
    assert main() == 0
    docs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert sorted(r["decision"] for r in docs) == ["current", "superseded"]
    monkeypatch.setattr(
        sys, "argv", args + ["current"] + scope + ["--title", "清单", "current label"]
    )
    assert main() == 0
    (hit,) = json.loads(capsys.readouterr().out)
    assert hit["version"] == "V2" and hit["path"].endswith("清单-V2.docx")


async def test_pdf_kinds_do_not_depend_on_filename_or_ocr(tmp_path):
    root = tmp_path / "pdf"
    root.mkdir()
    for name, pages in [("blank", 1), ("encrypted", 1), ("long", 201)]:
        pdf = PdfWriter()
        for _ in range(pages):
            pdf.add_blank_page(100, 100)
        if name == "encrypted":
            pdf.encrypt("test")
        pdf.write(root / (name + ".pdf"))
    image = BytesIO()
    Image.new("RGB", (8, 8), "red").save(image, format="PDF")
    for name in ("包装", "scan"):
        (root / (name + ".pdf")).write_bytes(image.getvalue())
    inv = Inventory(root, tmp_path / "state")
    inv.refresh()
    for name, route in [
        ("blank", "skip_blank"),
        ("long", "long"),
        ("encrypted", "encrypted"),
        ("包装", "visual_candidate"),
        ("scan", "review_for_ocr"),
    ]:
        result = await inspect_pdf(inv, name + ".pdf")
        assert result["state"] == route
        if name in ("包装", "scan"):
            assert result["pages"] == ["image"]
    with pytest.raises(ValueError):
        await inspect_pdf(inv, "../other.pdf")
