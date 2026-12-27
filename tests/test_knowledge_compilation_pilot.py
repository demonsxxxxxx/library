"""Regression cases for the synthetic DeepSeek replay, including stale source hints."""

import json
from dataclasses import replace

import pytest

from library.share_index.knowledge import KnowledgeIndex
from test_share_partitions import P, Q, fixture_tree, open_store, tick
from test_share_partitions import store as fixture
from tools.knowledge_compilation_pilot import CompilationPilot, Fragment


store = fixture
TERM = Fragment(
    id="term",
    scope="现场",
    subject="服务点",
    title="交接用语",
    revision="r1",
    locator="p2",
    text="班组说的小票，对应付款凭证。",
    origin="synthetic",
    allowed=True,
)
GUIDE = replace(TERM, id="guide", title="业务说明", text="付款凭证的受理条件见办理细则 BK-314。")
RULE = replace(TERM, id="rule", subject="中心", title="办理细则 BK-314", text="周三受理。")


def row(doc, *, aliases=None, refs=None, quote=None):
    return dict(
        id=doc.id,
        role="术语" if aliases else "导航",
        aliases=aliases or [],
        refs=refs or [],
        quote=doc.text if quote is None else quote,
    )


def test_only_exact_scoped_terms_with_current_provenance():
    pilot = CompilationPilot()
    other = replace(TERM, id="other", text="小票对应进场单。")
    first, second = pilot.refresh([TERM, other], rules="1")
    hint = pilot.publish(first, row(TERM, aliases=[["小票", "付款凭证"], ["付款凭证", "小票"]]))
    assert hint.rejected == ("alias",)
    assert hint.source is first and hint.source.locator == "p2"
    assert TERM.text[hint.start : hint.start + len(hint.quote)] == hint.quote
    assert not pilot.alternatives("另一范围", TERM.subject, "小票")
    assert not pilot.alternatives(TERM.scope, "另一主体", "小票")
    assert not pilot.alternatives(TERM.scope, TERM.subject, "小票要放哪？")
    second_hint = pilot.publish(second, row(other, aliases=[["小票", "进场单"]]))
    assert pilot.alternatives(TERM.scope, TERM.subject, "小票") == {
        "付款凭证": [hint],
        "进场单": [second_hint],
    }
    assert pilot.refresh([TERM], rules="1") == []
    assert pilot.alternatives(TERM.scope, TERM.subject, "小票") == {"付款凭证": [hint]}


def test_checkpoint_restarts_with_only_current_verified_work(tmp_path):
    path = tmp_path / "compiled.json"
    first = CompilationPilot(checkpoint=path)
    docs = [TERM, GUIDE, RULE]
    term, guide, rule = first.refresh(docs, rules="1")
    first.publish(term, row(TERM, aliases=[["小票", "付款凭证"], ["小票", "模型臆造"]]))
    first.publish(guide, row(GUIDE, refs=["BK-314"]))
    first.checkpoint()
    assert "模型臆造" not in path.read_text("utf-8")

    restarted = CompilationPilot(checkpoint=path)
    (pending,) = restarted.refresh(docs, rules="1")
    assert pending.id == rule.id
    with pytest.raises(ValueError, match="Stale"):
        restarted.publish(rule, row(RULE))
    (hint,) = restarted.alternatives(TERM.scope, TERM.subject, "小票")["付款凭证"]
    assert hint.source is not term and hint.source.fingerprint == term.fingerprint
    assert hint.rejected == ("alias",)
    assert restarted.targets(restarted.ticket(GUIDE.id), "BK-314") == (pending,)
    restarted.publish(pending, row(RULE))
    restarted.checkpoint()

    # Same revision and different actual input. Force revalidation on restart.
    changed = replace(TERM, text=TERM.text + "换版。")
    updated = CompilationPilot(checkpoint=path)
    (job,) = updated.refresh([changed, GUIDE, RULE], rules="1")
    assert job.id == TERM.id and not updated.alternatives(TERM.scope, TERM.subject, "小票")
    assert len(CompilationPilot(checkpoint=path).refresh(docs, rules="2")) == 3


