"""Issue 21 synthetic, same-path and ranking controls through owner MCP.

Diagnostic-only replay is for running the same fixture on the previous tree.
No real data, embeddings, hosted model or network requests are involved.
"""
import os
import time
from pathlib import PurePosixPath

import pytest

from test_share_agent import add_listing, call, owner, store  # noqa: F401
# Imported pytest fixtures intentionally share names with function parameters.
# ruff: noqa: F811
from test_share_partitions import B

MEASURE_ONLY = os.getenv("LIBRARY_ARCH_MEASURE_ONLY") == "1"


def _expect(condition):
    if not MEASURE_ONLY:
        assert condition


def _documents(session, store, rows):
    """Publish deterministic synthetic paths, distinct contents and parent rows."""
    add_listing(store, *[p for p, _ in rows])
    with store._transaction() as db:
        dirs = {str(parent) for path, _ in rows for parent in PurePosixPath(path).parents if str(parent) != "."}
        db.executemany("INSERT OR IGNORE INTO items SELECT published,?,1,0,'1' FROM binding", [(p,) for p in sorted(dirs)])
        for i, (path, text) in enumerate(rows):
            if text is None:
                continue
            suffix = PurePosixPath(path).suffix
            digest = "arch-" + str(i) + "-" + suffix
            db.execute("INSERT INTO body_content(digest,parser,suffix,text) SELECT ?,parser,?,? FROM body_job WHERE path=?",
                       (digest, suffix, text, B))
            db.execute("INSERT INTO body_job(path,size,modified,parser,status,digest) "
                       "SELECT ?,1234,'1700000000000000123',parser,'ready',? FROM body_job WHERE path=?",
                       (path, digest, B))
    session.allow_docx = lambda path, digest: digest.startswith("arch-")


async def _measure(session, queries, label, query, expected, **args):
    elapsed = []
    paths = []
    for _ in range(10):
        queries.clear()
        start = time.perf_counter_ns()
        result = await call(session, "share_search", query=query, **args)
        elapsed.append((time.perf_counter_ns() - start) / 1e6)
        paths = [h["relative_path"] for h in result.get("hits", [])]
    top3 = expected in paths[:3] if expected else not paths
    top5 = expected in paths[:5] if expected else not paths
    rank = paths.index(expected) + 1 if expected in paths else 0
    print(f"ARCH {label}: top3={int(top3)} top5={int(top5)} rank={rank} hits={len(paths)} "
          f"calls={len(queries)} p95_ms={sorted(elapsed)[-1]:.2f}")
    return paths, result


async def test_scope_and_format_same_path(owner, store):
    session, queries = owner
    wrong = [(f"active/P2/data/{i:02}验收通知.docx", "验收通知与合成事项") for i in range(27)]
    wrong += [(f"active/P20/data/{i:02}验收通知.pdf", "验收通知与合成事项") for i in range(27)]
    nested = "active/P9/data/P2/验收通知.pdf"
    wrong += [(nested, "验收通知与合成事项"), ("active/P9/data/验收通知.pdf", "验收通知与合成事项")]
    _documents(session, store, wrong)
    question = "帮我找 P2 的 PDF 版 验收通知"
    paths, _ = await _measure(session, queries, "same-path-no-match", question, None)
    _expect(not paths)
    # The nested label is present but does not establish project ownership.
    paths, _ = await _measure(session, queries, "nested-project-conflict", "帮我找 P2 的验收通知", wrong[0][0])
    print("ARCH nested-conflict-count:", sum("/P20/" in p or "/P9/" in p for p in paths))
    _expect(nested not in paths and all("/P20/" not in p and "/P9/" not in p for p in paths))
    target = "active/P2/data/很长的合成原件名称-验收通知.pdf"
    _documents(session, store, [(target, "[Page 1]\n验收通知与合成事项")])
    for label, q in (
        ("format-title", question),
        ("format-related", "P2 PDF 验收通知里有没有合成事项的说明吗？"),
    ):
        paths, _ = await _measure(session, queries, label, q, target)
        _expect(paths == [target])
    paths, _ = await _measure(session, queries, "format-body", question, target, terms=["验收通知"])
    _expect(paths == [target])
    direct = [h["path"] for h in store.search("P2 PDF::验收通知")]
    print("ARCH direct legacy body:", int(direct == [target]), len(direct))
    _expect(direct == [target])
    # Model's format argument confirms explicit user text, not an authority grant.
    if not MEASURE_ONLY:
        result = await call(session, "share_search", query=question, intent="file", file_type="pdf")
        assert [h["relative_path"] for h in result["hits"]] == [target]
        assert await call(session, "share_search", query=question, file_type="excel") == {"error": "invalid_query"}
        assert await call(session, "share_search", query="帮我找 P2 的验收通知", file_type="pdf") == {"error": "invalid_query"}
        assert await call(session, "share_search", query="帮我找 P2 的 PDF 和 Excel 验收通知") == {"error": "ambiguous_scope"}
        assert await call(session, "share_search", query="不要PDF的验收通知") == {"error": "ambiguous_scope"}
        # A literal term path still requires current authorization; no evidence created.
        assert not session.evidence


