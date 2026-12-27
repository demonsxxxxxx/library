"""Synthetic document-number evidence, independent of search ranking and model output."""

from tools.wiki_evidence import citations, declarations, discover


def test_declarations_require_title_or_first_header():
    assert declarations("报销办法 AB-123", "依 CD-456 办理。") == {"AB-123"}
    assert declarations("经办指引", "\n  文号：财办〔2025〕8号\r\n依据新规。") == {
        "财办〔2025〕8号"
    }
    assert declarations("归档规程", "归档字第09号。新流程按 AB-123。") == {"归档字第09号"}
    assert declarations("执行细则（国办发〔2026〕1号）", "") == {"国办发〔2026〕1号"}
    assert declarations("说明", "编号：GX-2026-018。") == {"GX-2026-018"}
    assert declarations("关于废止 AB-123 的通知", "AB-123 同时废止。") == set()
    assert declarations("参照财办〔2025〕8号", "按财办〔2025〕8号办理。") == set()
    assert declarations("说明", "正文。\nAB-123") == set()


def test_candidate_boundaries_reject_partial_or_invented_codes():
    text = "按 XAB-123、AB-1234、AB-123-4、_AB-123、AB-123X 与 GX-2026-018。"
    assert citations(text, ["AB-123", "GX-2026", "AB-123X", "GX-2018-013"]) == []
    assert discover(text) == {"XAB-123", "AB-1234", "AB-123-4", "GX-2026-018"}
    text = "据市财办〔2025〕8号，按新规字第09号。"
    assert citations(text, ["财办〔2025〕8号", "规字第09号", "新规字第9号"]) == []


def test_number_list_and_repeated_evidence_keep_independent_source_offsets():
    text = "导言。\n执行财办〔2025〕8号及审字第3号，另见 GX-2026-018。废止财办〔2025〕8号。"
    numbers = ["GX-2026-018", "审字第3号", "财办〔2025〕8号", "财办〔2025〕8号"]
    found = citations(text, iter(numbers))
    assert [(c.number, c.kind, text[c.start : c.end]) for c in found] == [
        ("财办〔2025〕8号", "reference", "执行财办〔2025〕8号及审字第3号"),
        ("审字第3号", "reference", "执行财办〔2025〕8号及审字第3号"),
        ("GX-2026-018", "reference", "另见 GX-2026-018"),
        ("财办〔2025〕8号", "revoke", "废止财办〔2025〕8号"),
    ]


def test_negative_conditional_and_ambiguous_text_needs_review():
    for text in (
        "见旧版说明 AB-123。",
        "按 AB-123（待批）执行。",
        "审批前，按 AB-123 办理。",
        "AB-123 未废止。",
        "审批通过后废止 AB-123。",
        "如果条件具备，废止 AB-123。",
        "是否废止 AB-123？",
        "AB-123。",
        "拟废止 AB-123。",
        "不再按 AB-123 办理。",
        "AB-123 已部分废止。",
        "按 AB-123 执行，但尚未生效。",
    ):
        assert [c.kind for c in citations(text, ["AB-123"])] == ["review"], text


def test_new_and_old_rules_in_same_sentence_and_coordinated_repeal():
    text = "原按 AB-123，现改按 XY-456。AB-123、CD-789 同时废止。"
    assert [(c.number, c.kind) for c in citations(text, discover(text))] == [
        ("AB-123", "review"),
        ("XY-456", "reference"),
        ("AB-123", "revoke"),
        ("CD-789", "revoke"),
    ]
    assert [c.kind for c in citations("按 AB-123 和 CD-789。", ["CD-789"])] == ["reference"]


def test_repeal_has_one_target_even_if_model_skips_a_number():
    text = "依据财办〔2025〕8号废止财办〔2025〕2号。"
    assert [c.kind for c in citations(text, ["财办〔2025〕8号"])] == ["reference"]
    assert [c.kind for c in citations(text, ["财办〔2025〕2号"])] == ["revoke"]
    assert [c.kind for c in citations("旧版 AB-123 同时废止。", ["AB-123"])] == ["revoke"]


def test_first_page_header_and_non_document_identifiers():
    assert declarations("表单", "[Page 1]\n\n文号：财办〔2026〕2号\n正文") == {"财办〔2026〕2号"}
    assert declarations("表单", "[Page 2]\n文号：财办〔2026〕2号\n正文") == set()
    assert declarations("表单", "[Page 1]\n说明\nAB-123") == set()
    assert declarations("设备型号 AB-123", "") == set()
    assert declarations("AB-123/04 附录", "") == set()
    assert citations("依据 AB-123/04 执行。", ["AB-123"]) == []
    assert citations("按设备编号 AB-123 办理。", ["AB-123"])[0].kind == "review"
    assert [c.kind for c in citations("依据 AB-123 废止 AB-123。", ["AB-123"])] == [
        "review",
        "review",
    ]


def test_partial_or_rescinded_repeals_are_review_only():
    for sentence in (
        "废止 AB-123 第三条。",
        "废止 AB-123 的决定，现已撤回。",
        "按 AB-123 办理，但该流程已失效。",
        "按 AB-123 办理，现已不再执行。",
        "不得按 AB-123 办理。",
    ):
        assert [c.kind for c in citations(sentence, ["AB-123"])] == ["review"], sentence
