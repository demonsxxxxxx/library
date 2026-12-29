"""Regression tests for empty private searches and constrained directory hints."""

import pytest
from test_share_body import Session, configure_pdf_search, publish, run
from test_share_body import store as fixture

store = fixture


def _folders(store, folders):
    with store._transaction() as db:
        db.executemany("INSERT INTO items VALUES('one',?,1,0,1)", [(p,) for p in folders])


def test_alias_respects_scope_before_limit_and_keeps_exact_results(store):
    scope = "active/XY21 美国 IND"
    target = scope + "/data/签署/质量协议.pdf"
    other = "active/XY21B 美国 IND"
    folders = [scope, other, "active/XY21 中国 IND", "active/XY21 美国 NDA"]
    distractors = [f"{other}/data/{i}质量协议.pdf" for i in range(30)]
    distractors.extend(f"{f}/data/质量协议.pdf" for f in folders[2:] + [scope + "/XY22"])
    publish(store, dict.fromkeys([target, *distractors], (b"x", 1)))
    _folders(store, folders)
    query = "XY21 美国 IND 有双方约定质量责任的那份文件吗？"
    assert store.search(query) == [dict(path=target, id=target, excerpt="1 B")]
    assert store.search("XY21 美国 IND 的质量保证协议去哪找？")[0]["path"] == target
    assert not store.search(query.replace("XY21", "ZZ99"))
    direct = scope + "/data/质量保证协议.pdf"
    publish(store, {direct: (b"xx", 2)})
    assert [h["path"] for h in store.search("帮我找 XY21 美国 IND 的质量保证协议")] == [direct]
    store.pause_grant()
    assert not store.search(query)


def test_examples_keep_separate_projects_before_limit(store):
    paths = [f"active/XY21/data/{i:02}营业执照.pdf" for i in range(32)]
    paths += [f"公司/项目/{code}/资料/营业执照.pdf" for code in ("Q222", "Q223")]
    paths.append("公司/XY22/XY23/营业执照.pdf")
    publish(store, dict.fromkeys(paths, (b"x", 1)))
    hits = store.search("给我找三个不同项目的工商执照。")
    assert {h["path"] for h in hits} == {paths[0], paths[-3], paths[-2]}
    assert store.search("哪些不同的项目有营业执照？举三个例子。") == hits


def test_direction_and_roles_for_related_documents(store):
    target = "部门/补充资料通知书.pdf"
    files = [target, "部门/补充资料通知书回复.pdf", "部门/补充资料通知书模板.pdf"]
    publish(store, dict.fromkeys(files, (b"x", 1)))
    assert [h["path"] for h in store.search("补件通知在哪？")] == [target]
    assert not store.search("补件回复在哪？")


def test_fallback_only_after_direct_miss_and_never_across_a_second_title(store):
    files = ["会议纪要和培训记录", "会议纪要草稿", "会议纪要清单", "会议纪要模板"]
    publish(store, {f"部门/{name}.pdf": (b"x", 1) for name in files})
    assert store.search("会议记录去哪里看？") == []


async def test_inherited_directory_requires_current_body_confirmation(store, monkeypatch):
    configure_pdf_search(store, monkeypatch)
    folder = "active/XY21/data/02-会议纪要"
    target = folder + "/一月.pdf"
    files = {
        target: "[Page 1]\n本次会议纪要".encode(),
        folder + "/附件.pdf": b"[Page 1]\nphoto",
        folder + "/其他/摘要.pdf": "[Page 1]\n会议纪要".encode(),
        "active/XY22/data/会议纪要.pdf": b"[Page 1]\ncover",
    }
    publish(store, {p: (v, 1) for p, v in files.items()})
    _folders(store, ["active/XY21"])
    await run(store, Session(files))
    query = "XY21 的会议记录去哪里看？"
    assert [h["path"] for h in store.search(query)] == [target]
    with store._transaction() as db:
        db.execute("UPDATE items SET modified='2' WHERE path=?", (target,))
    assert not store.search(query)


@pytest.mark.parametrize(
    "query",
    [
        "XY21 美国的会议记录去哪找？",
        "中国的会议记录去哪找？",
        "会议记录的最新版本放哪？",
        "会议记录在哪页？",
        "会议记录和工商执照去哪里看？",
        "会议记录 V2 在哪？",
        "已批准的会议记录在哪里？",
        "2025年的会议记录在哪里？",
        "谁签了会议记录？",
        "怎么填写会议记录？",
        "会议记录",
        "XY21/会议记录",
        "::会议记录",
        "会议记录不要给我找会议纪要",
        "补充材料回复在哪里？",
        "新员工的会议记录去哪找？",
        *(
            f"找{title}"
            for title in (
                "《会议记录》",
                "「会议记录」",
                "“会议记录”",
                "‘会议记录’",
                '"会议记录"',
                "'会议记录'",
            )
        ),
    ],
)
def test_no_broadening_of_unrelated_or_constrained_queries(store, query):
    files = ["会议纪要", "营业执照", "补充资料通知书"]
    publish(store, {f"active/XY21/data/{name}.pdf": (b"x", 1) for name in files})
    _folders(store, ["active/XY21"])
    assert not store.search(query)
