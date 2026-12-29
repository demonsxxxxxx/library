"""P17. One frozen synthetic replay and scoped, incremental lifecycle regressions."""

from collections import Counter, defaultdict
from dataclasses import replace
from itertools import combinations
import json
from pathlib import Path

import pytest

from library.share_index.knowledge_clues import Fragment
from tools.llm_wiki_pilot import WikiPilot


BASE = Fragment(
    "one", "owner", "甲", "执行通知", "v1", "p1", "设备归还申请按期办理。", "synthetic", True
)
PAGE = BASE.scope, BASE.subject
TITLE = "设备归还申请依据"


def publish(pilot, ticket, doc, topic=TITLE):
    entry = {"topic": topic, "quote": doc.text}
    pilot.publish(ticket, {"id": doc.id, "entries": [entry, entry]})


def test_read_before_merge_retraction_revision_and_late_result():
    pilot = WikiPilot()
    other = replace(BASE, id="two", locator="p2", text="设备归还申请三天内办结。")
    (one,) = pilot.refresh([BASE], rules="1")
    publish(pilot, one, BASE)
    (old,) = pilot.topics(*PAGE)
    assert len(old.evidence) == 1
    (two,) = pilot.refresh([BASE, other], rules="1")
    assert pilot.read_topic(*PAGE, old.key) == old
    publish(pilot, two, other, "设备归还申请时限")
    merged = pilot.read_topic(*PAGE, old.key)
    assert [e.document for e in merged.evidence] == ["one", "two"]
    assert len(old.evidence) == 1
    assert pilot.refresh([other, BASE], rules="1") == []
    assert pilot.topics(*PAGE) == (merged,)
    with pytest.raises(ValueError, match="Duplicate"):
        publish(pilot, two, other)
    assert pilot.topics(*PAGE) == (merged,)
    changed = replace(other, revision="v2", text="设备归还申请当天办结。")
    (fresh,) = pilot.refresh([BASE, changed], rules="1")
    assert pilot.read_topic(*PAGE, old.key) == old
    with pytest.raises(ValueError, match="Stale"):
        publish(pilot, two, other)
    publish(pilot, fresh, changed)
    assert "三天" not in pilot.render(*PAGE)
    assert "修订 v2 · p2" in pilot.render(*PAGE)
    assert pilot.refresh([BASE, replace(changed, allowed=False)], rules="1") == []
    assert pilot.topics(*PAGE) == (old,)
    pilot.refresh([], rules="1")
    assert pilot.read_topic(*PAGE, old.key) is None
    assert pilot.topics(*PAGE) == ()


def test_project_and_scope_isolation_and_no_transitive_prefix_merge():
    pilot = WikiPilot()
    docs = [
        BASE,
        replace(BASE, id="s", scope="elsewhere"),
        replace(BASE, id="p", subject="乙"),
        replace(BASE, id="a"),
        replace(BASE, id="b"),
    ]
    titles = [TITLE, TITLE, TITLE, "设备归还申请境内时限", "设备归还申请境外时限"]
    for ticket, doc, title in zip(pilot.refresh(docs, rules="1"), docs, titles, strict=True):
        publish(pilot, ticket, doc, title)
    assert len(pilot.topics(*PAGE)) == 3
    for doc in docs:
        topic = pilot.read_topic(doc.scope, doc.subject, "设备归还申请")
        assert topic.evidence[0].source == (doc.id if doc in docs[:3] else BASE.id)
        assert len(topic.evidence) == 1
    assert pilot.topics("different", BASE.subject) == ()


def test_effectivity_disagreement_keeps_all_sources_with_limited_references():
    pilot = WikiPilot()
    source = replace(BASE, id="ref", text="按 AB-222 执行。依据 AB-333 处理。")
    old = replace(BASE, title="旧规定 AB-222", text="借用期为五天。")
    new = replace(BASE, id="new", title="规定 AB-333", text="即日起施行。借用期为七天。")
    draft = replace(BASE, id="proposal", title="征求意见稿", text="废止 AB-333。借用期为一天。")
    repeal = replace(BASE, id="change", text="废止 AB-222。存量订单仍按原规定执行。")
    docs = [source, old, new, draft, repeal]
    for ticket, doc in zip(pilot.refresh(docs, rules="r"), docs, strict=True):
        publish(pilot, ticket, doc, "执行依据" if doc is source else "借用期限")
    assert pilot.evidence_targets(*PAGE, source.id) == (new.id,)
    topic = pilot.read_topic(*PAGE, "借用期限")
    assert topic.review
    assert {e.quote for e in topic.evidence} == {d.text for d in docs[1:]}
    flags = {e.document: e.flags for e in topic.evidence}
    assert "草案或待批" in flags[draft.id]
    assert "存在废止证据" in flags[old.id]
    assert "过渡或例外" in flags[repeal.id]
    assert "生效表述" in flags[new.id]
    result = pilot.render(*PAGE)
    assert "效力待核" in result and "草案或待批" in result
    assert all(d.text in result for d in docs)
    assert pilot.refresh(docs[:3], rules="r") == []
    assert pilot.evidence_targets(*PAGE, source.id) == (old.id, new.id)
    assert "存在废止证据" not in pilot.render(*PAGE)
    assert "草案或待批" not in pilot.render(*PAGE)