async def test_excel_location_is_not_sheet_evidence(owner, store):
    session, queries = owner
    target = "active/P2/data/验收通知.xlsx"
    _documents(session, store, [(target, None), ("active/P2/data/验收通知.docx", "验收通知正文")])
    paths, result = await _measure(session, queries, "excel-title", "帮我找 P2 的验收通知 Excel", target)
    _expect(paths == [target])
    if not MEASURE_ONLY:
        hit = result["hits"][0]
        assert hit["path_only"] and not hit["readable"]
        assert await call(session, "share_read", ids=[hit["id"]]) == {"error": "unavailable_candidate"}


@pytest.mark.parametrize("folder", ["XY42（中国IND）", "XY42/中国/IND"])
async def test_folder_lookup_filters_before_limit(owner, store, folder):
    session, _ = owner
    target = f"active/{folder}/data/项目清单.xlsx"
    wrong = [(f"active/XY42/美国/NDA/{i}.xlsx", None) for i in range(26)]
    _documents(session, store, [*wrong, (target, None), ("active/XY420（中国IND）/data/目录.xlsx", None)])
    query = "XY42 中国 IND 的项目资料在哪个目录？"
    result = await call(session, "share_search", query=query)
    assert [h["relative_path"] for h in result["hits"]] == [target]
    assert result["hits"][0]["path_only"]
    assert not session.candidates


@pytest.mark.parametrize("exclusion", ["PDF 除外", "不含 PDF", "ＰＤＦ格式以外", "不包括 PDF"])
async def test_excluded_format_never_becomes_a_positive_filter(owner, store, exclusion):
    session, queries = owner
    _documents(session, store, [(f"active/P2/data/营业执照.{ext}", "营业执照") for ext in ("pdf", "docx")])
    query = f"找一下 P2 营业执照，{exclusion}"
    for plan in ({}, {"terms": ["营业执照"]}, {"file_type": "pdf"}):
        assert await call(session, "share_search", query=query, **plan) == {"error": "ambiguous_scope"}
    assert not queries
    assert not store.search(query)


@pytest.mark.parametrize("name", ["PDF_质量手册.docx", "Word 使用说明.pdf", "Excel_模板.PPTX"])
async def test_format_word_in_literal_filename(owner, store, name):
    session, queries = owner
    target = f"active/P2/data/{name}"
    _documents(session, store, [(target, None), ("active/P2/data/质量手册.pdf", None)])
    assert [hit["path"] for hit in store.search(name)] == [target]
    result = await call(session, "share_search", query=name, rewrite_terms=["质量手册"])
    assert [hit["relative_path"] for hit in result["hits"]] == [target]
    assert queries == [name]