def test_failed_revoke_fences_reads_and_retries_from_last_checkpoint(tmp_path, monkeypatch):
    path = tmp_path / "compiled.json"
    pilot = CompilationPilot(checkpoint=path)
    (term,) = pilot.refresh([TERM], rules="1")
    pilot.publish(term, row(TERM, aliases=[["小票", "付款凭证"]]))
    pilot.checkpoint()
    saved = path.read_bytes()

    def fail_sync(fd):
        raise OSError("sync failed")

    with monkeypatch.context() as patch:
        patch.setattr("tools.knowledge_compilation_pilot.os.fsync", fail_sync)
        with pytest.raises(OSError, match="sync failed"):
            pilot.refresh([], rules="1")
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == saved
    assert not pilot.alternatives(TERM.scope, TERM.subject, "小票")
    with pytest.raises(ValueError, match="Refresh"):
        pilot.checkpoint()
    assert pilot.refresh([], rules="1") == []
    assert json.loads(path.read_text("utf-8")) == []
    (fresh,) = CompilationPilot(checkpoint=path).refresh([TERM], rules="1")
    assert fresh is not term


def test_checkpoint_fences_revocation_and_invalid_cached_quote(tmp_path):
    path = tmp_path / "compiled.json"
    pilot = CompilationPilot(checkpoint=path)
    (term,) = pilot.refresh([TERM], rules="1")
    pilot.publish(term, row(TERM, aliases=[["小票", "付款凭证"]]))
    pilot.checkpoint()
    restored = CompilationPilot(checkpoint=path)
    assert not restored.refresh([replace(TERM, allowed=False)], rules="1")
    with pytest.raises(ValueError, match="Stale"):
        restored.ticket(TERM.id)
    assert json.loads(path.read_text("utf-8")) == []
    new = CompilationPilot(checkpoint=path)
    (fresh,) = new.refresh([TERM], rules="1")
    new.publish(fresh, row(TERM, aliases=[["小票", "付款凭证"]]))
    new.checkpoint()
    altered = json.loads(path.read_text("utf-8"))
    altered[0]["quote"] = "不是原句"
    path.write_text(json.dumps(altered), encoding="utf-8")
    bad = CompilationPilot(checkpoint=path)
    with pytest.raises(ValueError, match="literal"):
        bad.refresh([TERM], rules="1")
    assert not bad.alternatives(TERM.scope, TERM.subject, "小票")
    with pytest.raises(ValueError, match="Stale"):
        bad.ticket(TERM.id)


@pytest.mark.parametrize(
    "field", ["title", "text", "subject", "scope", "revision", "locator", "rules"]
)
def test_input_change_recompiles_only_changed_sources(field):
    pilot = CompilationPilot()
    ticket, other = pilot.refresh([TERM, GUIDE], rules="1")
    result = row(TERM, aliases=[["小票", "付款凭证"]])
    pilot.publish(ticket, result)
    pilot.publish(other, row(GUIDE, refs=["BK-314"]))
    assert pilot.refresh([GUIDE, TERM], rules="1") == []
    if field == "rules":
        new, new_other = pilot.refresh([TERM, GUIDE], rules="2")
        assert new_other.fingerprint != other.fingerprint
    else:
        edited = replace(TERM, **{field: getattr(TERM, field) + "2"})
        (new,) = pilot.refresh([edited, GUIDE], rules="1")
    assert new.fingerprint != ticket.fingerprint
    assert not pilot.alternatives(TERM.scope, TERM.subject, "小票")
    with pytest.raises(ValueError, match="Stale"):
        pilot.publish(ticket, result)


@pytest.mark.parametrize("origin", ["ocr", "mixed", "unknown", "native"])
def test_only_allowed_synthetic_fragments_enter_the_pilot(origin):
    pilot = CompilationPilot()
    assert (
        pilot.refresh([replace(TERM, origin=origin), replace(GUIDE, allowed=False)], rules="1")
        == []
    )


def test_revoke_readd_and_failed_refresh_fence_the_previous_inventory():
    pilot = CompilationPilot()
    (ticket,) = pilot.refresh([TERM], rules="1")
    candidate = row(TERM, aliases=[["小票", "付款凭证"]])
    assert not pilot.refresh([replace(TERM, allowed=False)], rules="1")
    (new,) = pilot.refresh([TERM], rules="1")
    with pytest.raises(ValueError, match="Stale"):
        pilot.publish(ticket, candidate)
    pilot.publish(new, candidate)
    with pytest.raises(ValueError, match="Missing"):
        pilot.refresh([replace(TERM, allowed=False), replace(GUIDE, revision="")], rules="1")
    assert not pilot.alternatives(TERM.scope, TERM.subject, "小票")
    with pytest.raises(ValueError, match="Stale"):
        pilot.read_order(TERM.scope, [new])
    with pytest.raises(ValueError, match="Duplicate"):
        pilot.refresh([TERM, TERM], rules="1")


