"""Path-only regression cases for the private catalogue search entry point."""

import pytest

from library.share_index.catalogue import CatalogueStore
from library.share_index.path_hints import title_rank


@pytest.fixture
def catalogue(tmp_path):
    store = CatalogueStore(tmp_path, "demo")
    with store._transaction() as db:
        db.execute("UPDATE binding SET published='live'")
        db.execute("INSERT INTO saved_grant VALUES(1,?,'active',?)", (b"fixture", 123))
    return store


def add_files(store, paths):
    with store._transaction() as db:
        db.executemany("INSERT INTO items VALUES('live',?,0,12,1)", ((p,) for p in paths))


def paths(store, question):
    return [hit["path"] for hit in store.search(question)]


@pytest.mark.parametrize("term", ["报销制度", "报销", "Sop"])
def test_title_before_limit_retains_literal_order(catalogue, term):
    base = "总部/制度与流程/费用管理/员工服务/"
    target = base + term.upper() + ".docx"
    revision = base + term + "_Ｖ２.１_20261201.pdf"
    prefix = "简/" + term + "补充.pdf"
    distractors = [f"旧/旧{term}{i:02}.pdf" for i in range(30)]
    add_files(catalogue, [*distractors, target, revision, prefix])
    literal = paths(catalogue, term)
    assert len(literal) == 25 and target not in literal
    result = paths(catalogue, f"查找{term}")
    assert len(result) == 25
    assert result[:3] == [target, revision, prefix]
    assert paths(catalogue, f"查找《{term}》") == result
    assert paths(catalogue, term) == literal
    assert catalogue.search(target) == [dict(id=target, path=target, excerpt="12 B")]


def test_directory_and_name_conflicts_and_live_rename(catalogue):
    root = "业务/Ｑ２１８/中国/IND"
    query = "帮我找 Q218 中国 IND 的《采购协议》"
    target = root + "/综合管理/采购协议.docx"
    other = "业务/Q218B/中国/IND/采购协议.docx"
    prefix = root + "/采购协议归档.pdf"
    folder_hit = root + "/采购协议/a.jpg"
    add_files(catalogue, [target, other, prefix, folder_hit, root + "/NDA/采购协议.pdf"])
    with catalogue._transaction() as db:
        db.execute("INSERT INTO items VALUES('live',?,1,0,1)", (root,))
    assert paths(catalogue, query) == [target, prefix, folder_hit]
    with catalogue._transaction() as db:
        db.execute("UPDATE items SET path=? WHERE path=?", (root + "/说明.docx", target))
    assert paths(catalogue, query) == [prefix, folder_hit]
    assert paths(catalogue, "查找说明") == [root + "/说明.docx"]


def test_version_and_date_hints_preserve_qualifiers_and_competing_markers():
    def rank(suffix):
        return title_rank(f"部门/通知{suffix}.pdf", "通知")

    assert rank("") > rank("第２版") == rank("-v2.1-2024-02-29")
    assert rank("（20241230）") > rank("20250229")
    assert rank("-V2-V3") == rank("-V2草稿") == rank("-V2-20240101-20241230")
    assert rank("_V2") > rank("_V2-final") > title_rank("部门/旧通知.pdf", "通知")