def test_same_statement_in_two_originals_and_independent_support_for_title():
    pilot = WikiPilot()
    docs = [BASE, replace(BASE, id="two", locator="p2"), replace(BASE, id="three")]
    titles = [TITLE, TITLE, "设备归还申请时限"]
    original = {"one": "A", "two": "A", "three": "B"}
    tickets = pilot.refresh(docs, rules="r", documents=original)
    for ticket, doc, title in zip(tickets, docs, titles, strict=True):
        publish(pilot, ticket, doc, title)
    (topic,) = pilot.topics(*PAGE)
    assert len(topic.evidence) == 3 and not topic.review
    assert topic.title == TITLE
    fourth = replace(BASE, id="four")
    (new,) = pilot.refresh([*docs, fourth], rules="r", documents=original)
    publish(pilot, new, fourth, titles[-1])
    assert pilot.read_topic(*PAGE, topic.key).title == titles[-1]
    pilot.refresh(docs, rules="r", documents=original)
    assert pilot.read_topic(*PAGE, topic.key) == topic


@pytest.mark.parametrize("reverse", [False, True])
def test_old_topic_needs_current_original_registration(reverse):
    pilot = WikiPilot()
    term = "连续未完成验收"
    definition = replace(BASE, text=f"系统统一登记为“{term}”。")
    duty = replace(BASE, id="ops", text=f"{term}的订单转专员。")
    lookalike = replace(BASE, id="other", text="不合格的订单转仓库。")
    alias = term + "工单分派"
    docs = [definition, duty, lookalike]
    titles = [term + "登记口径", alias, term + "库存登记"]
    if reverse:
        docs.reverse()
        titles.reverse()
    for ticket, doc, title in zip(pilot.refresh(docs, rules="1"), docs, titles, strict=True):
        publish(pilot, ticket, doc, title)
    current = pilot.read_topic(*PAGE, term)
    assert {e.document for e in current.evidence} == {definition.id, duty.id}
    assert len(pilot.topics(*PAGE)) == 2
    assert pilot.refresh([lookalike, duty], rules="1") == []
    assert pilot.read_topic(*PAGE, term) is None
    assert pilot.read_topic(*PAGE, alias).evidence[0].document == duty.id
    for text in (
        f"不得登记为“{term}”。",
        f"拟将其登记为“{term}”。",
        f"是否登记为“{term}”？",
        f"未登记为“{term}”。",
    ):
        changed = replace(definition, text=text)
        (ticket,) = pilot.refresh([changed, duty, lookalike], rules="1")
        publish(pilot, ticket, changed, titles[docs.index(definition)])
        assert pilot.read_topic(*PAGE, term) is None


def test_registration_ending_in_generic_facet_rekeys_earlier_title():
    pilot = WikiPilot()
    term = "设备归还申请办法"
    other = replace(BASE, text=f"{term}的补录由值班员负责。")
    definition = replace(BASE, id="def", text=f"平台登记为“{term}”。")
    first, second = pilot.refresh([other, definition], rules="1")
    publish(pilot, first, other, term)
    publish(pilot, second, definition, term + "依据")
    (combined,) = pilot.topics(*PAGE)
    assert combined.key == term and len(combined.evidence) == 2
    assert pilot.refresh([definition, other], rules="1") == []
    assert pilot.topics(*PAGE) == (combined,)


def test_pending_draft_page_cannot_repeal_or_be_followed_as_current():
    pilot = WikiPilot()
    source = replace(BASE, text="依据 AB-123 办理。依据 AB-124 办理。")
    valid = replace(BASE, id="valid", title="规则 AB-123")
    proposal = replace(BASE, id="p1", title="修订 AB-124", text="废止 AB-123。")
    note = replace(BASE, id="p2", locator="p2", text="草案尚待批准。")
    mapping = {"p1": "draft", "p2": "draft"}
    docs = [source, proposal, valid, note]
    ticket = pilot.refresh(docs, rules="r", documents=mapping)[0]
    publish(pilot, ticket, source)
    assert pilot.evidence_targets(*PAGE, source.id) == (valid.id,)
    pilot.refresh(docs[:-1], rules="r", documents=mapping)
    assert pilot.evidence_targets(*PAGE, source.id) == ("draft",)