def test_quote_identity_and_individual_fields():
    pilot = CompilationPilot()
    dup = replace(TERM, id="second", text=TERM.text * 2)
    term, other = pilot.refresh([TERM, dup], rules="1")
    with pytest.raises(ValueError, match="Mismatched"):
        pilot.publish(term, row(dup))
    with pytest.raises(ValueError, match="literal"):
        pilot.publish(term, row(TERM, quote=TERM.text.replace("，", "")))
    with pytest.raises(ValueError, match="literal"):
        pilot.publish(other, row(dup, quote=TERM.text))
    with pytest.raises(ValueError, match="lists"):
        pilot.publish(term, {**row(TERM), "aliases": "小票"})
    hint = pilot.publish(term, row(TERM, aliases=[[], [None, "付款凭证"], ["小票", "发票"]]))
    assert hint.aliases == () and hint.rejected == ("alias",) * 3
    with pytest.raises(ValueError, match="Duplicate"):
        pilot.publish(term, row(TERM))


@pytest.mark.parametrize(
    ("text", "quote", "expected"),
    [
        ("旧称小票对应付款凭证，现已停用。", "小票对应付款凭证", ()),
        ("小票和付款凭证要分别保存。", None, ()),
        ("小票代号为付款凭证。", None, ()),
        ("付款凭证叫作小票。", None, (("小票", "付款凭证"),)),
        ("付款凭证，柜台平时就叫小票。", None, (("小票", "付款凭证"),)),
        ("顾客问能否开‘小票’，说的是付款凭证。", None, (("小票", "付款凭证"),)),
        ("小票已打印，另一位顾客说的是付款凭证。", None, ()),
        ("‘小票’，说的是付款凭证还是进场单？", None, ()),
        ("‘小票’，说的是付款凭证还是进场单？", "‘小票’，说的是付款凭证", ()),
        ("演练时把付款凭证临时叫作小票。", None, ()),
        ("旧规把付款凭证俗称为小票，现已改用新称呼。", None, ()),
        ("曾提议将付款凭证简称为小票，提议未获通过。", "付款凭证简称为小票", ()),
        ("柜台用语｜系统名称｜岗位\n小票｜付款凭证｜柜员", None, (("小票", "付款凭证"),)),
    ],
)
def test_literal_cooccurrence_does_not_establish_direction(text, quote, expected):
    pilot = CompilationPilot()
    doc = replace(TERM, text=text)
    (ticket,) = pilot.refresh([doc], rules="1")
    result = row(doc, aliases=[["小票", "付款凭证"], ["付款凭证", "小票"]], quote=quote)
    assert pilot.publish(ticket, result).aliases == expected


@pytest.mark.parametrize(
    ("text", "spoken", "formal"),
    [
        ("去年封单指订单取消，今年起改指订单锁定。", "封单", "订单取消"),
        ("把钱打出去指款项支付，款项收取则是资金转入。", "把钱打出去", "款项收取"),
    ],
)
def test_earlier_meaning_or_cue_in_another_clause_is_not_a_match(text, spoken, formal):
    pilot = CompilationPilot()
    doc = replace(TERM, text=text)
    (ticket,) = pilot.refresh([doc], rules="1")
    hint = pilot.publish(ticket, row(doc, aliases=[[spoken, formal]]))
    assert not hint.aliases and hint.rejected == ("alias",)


