"""Synthetic private catalogue questions, with no model or stored data."""

import pytest

from library.share_index.question import QuestionScope, question_terms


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
        ("能帮我找一下供应商台账的原件吗？", ("供应商台账",)),
        ("帮我找差旅报销规定（修订版）", ("差旅报销规定（修订版）",)),
        ("哪里能找到员工手册？", ("员工手册",)),
        ("请查一下项目采购单", ("项目采购单",)),
        ("帮我找一下设计与验证报告", ("设计报告", "验证报告")),
        ("请找一下采购、运输和验收记录", ("采购记录", "运输记录", "验收记录")),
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
