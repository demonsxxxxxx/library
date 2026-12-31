"""Synthetic private catalogue questions, with no model or stored data."""

import pytest

from library.share_index.question import QuestionScope, fact_terms, parse_question, question_terms


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("查一下 AB345D 三批材料交付的金额分别是多少", ("材料交付",)),
        ("XY21 的采购记录里，签收日期是什么时候？", ("签收日期", "采购记录")),
        ("请问 XY21（美国 IND）两次设备验收的负责人是谁？", ("设备验收", "负责人")),
        ("差旅补贴的标准是多少？", ("差旅补贴",)),
        ("内部采购中心的负责人是谁？", ("内部采购中心", "负责人")),
        ("XY21 的上限是多少？", ()),
        ("XY21 三批材料交付的金额应该用哪版？", ()),
        ("XY21 《采购记录》中的单价是多少？", ()),
        ("XY21 材料交付的金额在哪页？", ()),
        ("XY21 和 XY22 的采购金额是多少？", ()),
        ("XY21 的第3批材料交付的金额是多少？", ("第3批材料交付",)),
        ("XY21 那三笔设备采购，费用各是多少？", ("设备采购",)),
        ("XY21 做设备采购那三笔，每一笔的金额有多少？", ("设备采购",)),
        ("帮我核对 XY21 每批的交付日期。", ("交付日期",)),
        ("帮我查查 XY21 进行仓库验收时两次各自的金额。", ("仓库验收",)),
        ("XY21 是在哪些日期交付的？", ("交付日期",)),
        ("查下 XY21 是哪天发货的。", ("发货日期",)),
        ("XY21 这几笔什么时候签收的？", ("签收日期",)),
        ("请列出 XY21 三笔设备采购各自的金额。", ("设备采购",)),
        ("XY21 每次安全培训的负责人是谁？", ("安全培训", "负责人")),
        ("XY21 采购合同第三笔的金额是多少？", ("采购合同第三笔",)),
        ("帮我核对 XY21 采购合同。", ()),
        ("签收日期是什么时候？", ("签收日期",)),
        ("资料/项目/签收日期是多少", ()),
        ("请问这次项目交付实际花费了多少钱？", ()),
    ],
)
def test_fact_terms_preserve_specific_context(query, expected):
    assert fact_terms(query) == expected


@pytest.mark.parametrize(
    ("question", "terms"),
    [
        (
            "我要写 AB345D 中国 BLA，研制和生产情况信息表应该用哪版？",
            ("研制情况信息表", "生产情况信息表"),
        ),
        ("帮我找一下 XY21 美国 IND 的质量协议", ("质量协议",)),
        ("帮我找一下 XY21 美国 IND 阶段的质量协议", ("质量协议",)),
        ("帮我找美国 IND 的质量协议", ("质量协议",)),
        ("请问差旅报销规定在哪里？", ("差旅报销规定",)),
        ("差旅报销规定在哪里？", ("差旅报销规定",)),
        ("员工在职证明在哪里？", ("员工在职证明",)),
        ("员工在岗记录在哪里？", ("员工在岗记录",)),
        ("XY21 项目的设备申请单请帮我找一份", ("设备申请单",)),
        ("《质检手册》哪一页提到了验收标准？", ("验收标准",)),
        ("能帮我找一下供应商台账的原件吗？", ("供应商台账",)),
        ("帮我找差旅报销规定（修订版）", ("差旅报销规定（修订版）",)),
        ("哪里能找到员工手册？", ("员工手册",)),
        ("请查一下项目采购单", ("项目采购单",)),
        ("帮我找一下设计与验证报告", ("设计报告", "验证报告")),
        ("请找一下采购、运输和验收记录", ("采购记录", "运输记录", "验收记录")),
        ("XY21 美国 IND 的采购协议帮我找一份。", ("采购协议",)),
        ("验收记录能找到吗？", ("验收记录",)),
        ("XY21 的登记页能帮我翻出来吗？", ("登记页",)),
        ("差旅申请单能给我一份吗？", ("差旅申请单",)),
        ("XY21 的差旅申请单的原件能找到吗？", ("差旅申请单",)),
        ("XY21 的验收记录帮我找找。", ("验收记录",)),
        ("XY21 的原件能帮忙找到吗？", ()),
        ("美国 IND 哪份报告的哪一页提到了退货期限？", ("退货期限",)),
        ("质量手册里面哪里写了验收标准？", ("验收标准",)),
        ("验收时间在哪份记录的哪一页能看到？", ("验收时间",)),
        ("签收日期在送货单哪里？", ("签收日期",)),
        ("运输条件在验收报告哪一页？", ("运输条件",)),
        ("在哪页能看到付款日期？", ("付款日期",)),
        ("送货单第几页提到设备数量？", ("设备数量",)),
        ("XY21（美国IND）的来函在哪？", ("来函",)),
        ("有“Abc 规则”和《差旅制度》吗？", ("Abc 规则", "差旅制度")),
        (
            '"采购清单"、《采购清单》、“质量协议”、「设备台账」、‘借用记录’',
            ("采购清单", "质量协议", "设备台账"),
        ),
    ],
)
def test_specific_phrases_in_question_order(question, terms):
    assert question_terms(question) == terms