def test_recheck_both_sides_of_reference_before_budgeted_read():
    pilot = CompilationPilot()
    reply = replace(TERM, id="reply")
    elsewhere = replace(RULE, id="outside", scope="其他")
    docs = [TERM, reply, GUIDE, RULE, elsewhere]
    one, two, source, target, outside = pilot.refresh(docs, rules="1")
    pilot.publish(one, row(TERM, aliases=[["小票", "付款凭证"]]))
    pilot.publish(source, row(GUIDE, refs=["BK-314", "BK-314", "BK-3141"]))
    assert pilot.targets(source, "BK-314") == (target,)
    ranked = [one, two, source]
    assert pilot.read_order(TERM.scope, ranked) == ranked
    assert pilot.read_order(TERM.scope, ranked, term="小票") == [one, source, target]
    assert pilot.read_order(TERM.scope, ranked, term="付款凭证") == [one, source, target]
    assert pilot.read_order(TERM.scope, ranked, term="受理条件") == ranked
    assert pilot.read_order(TERM.scope, [one, source, two]) == [one, source, target]
    with pytest.raises(ValueError, match="scope"):
        pilot.read_order(TERM.scope, [one, outside])
    pilot.refresh([*docs, replace(RULE, id="copy")], rules="1")
    assert len(pilot.targets(source, "BK-314")) == 2
    assert pilot.read_order(TERM.scope, ranked, term="小票") == ranked
    assert pilot.read_order(TERM.scope, ranked, term="付款凭证") == ranked
    pilot.refresh([TERM, reply, GUIDE, replace(RULE, allowed=False)], rules="1")
    assert pilot.targets(source, "BK-314") == ()
    assert pilot.read_order(TERM.scope, ranked, term="小票") == ranked
    with pytest.raises(ValueError, match="Stale"):
        pilot.read_order(TERM.scope, [target])
    pilot.refresh([*docs[:3], replace(RULE, revision="r2")], rules="1")
    (fresh,) = pilot.targets(source, "BK-314")
    assert fresh.revision == "r2" and fresh is not target
    pilot.refresh([RULE], rules="1")
    with pytest.raises(ValueError, match="Stale"):
        pilot.targets(source, "BK-314")


def test_unrelated_or_conflicting_alias_cannot_promote_a_late_link():
    pilot = CompilationPilot()
    noise = replace(TERM, id="second", text="小票对应收货单。")
    one, two, third, _ = pilot.refresh([TERM, noise, GUIDE, RULE], rules="1")
    pilot.publish(third, row(GUIDE, refs=["BK-314"]))
    pilot.publish(two, row(noise, aliases=[["小票", "收货单"]]))
    ranked = [one, two, third]
    assert pilot.read_order(TERM.scope, ranked, term="小票") == ranked
    pilot.publish(one, row(TERM, aliases=[["小票", "付款凭证"]]))
    assert pilot.read_order(TERM.scope, ranked, term="小票") == ranked


def test_formal_phrase_requires_a_current_same_subject_glossary():
    pilot = CompilationPilot()
    first = replace(RULE, subject=GUIDE.subject)
    other = replace(TERM, id="work", text="收款记录。")
    docs = [first, other, GUIDE, TERM]
    rule, work, guide, term = pilot.refresh(docs, rules="1")
    pilot.publish(rule, row(first))
    pilot.publish(work, row(other))
    pilot.publish(guide, row(GUIDE, refs=["BK-314"]))
    pilot.publish(term, row(TERM, aliases=[["小票", "付款凭证"]]))
    ranked = [rule, work, term, guide]
    assert pilot.read_order(TERM.scope, ranked, term="付款凭证") == [rule, guide, work]
    pilot.refresh([first, other, GUIDE, replace(TERM, allowed=False)], rules="1")
    assert pilot.read_order(TERM.scope, [rule, work, guide], term="付款凭证") == [rule, work, guide]
    elsewhere = replace(TERM, subject="其他服务点")
    (new,) = pilot.refresh([first, other, GUIDE, elsewhere], rules="1")
    pilot.publish(new, row(elsewhere, aliases=[["小票", "付款凭证"]]))
    assert pilot.read_order(TERM.scope, [rule, work, guide], term="付款凭证") == [rule, work, guide]


