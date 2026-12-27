"""Only synthetic fragments and local model-response fixtures."""

from dataclasses import replace

import pytest

from library.share_index.knowledge_clues import Fragment
from tools.llm_wiki_pilot import WikiPilot


SOURCE = Fragment(
    "A01",
    "scope",
    "项目甲",
    "通知",
    "v1",
    "p1",
    "第一段。依据 AB-123 办理。废止 CD-456。",
    "synthetic",
    True,
)
RULE = replace(SOURCE, id="B02", title="流程 AB-123", text="本流程适用于柜台。")
OLD = replace(SOURCE, id="C03", title="旧流程", text="文号：CD-456\n原规定。")
ROW = {
    "id": "A01",
    "entries": [
        {"topic": "办理依据", "quote": "依据 AB-123 办理。"},
        {"topic": "办理依据", "quote": "废止 CD-456。"},
    ],
}
PAGE = (SOURCE.scope, SOURCE.subject)


def test_independent_quotes_coverage_and_target_withdrawal():
    pilot = WikiPilot()
    first, rule, old = pilot.refresh(iter([SOURCE, RULE, OLD]), rules="r1")
    pilot.publish(first, ROW)
    page = pilot.render(*PAGE)
    assert "覆盖 1/3" in page and "待编译：B02、C03" in page
    assert page.count("## 办理依据") == 1
    assert page.count("来源 A01") == page.count("修订 v1 · p1") == 2
    assert "依据 AB-123 办理。" in page and "字符 [4, 17)" in page
    assert "废止 CD-456。" in page and "字符 [17, 27)" in page
    assert "引用 AB-123 → 原件 B02" in page and "废止 CD-456 → 原件 C03" in page
    assert pilot.evidence_targets(*PAGE, first.id) == (rule.id,)
    assert pilot.refresh([SOURCE, RULE, OLD], rules="r1") == [rule, old]
    assert pilot.refresh([SOURCE, replace(RULE, allowed=False)], rules="r1") == []
    assert pilot.evidence_targets(*PAGE, first.id) == ()
    assert "B02" not in pilot.render(*PAGE)
    assert "未定位原件" in pilot.render(*PAGE)


def test_bad_second_quote_keeps_whole_ticket_pending_and_retryable():
    pilot = WikiPilot()
    doc = replace(SOURCE, text=SOURCE.text + "重复重复重复。")
    (ticket,) = pilot.refresh([doc], rules="r1")
    for bad in (
        None,
        {},
        {"topic": "", "quote": doc.text},
        {"topic": "新规", "quote": "重复重复"},
        {"topic": "新规", "quote": "改写的引文"},
    ):
        with pytest.raises(ValueError):
            pilot.publish(ticket, {"id": doc.id, "entries": [ROW["entries"][0], bad]})
        assert "办理依据" not in pilot.render(*PAGE)
    for row in (None, {"id": doc.id, "entries": []}, {**ROW, "id": RULE.id}):
        with pytest.raises(ValueError):
            pilot.publish(ticket, row)
    assert pilot.refresh([doc], rules="r1") == [ticket]
    pilot.publish(ticket, ROW)
    with pytest.raises(ValueError, match="Duplicate"):
        pilot.publish(ticket, ROW)


def test_full_reconciliation_fences_late_results_and_failed_inventory():
    pilot = WikiPilot()
    (ticket,) = pilot.refresh([SOURCE], rules="r1")
    pilot.publish(ticket, ROW)
    assert pilot.refresh([replace(SOURCE, origin="other")], rules="r1") == []
    assert "办理依据" not in pilot.render(*PAGE)
    (fresh,) = pilot.refresh([SOURCE], rules="r1")
    assert fresh is not ticket
    for stale in (ticket, replace(fresh)):
        with pytest.raises(ValueError, match="Stale"):
            pilot.publish(stale, ROW)
    pilot.publish(fresh, ROW)
    with pytest.raises(ValueError, match="Duplicate"):
        pilot.refresh([SOURCE, SOURCE], rules="r1")
    assert "A01" not in pilot.render(*PAGE)
    for rules, original, doc in (
        ("r1", "one", SOURCE),
        ("r2", "one", SOURCE),
        ("r2", "two", SOURCE),
        ("r2", "two", replace(SOURCE, revision="v2")),
    ):
        (current,) = pilot.refresh([doc], rules=rules, documents={doc.id: original})
        with pytest.raises(ValueError, match="Stale"):
            pilot.publish(fresh, ROW)
        fresh = current
        pilot.publish(fresh, ROW)