def test_quoted_title_preserves_its_identifier_when_locating_a_topic():
    request = parse_question("XY21 美国 IND 在《ISO9001 规范》哪一页写了验收标准？")
    assert request.page and request.scope.codes == ("XY21",)
    assert request.title == "ISO9001 规范"
    assert request.terms == ("验收标准",)


@pytest.mark.parametrize(
    "query",
    [
        "差旅报销规定",
        "XY21 美国 IND 质量协议",
        "XY21 项目的‘文件’在哪？",
        "帮我找一下资料",
        "搜一下 XY21 美国 IND 的相关文件",
        "怎么样？",
        "怎么处理差旅报销规定？",
        "哪一页提到的？",
        "这份协议一共几页？",
        "没有找到验收记录怎么办？",
        "应该用哪版？",
        "部门/XY21/质量协议在哪？",
        r"部门\XY21\差旅规定在哪？",
        "部门::帮我找‘质量协议’",
    ],
)
def test_literal_paths_and_unspecified_requests_do_not_expand(query):
    assert question_terms(query) == ()


def test_identifiers_do_not_merge_across_spaces_or_include_versions():
    assert QuestionScope.parse("帮我查 xy21 美国 IND 和 ＸＹ２１ 的 V3.1 质量协议").codes == (
        "XY21",
    )
    assert QuestionScope.parse("差旅规定 V3 版在哪里？").codes == ()
    assert QuestionScope.parse("AB345D 与 XY21").codes == ("AB345D", "XY21")
    assert QuestionScope.parse("帮我找 XY21 美国 IND 的《ICH E6 指南》").codes == ("XY21",)


def test_exact_project_and_stage_keep_all_confirmed_prefixes():
    current = "部门/active/AB345D(中国BLA)"
    old = "历史/ab345d（中国 BLA）"
    separate = "部门/子部门/AB345D/中国/BLA"
    directories = iter(
        [
            current + "/表格",
            current,
            current,
            old,
            separate,
            separate + "/附件",
            "部门/子部门/AB345D",
            "部门/子部门/AB345D/中国",
            "部门/子部门/AB345D/中国/IND",
            "active/AB345(中国BLA)",
            "active/XAB345D(中国BLA)",
            "active/AB345DE(中国BLA)",
            "active/AB345D(美国BLA)",
            "active/AB345D(中国BLANK)",
            "active/AB345D(中国IND)",
            "../AB345D(中国BLA)",
            "active/AB345D和XY21(中国BLA)",
        ]
    )
    assert QuestionScope.parse("找一下 AB345D 中国 BLA 的申请表").directories(directories) == [
        current,
        old,
        separate,
    ]


def test_only_explicit_scope_constraints_apply():
    paths = ["active/XY21(中国IND)", "active/XY21(美国IND)", "active/XY21(中国NDA)"]
    assert QuestionScope.parse("XY21 的来函在哪？").directories(paths) == paths
    assert QuestionScope.parse("xy21 ind 的来函在哪？").directories(paths) == paths[:2]
    assert QuestionScope.parse("XY21 美国 IND 的来函在哪？").directories(paths) == paths[1:2]
    assert QuestionScope.parse("XY21 日本 IND 的来函在哪？").directories(paths) == []
    assert QuestionScope.parse("XY21 与 XY22 的来函在哪？").directories(paths) == []
    assert QuestionScope.parse("美国 IND 的来函在哪？").directories(paths) == paths[1:2]
    assert QuestionScope.parse("帮我找《ISO9001 说明》").directories(paths) == []
    assert QuestionScope.parse("找一下 XY21 的来函").directories(["部门/ＸＹ２１"]) == [
        "部门/ＸＹ２１"
    ]