@pytest.mark.parametrize("rank", [2, 3, 4, 5])
@pytest.mark.parametrize(
    "text",
    [
        "付款凭证请到柜台领取。收货单的受理条件见 BK-314。",
        "付款凭证的受理条件见 BK-314-8。收货单的受理条件见 BK-314。",
    ],
)
def test_term_and_number_in_separate_sentences_do_not_promote_an_unrelated_rule(text, rank):
    pilot = CompilationPilot()
    notice = replace(GUIDE, text=text)
    noise = [replace(TERM, id=f"work-{n}", text="收款记录。") for n in range(3)]
    term, guide, target, *work = pilot.refresh([TERM, notice, RULE, *noise], rules="1")
    pilot.publish(term, row(TERM, aliases=[["小票", "付款凭证"]]))
    pilot.publish(guide, row(notice, refs=["BK-314"]))
    assert pilot.targets(guide, "BK-314") == (target,)
    ranked = [term, *work]
    ranked.insert(rank - 1, guide)
    expected = ranked[:3]
    for term_text in ("小票", "付款凭证"):
        assert pilot.read_order(TERM.scope, ranked, term=term_text) == expected


@pytest.mark.parametrize(
    ("text", "refs", "rejected"),
    [
        ("付款凭证的受理条件见旧版办理细则 BK-314。", (), ("reference",)),
        ("付款凭证的受理条件见办理细则 BK-314（待批）。", (), ("reference",)),
        (GUIDE.text, ("BK-314",), ()),
    ],
)
def test_clipped_reference_keeps_the_status_from_its_fragment(text, refs, rejected):
    pilot = CompilationPilot()
    doc = replace(GUIDE, text=text)
    (source,) = pilot.refresh([doc], rules="1")
    hint = pilot.publish(source, row(doc, refs=["BK-314"], quote="办理细则 BK-314"))
    assert hint.refs == refs
    assert hint.rejected == rejected


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("原按 BK-314，现改按 XY-456。", "原按 BK-314"),
        ("原按 BK-314，现改按 XY-456。", None),
        ("详情见 BK-314-8。", "详情见 BK-314"),
        ("依据已撤销的 BK-314。", "BK-314"),
    ],
)
def test_shortened_or_incomplete_reference_cannot_displace_a_candidate(text, quote):
    pilot = CompilationPilot()
    doc = replace(GUIDE, text=text)
    source, term, _ = pilot.refresh([doc, TERM, RULE], rules="1")
    pilot.publish(source, row(doc, refs=["BK-314"], quote=quote))
    assert pilot.read_order(doc.scope, [source, term]) == [source, term]


def test_source_number_is_not_an_outgoing_reference():
    pilot = CompilationPilot()
    doc = replace(GUIDE, title="说明 BK-314")
    source, _ = pilot.refresh([doc, RULE], rules="1")
    assert pilot.publish(source, row(doc, refs=["BK-314"])).refs == ()


@pytest.fixture
async def reopened(store, tmp_path):
    clipped = "付款凭证办理见 BK-314。"
    ambiguous = replace(GUIDE, id="clipped", text=clipped + "退回材料见 XY-456。")
    docs = [
        replace(TERM, text="前言。" + TERM.text),
        replace(TERM, id="reply", text="收款记录。"),
        GUIDE,
        ambiguous,
        RULE,
        replace(RULE, id="copy", scope="其他", text="周五受理。"),
    ]
    files = {f"{P}/{d.id}.docx": replace(d, revision=d.id) for d in docs}
    tree = fixture_tree()
    tree[P] = {f"{d.id}.docx": 1 for d in docs}
    tree[Q] = {}
    for _ in range(4):
        await tick(store, tree)
    generation, entries = store.bodies.batch()
    bodies = [
        (path, size, stamp, files[path].revision, "ready", files[path].text, False)
        for path, size, stamp in entries
    ]
    store.bodies.publish((generation, bodies, 0, 0))
    index = KnowledgeIndex(store.bodies, rules="1")
    for path, doc in files.items():
        assert index.refresh(path, [doc]) == 1
    rows = {doc.id: row(doc) for doc in docs}
    rows[TERM.id] = row(TERM, aliases=[["小票", "付款凭证"], ["小票", "收款记录"]])
    rows[GUIDE.id] = row(GUIDE, refs=["BK-314"])
    rows[ambiguous.id] = row(ambiguous, refs=["BK-314"], quote=clipped)
    for job in index.claim(limit=len(docs)):
        index.publish(job, rows[job.id])
    return KnowledgeIndex(open_store(tmp_path).bodies, rules="1")