def test_wiki_quote_does_not_replace_a_source_read():
    from library.agent.citation_manifest import prepare_finish_citation_manifest
    from test_agent_citation_manifest import ENTRY_ID, _finish_call, _read_call

    pilot = WikiPilot()
    doc = replace(BASE, id=ENTRY_ID, locator="p2")
    (ticket,) = pilot.refresh([doc], rules="1")
    publish(pilot, ticket, doc)
    (topic,) = pilot.topics(*PAGE)
    (item,) = topic.evidence
    hint = {"name": "wiki", "result": {"ok": True, "text": pilot.render(*PAGE)}}
    read = _read_call("# Slide 2\n" + doc.text)
    wrong = _read_call("# Slide 2\n另一条款。")
    for history, page, guard in (
        ([hint], 2, "citations_without_source_read"),
        ([hint, wrong], 2, "citation_quote_not_found"),
        ([hint, read], 3, "citation_page_not_verified"),
        ([hint, read], 2, None),
    ):
        manifest, error = prepare_finish_citation_manifest(
            _finish_call(quote=item.quote, page=page), history
        )
        if guard is None:
            assert error is None and manifest[0]["source"] == "read_files"
        else:
            assert not manifest and error["guard"] == guard


def _links(groups):
    return {
        f"{left}-{right}"
        for docs in groups.values()
        for left, right in combinations(sorted(docs), 2)
    }


def test_frozen_p16_replay():
    groups = json.loads((Path(__file__).parent / "fixtures" / "wiki_p17.json").read_bytes())
    # Selected on this development set. Same operation, potentially different terms.
    positive = set(
        "A01-A02 A01-A03 A02-A03 B01-B02 B03-B04 B05-B06 B08-B09 B12-B13 C02-C08 D01-D02 D02-D03".split()
    )
    negative = set(
        "A01-A05 A03-A05 A06-A07 A08-A11 B01-B05 B05-B07 B09-B14 B12-B14 C02-C05 C03-C08 D01-D09 D06-D08".split()
    )
    rows = {}
    docs = {}
    baseline = defaultdict(set)
    expected = Counter()
    for batch, group in enumerate(groups):
        for row in group:
            key = row["id"]
            rows[key] = row
            # Offsets address this quote projection only. Original headers are unavailable.
            text = "".join(item["quote"] for item in row["entries"])
            docs[key] = replace(BASE, id=key, subject=str(batch), title=key, text=text)
            for item in row["entries"]:
                baseline[batch, item["topic"]].add(key)
                expected[key, item["topic"], item["quote"]] += 1

    pilot = WikiPilot()
    for ticket in pilot.refresh(docs.values(), rules="frozen"):
        pilot.publish(ticket, rows[ticket.id])
    merged = defaultdict(set)
    actual = Counter()
    for batch in range(len(groups)):
        page = (BASE.scope, str(batch))
        for topic in pilot.topics(*page):
            assert topic == pilot.read_topic(*page, topic.key)
            for e in topic.evidence:
                assert docs[e.source].text[e.start : e.end] == e.quote
                merged[batch, topic.key].add(e.document)
                actual[e.source, e.topic, e.quote] += 1
    assert actual == expected and actual.total() == 94
    pages = [(BASE.scope, str(batch)) for batch in range(len(groups))]
    snapshots = [pilot.topics(*page) for page in pages]
    multi = [
        topic
        for page in snapshots
        for topic in page
        if len({e.document for e in topic.evidence}) > 1
    ]
    assert all(topic.review for topic in multi)
    assert len({e.document for t in multi for e in t.evidence}) == 14
    assert sum(len(t.evidence) for t in multi) == 19
    print("retained", actual.total(), "review", sum(t.review for page in snapshots for t in page))
    assert pilot.refresh(reversed(docs.values()), rules="frozen") == []
    assert [pilot.topics(*page) for page in pages] == snapshots
    reverse = WikiPilot()
    for ticket in reverse.refresh(reversed(docs.values()), rules="frozen"):
        reverse.publish(ticket, rows[ticket.id])
    assert [reverse.topics(*page) for page in pages] == snapshots
    assert len(docs) == 45 and len(groups) == 6
    assert len(baseline) == 85 and len(_links(baseline)) == 3
    assert _links(baseline) <= _links(merged) <= positive
    assert not _links(merged) & negative
    for label, buckets in (("P16", baseline), ("P17", merged)):
        links = _links(buckets)
        print(
            label,
            "topics",
            len(buckets),
            "multi",
            sum(len(d) > 1 for d in buckets.values()),
            "positive",
            len(links & positive),
            "negative",
            len(links & negative),
            "missing",
            sorted(positive - links),
        )
    assert len(merged) == 79 and sum(len(d) > 1 for d in merged.values()) == 8
    assert positive - _links(merged) == {"A01-A03", "B08-B09", "C02-C08"}