def test_group_only_explicit_fragments_and_disambiguate_originals_in_scope():
    pilot = WikiPilot()
    second = replace(RULE, id="B03", locator="p2")
    other_scope = replace(RULE, id="X01", scope="elsewhere")
    other_subject = replace(RULE, id="X02", subject="项目乙")
    corpus = [SOURCE, RULE, second, other_scope, other_subject]
    original = {RULE.id: "book", second.id: "book"}
    ticket = pilot.refresh(corpus, rules="v", documents=original)[0]
    pilot.publish(ticket, ROW)
    assert pilot.evidence_targets(*PAGE, SOURCE.id) == ("book",)
    assert pilot.evidence_targets(SOURCE.scope, "项目乙", SOURCE.id) == ()
    assert "X01" not in pilot.render(*PAGE) and "X02" not in pilot.render(*PAGE)
    pilot.refresh(corpus, rules="v")
    assert "同号原件有歧义" in pilot.render(*PAGE)
    assert pilot.evidence_targets(*PAGE, SOURCE.id) == ()
    pilot.refresh([SOURCE, second], rules="v", documents={second.id: SOURCE.id})
    assert pilot.evidence_targets(*PAGE, SOURCE.id) == ()
    pilot.refresh([SOURCE, other_scope, other_subject], rules="v")
    assert pilot.evidence_targets(*PAGE, SOURCE.id) == ()


def test_only_first_header_or_title_declares_a_target_and_revocation_blocks_jump():
    pilot = WikiPilot()
    header = replace(RULE, title="流程", text="文号：AB-123\n流程细则。")
    first = pilot.refresh([SOURCE, replace(header, locator="p2")], rules="v")[0]
    pilot.publish(first, ROW)
    assert pilot.evidence_targets(*PAGE, first.id) == ()
    pilot.refresh([SOURCE, header], rules="v")
    assert pilot.evidence_targets(*PAGE, first.id) == (header.id,)
    repeal = replace(SOURCE, id="R01", text="废止 AB-123。")
    pilot.refresh([SOURCE, header, repeal], rules="v")
    assert "存在废止证据" in pilot.render(*PAGE)
    assert pilot.evidence_targets(*PAGE, first.id) == ()


def test_model_topic_and_clipped_condition_cannot_create_a_reference():
    pilot = WikiPilot()
    doc = replace(SOURCE, text="审批前，依据 AB-123 办理。依据 CD-456-123 办理。")
    first = pilot.refresh([doc, RULE, OLD], rules="v")[0]
    pilot.publish(
        first,
        {
            "id": first.id,
            "entries": [
                {"topic": "引用 CD-456", "quote": "依据 AB-123 办理。"},
                {"topic": "审批", "quote": "依据 CD-456"},
            ],
        },
    )
    page = pilot.render(*PAGE)
    assert "待复核 AB-123" in page and "CD-456 →" not in page
    assert "原句：审批前，依据 AB-123 办理。" in page
    assert "原句：依据 CD-456-123 办理。" in page
    assert pilot.evidence_targets(*PAGE, first.id) == ()


def test_clipped_quote_displays_source_sentence_and_exact_excerpt_position():
    pilot = WikiPilot()
    doc = replace(SOURCE, text="前文。不得按 AB-123 办理。其他条款。")
    first = pilot.refresh([doc, RULE], rules="r1")[0]
    pilot.publish(
        first,
        {"id": doc.id, "entries": [{"topic": "办理", "quote": "按 AB-123 办理"}]},
    )
    page = pilot.render(*PAGE)
    assert "原句：不得按 AB-123 办理。" in page
    assert "原句：按 AB-123 办理" not in page
    assert "前文" not in page and "其他条款" not in page
    assert "摘录字符 [5, 16)" in page and "原句字符 [3, 17)" in page
    assert "模型主题仅供导航" in page
    assert pilot.evidence_targets(*PAGE, first.id) == ()