def test_query_terms_follow_reopened_scope_subject_and_grant(reopened):
    replay = CompilationPilot.from_index(reopened, TERM.scope)
    question = "小票什么时候受理？"
    formal = "付款凭证什么时候受理？"
    assert replay.query_terms(TERM.scope, TERM.subject, question) == (question, "付款凭证")
    assert replay.query_terms(TERM.scope, TERM.subject, formal) == (formal,)
    assert replay.query_terms("其他", TERM.subject, question) == (question,)
    for subject in ("", RULE.subject):
        assert replay.query_terms(TERM.scope, subject, question) == (question,)

    reopened.queue.store.pause_grant(revoke=True)
    revoked = CompilationPilot.from_index(reopened, TERM.scope)
    assert revoked.query_terms(TERM.scope, TERM.subject, question) == (question,)


def test_query_terms_wait_for_complete_scope():
    pilot = CompilationPilot()
    outside = replace(RULE, id="outside", scope="其他")
    term, guide, rule, _ = pilot.refresh([TERM, GUIDE, RULE, outside], rules="1")
    pilot.publish(term, row(TERM, aliases=[["小票", "付款凭证"]]))
    pilot.publish(guide, row(GUIDE, refs=["BK-314"]))
    question = "小票什么时候受理？"
    assert pilot.query_terms(TERM.scope, TERM.subject, question) == (question,)
    pilot.publish(rule, row(RULE))
    assert pilot.query_terms(TERM.scope, TERM.subject, question) == (question, "付款凭证")


@pytest.mark.parametrize(("formal", "extra"), [("付款凭证", ("付款凭证",)), ("进场单", ())])
def test_query_terms_require_agreement_across_sources(formal, extra):
    pilot = CompilationPilot()
    other = replace(TERM, id="other", text=f"小票对应{formal}。")
    one, two = pilot.refresh([TERM, other], rules="1")
    pilot.publish(one, row(TERM, aliases=[["小票", "付款凭证"]]))
    pilot.publish(two, row(other, aliases=[["小票", formal]]))
    question = "小票什么时候受理？"
    assert pilot.query_terms(TERM.scope, TERM.subject, question) == (question, *extra)


def test_query_terms_do_not_choose_between_two_spoken_terms():
    pilot = CompilationPilot()
    other = replace(TERM, id="other", text="白单对应进场单。")
    one, two = pilot.refresh([TERM, other], rules="1")
    pilot.publish(one, row(TERM, aliases=[["小票", "付款凭证"]]))
    pilot.publish(two, row(other, aliases=[["白单", "进场单"]]))
    assert pilot.query_terms(TERM.scope, TERM.subject, "白单") == ("白单", "进场单")
    for conjunction in ("、", "和", "或", "以及"):
        for first, second in (("小票", "白单"), ("白单", "小票")):
            question = f"{first}{conjunction}{second}什么时候受理？"
            assert pilot.query_terms(TERM.scope, TERM.subject, question) == (question,)


def test_query_terms_match_whole_aliases():
    pilot = CompilationPilot()
    doc = replace(TERM, text="ABC对应付款凭证。二看对应复诊登记。")
    (ticket,) = pilot.refresh([doc], rules="1")
    pilot.publish(ticket, row(doc, aliases=[["ABC", "付款凭证"], ["二看", "复诊登记"]]))
    assert pilot.query_terms(doc.scope, doc.subject, "二看") == ("二看", "复诊登记")
    question = "ABC 什么时候受理？"
    assert pilot.query_terms(doc.scope, doc.subject, question) == (question, "付款凭证")
    for embedded in ("XABC 什么时候受理？", "ABC-2 什么时候受理？", "大二看病怎么报销？"):
        assert pilot.query_terms(doc.scope, doc.subject, embedded) == (embedded,)


@pytest.mark.parametrize(
    ("text", "spoken", "quote"),
    [
        ("XABC对应付款凭证。", "ABC", "ABC对应付款凭证。"),
        ("开票小票对应付款凭证。", "小票", "小票对应付款凭证。"),
        ("小票对应付款凭证补发申请。", "小票", "小票对应付款凭证"),
    ],
)
def test_clipped_alias_cannot_seed_query_terms(text, spoken, quote):
    pilot = CompilationPilot()
    doc = replace(TERM, text=text)
    (ticket,) = pilot.refresh([doc], rules="1")
    candidate = row(doc, aliases=[[spoken, "付款凭证"]], quote=quote)
    hint = pilot.publish(ticket, candidate)
    assert not hint.aliases and hint.rejected == ("alias",)
    question = f"{spoken}什么时候受理？"
    assert pilot.query_terms(doc.scope, doc.subject, question) == (question,)