async def test_file_intent_preserves_notice_over_reply(owner, store):
    session, _ = owner
    original = "active/P2/data/关于资料补交通知书.pdf"
    reply = "active/P2/data/资料补交通知书回复.docx"
    _documents(session, store, [(original, None), (reply, "资料补交通知书回复")])
    result = await call(session, "share_search", query="找一下 P2 资料补交通知书", intent="file")
    assert [hit["relative_path"] for hit in result["hits"]] == [original, reply]
    assert result["hits"][0]["path_only"]


async def test_original_rank_survives_broad_correlated_rewrites(owner, store):
    session, queries = owner
    target = "active/P2/data/甲-正式说明.docx"
    distracting = [f"active/P2/data/乙-{i}.docx" for i in range(3)]
    _documents(session, store, [(target, "验收批准日期为十五日。")] +
               [(p, "提交资料期限。登记材料期限。" + str(i)) for i, p in enumerate(distracting)])
    q = "帮我找 P2 的验收批准日期"
    baseline, _ = await _measure(session, queries, "rank-original", q, target)
    _expect(baseline[:1] == [target])
    for label, variants in (("rank-one", ["提交资料期限"]),
                            ("rank-two", ["提交资料期限", "登记材料期限"])):
        paths, result = await _measure(session, queries, label, q, target, rewrite_terms=variants)
        _expect(paths[0] == target and len(queries) <= 3)
    if not MEASURE_ONLY:
        hit = result["hits"][0]
        read = await call(session, "share_read", ids=[hit["id"]], term="验收批准日期")
        evidence = read["passages"][0]["evidence_id"]
        assert await session.verify([(evidence, "验收批准日期为十五日。")])
        # The old candidate cannot become evidence after publication changes.
        with store._transaction() as db:
            db.execute("UPDATE body_job SET status='pending' WHERE path=?", (target,))
        assert not await session.verify([(evidence, "验收批准日期为十五日。")])


async def test_legacy_anchor_not_displaced_by_two_rewrites(owner, store):
    session, queries = owner
    target = "active/P2/data/正式交付.docx"
    _documents(session, store, [(target, "交付日期为五月十日。"),
                               ("active/P2/data/其他.docx", "每周办理时间和资料提交期限")])
    query = "P2 是在哪些日期交付的？"
    paths, _ = await _measure(session, queries, "legacy-anchor", query, target)
    _expect(target in paths[:3])
    paths, _ = await _measure(session, queries, "legacy-with-rewrites", query, target,
                              rewrite_terms=["每周办理时间", "资料提交期限"])
    print("ARCH anchor order:", queries)
    if not MEASURE_ONLY:
        assert target in paths[:3] and len(queries) <= 3
        assert any("交付日期" in q for q in queries[1:])
        assert "交付日期" in queries[1]


@pytest.mark.parametrize("query,term", [
    ("帮我找 P2 的 PDF 版 验收通知", "验收通知"),
    ("帮我找 P2 的验收通知 Excel", "验收通知"),
    ("帮我找 Word 格式的验收通知", "验收通知"),
    ("P2 PDF 验收通知", "验收通知"),
    ("帮我找《PDF 操作手册》", "PDF 操作手册"),
])
def test_format_not_part_of_business_phrase(query, term):
    from library.share_index.question import parse_question
    parsed = parse_question(query)
    _expect(parsed is not None and parsed.terms == (term,))


async def test_file_intent_prefers_named_location_without_treating_it_as_fact(owner, store):
    session, _ = owner
    named = "active/P2/data/验收通知.docx"
    evidence = "active/P2/data/另一份文件.docx"
    _documents(session, store, [(named, None), (evidence, "验收通知原文与批准日期")])
    if MEASURE_ONLY:
        return
    q = "帮我找 P2 的验收通知"
    found = await call(session, "share_search", query=q, intent="file")
    assert found["hits"][0]["relative_path"] == named
    assert found["hits"][0]["path_only"] and not found["hits"][0]["readable"]
    fact = await call(session, "share_search", query=q, intent="fact")
    assert fact["hits"][0]["relative_path"] == evidence and fact["hits"][0]["readable"]