def test_conflicting_title_and_first_page_hold_both_numbers():
    pilot = WikiPilot()
    doc = replace(SOURCE, text="依据 AB-123 及 CD-456 办理。")
    target = replace(RULE, text="文号：CD-456\n正文。")
    ticket = pilot.refresh([doc, target], rules="v")[0]
    pilot.publish(ticket, {"id": doc.id, "entries": [{"topic": "依据", "quote": doc.text}]})
    page = pilot.render(*PAGE)
    assert "原件 B02" in page and "文号冲突" in page
    assert "引用 AB-123 → 目标原件冲突" in page and "引用 CD-456 → 目标原件冲突" in page
    assert pilot.evidence_targets(*PAGE, doc.id) == ()
    pilot.refresh([doc, replace(RULE, text="文号：AB-123\n正文。")], rules="v")
    assert "文号冲突" not in pilot.render(*PAGE)
    assert pilot.evidence_targets(*PAGE, doc.id) == (RULE.id,)


def test_conflicts_across_fragments_block_both_directions_until_reconciled():
    pilot = WikiPilot()
    second = replace(RULE, id="B03", locator="p2")
    documents = {RULE.id: "book", second.id: "book"}
    ticket = pilot.refresh([SOURCE, RULE, second], rules="r", documents=documents)[0]
    pilot.publish(ticket, ROW)
    assert pilot.evidence_targets(*PAGE, SOURCE.id) == ("book",)
    for conflict, reason in (
        (replace(second, revision="v2"), "修订冲突"),
        (replace(second, title="流程 CD-456"), "文号冲突"),
    ):
        pilot.refresh([SOURCE, RULE, conflict], rules="r", documents=documents)
        page = pilot.render(*PAGE)
        assert "原件 book" in page and reason in page and "暂停跳转" in page
        assert pilot.evidence_targets(*PAGE, SOURCE.id) == ()
    note = replace(SOURCE, id="A02", revision="v3", locator="p2", text="备注。")
    pilot.refresh([SOURCE, RULE, note], rules="r", documents={note.id: SOURCE.id})
    assert "来源原件冲突" in pilot.render(*PAGE)
    assert pilot.evidence_targets(*PAGE, SOURCE.id) == ()
    pilot.refresh([SOURCE, RULE, second], rules="r", documents=documents)
    assert "冲突" not in pilot.render(*PAGE)
    assert pilot.evidence_targets(*PAGE, SOURCE.id) == ("book",)


def test_read_order_preserves_an_already_ranked_alternative_to_the_longer_chain():
    pilot = WikiPilot()
    docs = [
        replace(SOURCE, id="a", text="借用按 ZZ-123 办理，归还按 ZZ-124 办理。"),
        replace(SOURCE, id="b", title="分类 ZZ-123", text="审批见 ZZ-125。"),
        replace(SOURCE, id="c", title="返库 ZZ-124", text="交接时点。"),
        replace(SOURCE, id="d", title="审批 ZZ-125", text="审批时限。"),
        replace(SOURCE, id="e", title="备注", text="备注。"),
    ]
    for ticket, fragment in zip(pilot.refresh(docs, rules="1"), docs, strict=True):
        pilot.publish(
            ticket, {"id": ticket.id, "entries": [{"topic": "办理", "quote": fragment.text}]}
        )
    assert pilot.select_originals(*PAGE, ["a", "e", "b", "c"]) == ["a", "b", "d"]
    assert pilot.select_originals(*PAGE, ["a", "e", "c", "b"]) == ["a", "e", "c"]
    assert pilot.select_originals(*PAGE, ["a", "c", "b"]) == ["a", "c", "b"]
    assert pilot.select_originals(*PAGE, ["c", "a", "e", "b"]) == ["c", "a", "e"]
    assert pilot.select_originals(*PAGE, ["b", "e", "a"]) == ["b", "d", "e"]
    assert pilot.select_originals(*PAGE, ["a", "a", "c"]) == ["a", "c"]
    assert pilot.select_originals(*PAGE, []) == []
    with pytest.raises(ValueError, match="scope"):
        pilot.select_originals("other", PAGE[1], ["a"])
    pilot.refresh(docs[:3], rules="1")
    assert pilot.select_originals(*PAGE, ["a", "b", "c"]) == ["a", "b", "c"]