def test_exact_phrase_inside_quoted_definition_and_refresh():
    pilot = CompilationPilot()
    doc = replace(TERM, text="柜台解释：‘小票对应付款凭证补发申请’。")
    (ticket,) = pilot.refresh([doc], rules="1")
    pair = ["小票", "付款凭证补发申请"]
    pilot.publish(ticket, row(doc, aliases=[pair], quote="小票对应付款凭证补发申请"))
    question = "  小票怎么办理？  "
    assert pilot.query_terms(doc.scope, doc.subject, question) == (question, pair[1])
    pilot.refresh([replace(doc, revision="r2")], rules="1")
    assert pilot.query_terms(doc.scope, doc.subject, question) == (question,)


def test_replay_reads_verified_evidence_and_metadata_only(reopened):
    replay = CompilationPilot.from_index(reopened, TERM.scope)
    ids = ("term", "reply", "guide", "rule", "clipped")
    term, reply, guide, rule, clipped = map(replay.ticket, ids)
    assert all(not doc.text for doc in replay._fragments.values())
    with pytest.raises(ValueError, match="Stale"):
        replay.ticket("copy")
    aliases = replay.alternatives(TERM.scope, TERM.subject, "小票")
    assert list(aliases) == ["付款凭证"]
    (hint,) = aliases["付款凭证"]
    assert (hint.source, hint.quote, hint.start) == (term, TERM.text, len("前言。"))
    for phrase in ("小票", "付款凭证"):
        ranked = [term, reply, guide]
        assert replay.read_order(TERM.scope, ranked, term=phrase) == [term, guide, rule]
        ranked = [term, reply, clipped]
        assert replay.read_order(TERM.scope, ranked, term=phrase) == ranked
    with pytest.raises(ValueError, match="Read-only"):
        replay.publish(rule, row(RULE))
    with pytest.raises(ValueError, match="Read-only"):
        replay.refresh([TERM], rules="1")
    with pytest.raises(ValueError, match="Read-only"):
        replay.checkpoint()


def test_rebuilt_replay_fences_old_tickets_duplicate_numbers_and_revocation(reopened):
    previous = CompilationPilot.from_index(reopened, TERM.scope)
    copy = replace(RULE, id="copy", revision="copy", text="周五受理。")
    assert reopened.refresh(f"{P}/copy.docx", [copy]) == 1
    with pytest.raises(ValueError, match="Incomplete"):
        CompilationPilot.from_index(reopened, TERM.scope)
    (job,) = reopened.claim(limit=1)
    reopened.publish(job, row(copy))
    replay = CompilationPilot.from_index(reopened, TERM.scope)
    with pytest.raises(ValueError, match="Stale"):
        replay.read_order(TERM.scope, [previous.ticket(TERM.id)])
    ranked = [replay.ticket(key) for key in ("term", "reply", "guide")]
    assert len(replay.targets(ranked[-1], "BK-314")) == 2
    assert replay.read_order(TERM.scope, ranked, term="小票") == ranked

    reopened.queue.store.pause_grant(revoke=True)
    revoked = CompilationPilot.from_index(reopened, TERM.scope)
    assert not revoked.alternatives(TERM.scope, TERM.subject, "小票")
    with pytest.raises(ValueError, match="Stale"):
        revoked.ticket(RULE.id)
    with pytest.raises(ValueError, match="Stale"):
        revoked.read_order(TERM.scope, ranked, term="小票")


def test_quote_ending_at_a_partial_second_number_cannot_connect_the_term():
    pilot = CompilationPilot()
    notice = replace(GUIDE, text="收货单见 BK-314。付款凭证见 BK-314-8。")
    reply = replace(TERM, id="reply")
    term, work, guide, _ = pilot.refresh([TERM, reply, notice, RULE], rules="1")
    pilot.publish(term, row(TERM, aliases=[["小票", "付款凭证"]]))
    pilot.publish(guide, row(notice, refs=["BK-314"], quote=notice.text[:-3]))
    ranked = [term, work, guide]
    assert pilot.read_order(TERM.scope, ranked, term="小票") == ranked
