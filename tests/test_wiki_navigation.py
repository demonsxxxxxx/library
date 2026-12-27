"""Synthetic empty-query regressions for the owner-local, read-only navigation replay."""

import pytest

from tools.wiki_navigation import Navigation


@pytest.mark.parametrize(
    "phrase", ["找一下 AB12 美国 IND 采购合同", "AB12 美国 IND 哪份是外包采购合同？"]
)
def test_filter_before_truncation_and_require_full_scope(phrase):
    others = [f"库/AB123 美国 IND/外包采购合同{i}.pdf" for i in range(35)]
    target = "库/AB12 美国 IND/年度外包采购合同.docx"
    material = {
        **{path: str(i) for i, path in enumerate(others)},
        "库/AB12 美国 IND/NDA/采购合同.pdf": "z",
        "库/AB12 美国 IND/XY88/采购合同.pdf": "v",
        "库/AB12 中国 IND/采购合同.pdf": "g",
        target: "t",
    }
    nav = Navigation(material)
    assert nav.suggest(phrase) == [target]
    assert nav.suggest("AB12 美国 IND 和 NDA 找采购合同") == []
    assert nav.suggest("AB12 与 AB123 的采购合同是哪些？") == []
    assert nav.suggest("AB12 日本 IND 的采购合同可以发一份吗？") == []


def test_diversity_requires_a_separate_project_and_content():
    nav = Navigation(
        {
            "库/XY01/年度采购合同.pdf": "1",
            "库/XY01/季度采购合同.pdf": "2",
            "库/XY02/年度采购合同.pdf": "1",
            "库/XY03/年度采购合同.pdf": "3",
            "库/XY04/外包采购合同.pdf": "4",
        }
    )
    results = nav.suggest("能举三个不同项目的采购合同吗？")
    assert len(results) >= 3
    assert len({p.split("/")[1] for p in results[:3]}) == 3
    assert len({nav.documents[p] for p in results[:3]}) == 3


@pytest.mark.parametrize(
    "query",
    [
        "XY01::采购合同",
        "XY01/采购合同",
        "XY01 的项目资料在哪个目录？",
        "帮我找一下资料",
        "XY01 的文件哪一页讲到采购合同？",
        "XY01 的项目资料在哪？",
        "采购合同",
        "同意吗？",
    ],
)
def test_literal_vague_or_page_requests_keep_existing_semantics(query):
    nav = Navigation({"库/XY01/采购合同.pdf": "1", "库/XY01/项目资料.pdf": "2"})
    assert nav.suggest(query) == []


def test_topic_hints_require_two_independent_cues_and_an_in_scope_title():
    nav = Navigation(
        {
            "库/XY01/采购合同.pdf": "1",
            "库/XY02/采购合同.pdf": "2",
            "库/XY03/合同模板.pdf": "3",
        }
    )
    lexicon = {"采购合同": ["货物订购", "供货约定"]}
    assert nav.suggest("XY01 买货的订购手续和供货要求去哪找？", topics=lexicon) == [
        "库/XY01/采购合同.pdf"
    ]
    assert nav.suggest("XY03 买货的订购手续和供货要求去哪找？", topics=lexicon) == []
    assert nav.suggest("XY01 供货安排去哪找？", topics=lexicon) == []
    assert nav.suggest("XY01 供货安排去哪找？", topics={"采购合同": ["供货", "供货"]}) == []
    assert nav.suggest("XY01 供货怎么办理？", topics={"采购合同": ["供货怎么办理？"]}) == []


def test_topic_hints_do_not_guess_between_distinct_classes_or_change_literals():
    nav = Navigation({"库/XY01/采购合同.pdf": "1", "库/XY01/采购清单.pdf": "2"})
    topics = {name: ["订购流程", "供货手续"] for name in ("采购合同", "采购清单")}
    assert nav.suggest("XY01 订购，供货需办什么？", topics=topics) == []
    assert nav.suggest("XY01 的《订购流程》呢？", topics=topics) == []
    assert nav.suggest("XY01 的采购合同最新版本在哪里？", topics=topics) == []


def test_visible_headings_belong_to_one_source_and_duplicates_get_one_read_slot():
    docs = {"库/XY01/甲.pdf": 1, "库/XY01/乙.pdf": 1, "库/XY01/丙.pdf": 2}
    nav = Navigation(docs, {1: "本页为采购合同", 2: "验收办法", 3: "另一个来源的合同"})
    assert len(nav.suggest("XY01 采购合同在哪？")) == 1
    assert nav.suggest("XY01 找一下其他来源？") == []
