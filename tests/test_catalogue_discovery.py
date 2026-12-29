"""Discovery tests use invented collections. No live share or LLM is required."""

from __future__ import annotations

import json
from io import BytesIO

import pytest
from docx import Document
from pypdf import PdfWriter

from library.source_catalog.manifest import Inventory, Item, SourceUnavailable
from tools import catalogue_discovery as d


def _entry(name, size=42):
    return Item(name, False, size, 1)


def test_discover_unseen_vocabulary_and_hold_out_whole_branches():
    # The corpus contains no project numbers or predefined document classes.
    files = [_entry(f"Office/room-{b}/local/{i}交接清册.pdf") for b in range(12) for i in range(20)]
    depth, _, held = d.partition(files)
    assert depth == 2
    for group in held:
        files += [_entry(f"{group}/reserve/{i}归还凭据.docx") for i in range(3)]
    summary, test, known, *_ = d.discover(files)
    assert {d.branch(item, depth) for item in test} == held
    assert summary["branch_token_in_title"] == 0
    assert "交接清册" in summary["training_terms"] and "归还凭据" not in summary["training_terms"]
    measured = d.heldout(test, known, {"交接清册"})
    assert measured["unseen"] == len(held) * 3 and measured["unseen_with_hint"] == 0
    assert measured["with_hint"] == len(held) * 20
    chosen = list(d.samples(test, known, {"交接清册"}, depth))
    assert len(chosen) == 3 and all("归还凭据" in f.path for f, _ in chosen)


def test_leaf_terms_count_branches_and_reserve_held_titles():
    files = [_entry(f"部门{i}/02-交接清册/{n}.jpg") for i in range(5) for n in range(3)]
    files += [_entry(f"部门1/领取凭据/{n}.pdf") for n in range(50)]
    files += [_entry("留出/交接清册/交接清册.pdf"), _entry("留出/归还凭据/1.pdf")]
    assert d.directory_terms(files, 1, {"留出"}) == {
        "交接清册": dict(branches=5, directories=5, held_titles=1)
    }


def test_scope_is_not_forced_for_flat_folders():
    with pytest.raises(SourceUnavailable):
        d.partition([_entry(f"{n}.pdf") for n in range(200)])


def test_ties_and_versions_remain_candidates():
    files = [_entry(f"{b}/memo-{i}.txt") for b in range(10) for i in range(10)]
    files += [
        _entry("X/contract-v1-20250102.pdf"),
        _entry("X/contract-V2.pdf"),
        _entry("X/contract-rev2.pdf"),
        _entry("Y/contract-V3.pdf"),
        _entry("X/contract-V3.docx"),
    ]
    summary, _, _, _, groups, _ = d.discover(files)
    assert d.untied(groups) == []
    assert summary["tied_families"] == 1 and len(groups) == 1 and len(groups[0]) == 3
    assert d.version_key("X/account2025.pdf") is None
    assert d.version_key("X/V2 to V3.pdf") is None
    assert d.version_key("X/statement 第２版.pdf")[1] == (2,)
    assert d.version_key("X/Delivery-V2.10.pdf")[1] > d.version_key("X/Delivery-V2.9.pdf")[1]
    assert d.version_key("X/carV2.pdf") is None


def test_sibling_versions_require_number_agreement_and_scope():
    files = [_entry(f"{b}/memo-{i}.txt") for b in range(10) for i in range(10)]
    files += [
        _entry(f"{b}/v{folder}/Notes-V{number}.pdf")
        for b, folder, number in [("X", 1, 1), ("X", 2, 2), ("X", 3, 4), ("Y", 5, 5)]
    ]
    summary, _, _, _, _, groups = d.discover(files)
    assert summary["folder_and_name_marked"] == 4 and summary["folder_name_disagreement"] == 1
    assert summary["sibling_families"] == 1 and summary["candidate_families"] == 0
    assert [[n for n, _ in group] for group in groups] == [[(1,), (2,)]]


def test_reject_unknown_terms_and_cross_source_claims():
    summary = {"training_terms": {"minutes": 67, "edited": 51}}
    review = {"words": ["minutes", "edited"], "types": ["minutes"], "states": ["edited"]}
    assert d.reviewed_types(summary, review) == {"minutes"}
    for invalid in [
        {"types": ["unseen"]},
        {"words": ["edited", "minutes"]},
        {"states": ["minutes"]},
    ]:
        with pytest.raises(ValueError):
            d.reviewed_types(summary, {**review, **invalid})
    assert d.anywhere(_entry("Notes/Minutes-update.pdf"), {"minutes"}) == "minutes"
    assert d.proposed(_entry("Notes/Minutes-update.pdf"), {"minutes"}) is None


def test_occurrence_and_controls_are_not_verdicts():
    found = d.front_words(
        "[Page 1]\n账 单\n[Page 3]\n退费单\n[Table 12]\nA12B approval",
        {"账单", "退费单", "a12", "a12b"},
    )
    assert found == {"账单": ("Page", 1), "a12b": ("Table", 12)}
    out = d.compare(
        [
            (".pdf", "账单", found),
            (".pdf", "凭据", {}),
            (".docx", "凭据", found),
            (".pdf", None, found),
        ]
    )
    assert out["matched"] == 1 and out["control_matches"] == 0 and out["control_pairs"] == 2
    assert out["body_only"] == 1


def test_changed_source_and_pairs(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    inv = Inventory(root, tmp_path / "private")
    for name, content in [("A", b"first"), ("B", b"other")]:
        (root / name).mkdir()
        (root / name / "note.pdf").write_bytes(content)
    inv.refresh()
    _, _, _, items = d.load_inventory(inv)
    assert d.check_pairs(inv, [items])["different"] == 1
    (root / "B" / "note.pdf").write_bytes(b"replaced")
    assert d.check_pairs(inv, [items])["unavailable"] == 1
    inv.refresh(batches=1)
    with pytest.raises(SourceUnavailable):
        d.load_inventory(inv)


async def test_bounded_originals_return_only_positions(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    inv = Inventory(root, tmp_path / "private")
    word = Document()
    word.add_paragraph("Fixture private title")
    word.add_paragraph("Expense ledger")
    word.save(root / "sample.docx")
    for name, n in [("encrypted", 1), ("empty", 1), ("long", 201)]:
        pdf = PdfWriter()
        stream = BytesIO()
        for _ in range(n):
            pdf.add_blank_page(100, 100)
        if name == "encrypted":
            pdf.encrypt("fixture-password")
        pdf.write(stream)
        (root / f"{name}.pdf").write_bytes(stream.getvalue())
    inv.refresh()
    _, _, _, items = d.load_inventory(inv)
    result = [await d.inspect_sample(inv, i, {"ledger"}) for i in items]
    assert result == [
        ("no_text", {}),
        ("encrypted", {}),
        ("long", {}),
        ("readable", {"ledger": ("Paragraph", 2)}),
    ]
    assert "private" not in json.dumps(result)
