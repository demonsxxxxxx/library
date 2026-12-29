"""Scoped private reads: policy, publication, resumption and grant fencing."""

import asyncio
import time
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace

import pytest
from docx import Document
from pypdf import PdfWriter

from library.share_index.body import BodyQueue, Plan
from library.share_index.catalogue import CatalogueStore
from library.share_index.connector import BodyScope, CatalogueSession, ConnectorError
from library.share_index.service import ShareIndexer

SCOPE = BodyScope("active", ("data", "deliverables"))
A = "active/Alpha/data/a.docx"
B = "active/Beta/deliverables/b.docx"


def word():
    file = BytesIO()
    doc = Document()
    doc.add_paragraph("合成行政字段 测试正文")
    doc.save(file)
    return file.getvalue()


def pdf(encrypted=False):
    out = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    if encrypted:
        writer.encrypt("test")
    writer.write(out)
    return out.getvalue()


def publish(store, rows, gen="one"):
    with store._transaction() as db:
        db.executemany(
            "INSERT INTO items VALUES(?,?,0,?,?)",
            ((gen, p, len(data), stamp) for p, (data, stamp) in rows.items()),
        )
        db.execute("UPDATE binding SET published=?", (gen,))
        db.execute("UPDATE state SET phase='succeeded'")


@pytest.fixture
def store(tmp_path):
    result = CatalogueStore(tmp_path, "scope")
    with result._transaction() as db:
        db.execute(
            "INSERT INTO saved_grant VALUES(1,?,'active',?)", (b"fixture", time.time() + 600)
        )
    result.bodies = BodyQueue(result, Plan(SCOPE, "Alpha"))
    return result


class Session(CatalogueSession):
    def __init__(self, data, end=None):
        self.data = data
        self.end = end
        self.paths = []

    async def read_selected(self, path, size, modified):
        self.paths.append(path)
        return self.data.get(path)

    async def finish(self):
        if self.end:
            self.end()


async def run(store, session):
    result = await store.bodies.collect(session, store.bodies.batch(), time.monotonic() + 30, False)
    store.bodies.publish(result)


@pytest.mark.parametrize(
    "path",
    [
        "active/Alpha2/data/a.pdf",
        "active/Alpha/admin/a.pdf",
        "closed/Alpha/data/a.pdf",
        "active/Alpha/data/../a.pdf",
        "active/Alpha/data/历史/a.docx",
        "active/Alpha/data/~$draft.docx",
        "active/Alpha/data/other.xls",
        "active/Alpha/data/a.pdf:stream",
        "active/Alpha/data/备份稿.pdf",
    ],
)
def test_exact_scope(path):
    plan = Plan(SCOPE, "Alpha")
    assert not plan.accepts(path, 1)
    assert not plan.accepts(A, 0)
    assert not plan.accepts(A, 16 * 1024**2 + 1)
    assert plan.accepts(A, 1)


async def test_live_policy_and_generation_change(store):
    data = word()
    publish(store, {A: (data, 3), B: (data, 3)})
    pilot = Session({A: data, B: data})
    await run(store, pilot)
    assert pilot.paths == [A]
    assert store.search("合成行政字段") == [dict(id=A, path=A, excerpt="正文匹配")]
    assert store.document(A) is None
    store.bodies = BodyQueue(store, Plan(SCOPE))
    assert not store.search("合成行政字段")
    full = Session({B: data})
    await run(store, full)
    assert full.paths == [B]
    assert store.bodies.status()["reused"] == 1
    assert store.bodies.status()["counts"] == {"ready": 2}
    assert len(store.search("合成行政字段")) == 2
    assert store.search("beta/ :: 合成行政字段") == [dict(id=B, path=B, excerpt="正文匹配")]
    assert not store.search("other :: 合成行政字段")
    assert not store.search('Alpha :: " OR *')
    publish(store, {B: (data, 4)}, "two")
    assert not store.search("合成行政字段")
    await run(store, Session({}))
    assert store.bodies.status()["counts"] == {"unavailable": 1}
    assert not store.search("合成行政字段")
    publish(store, {B: (data, 4)}, "three")
    await run(store, Session({B: data}))
    assert len(store.search("合成行政字段")) == 1
    store.pause_grant()
    assert not store.search("合成行政字段")
    store.clear()
    assert not store.bodies.status()["counts"]
    with store._transaction() as db:
        assert db.execute("SELECT count(*) FROM documents").fetchone()[0] == 0


def configure_pdf_search(store, monkeypatch):
    async def parse(path, data, **kwargs):
        return data.decode()

    monkeypatch.setattr("library.share_index.body.extract", parse)
    monkeypatch.setenv("LIBRARY_PRIVATE_OCR_QUEUE", "1")
    store.bodies = BodyQueue(store, Plan(SCOPE))


@pytest.mark.parametrize(("query", "body_count"), [("验收编号", 2), ("SPEC", 12)])
async def test_search_merges_full_path_window(store, monkeypatch, query, body_count):
    configure_pdf_search(store, monkeypatch)
    paths = [f"active/Alpha/data/{i}-{query.lower()}.pdf" for i in range(26)]
    body_only = [f"active/Alpha/data/证据-{i:02}.pdf" for i in range(body_count)]
    files = dict.fromkeys(paths, b"[Page 1]\ncover")
    data = f"[Page 1]\ncover\n[Page 2]\n{query} private text".encode().ljust(1234)
    files.update(dict.fromkeys([paths[0], paths[16], *body_only], data))
    publish(store, {path: (value, 1) for path, value in files.items()})
    await run(store, Session(files))

    hits = store.search(query)
    # The path ranked 17th is also a top text match. Count it only once.
    expected = paths[:15] + [paths[16]] + body_only + [paths[15]] + paths[17:]
    assert [hit["path"] for hit in hits] == expected[:25]
    page = "正文匹配 · 第 2 页"
    for hit in hits:
        if hit["path"] in (paths[0], paths[16]):
            assert "1,234 B" in hit["excerpt"] and page in hit["excerpt"]
            assert "private text" not in hit["excerpt"]
    assert hits[16] == dict(id=body_only[0], path=body_only[0], excerpt=page)
    assert store.search(f"{paths[0]} :: {query}") == [dict(id=paths[0], path=paths[0], excerpt=page)]

    path_hits = [dict(id=p, path=p, excerpt=f"{len(files[p]):,} B") for p in paths[:25]]
    assert store.search(paths[0]) == path_hits[:1]
    assert store.search(query[:2]) == path_hits
    assert not store.search(f":: {query[:2]}")
    store.pause_grant()
    assert store.search(query) == path_hits


async def test_question_scopes_paths_and_bodies_before_limit(store, monkeypatch):
    configure_pdf_search(store, monkeypatch)
    question = "我要写 AB345D 中国 BLA，研制和生产情况信息表应该用哪版？"
    project = "active/AB345D（中国BLA）"
    others = ("active/AB345DX（中国BLA）", "active/AB345D（中国IND）")
    named = f"{project}/data/生产情况信息表.pdf"
    body = f"{project}/data/附件.pdf"
    text = "[Page 1]\ncover\n[Page 2]\n研制情况信息表".encode()
    # These shorter paths also sort first among identical full-text matches.
    files = {f"active/A/data/{i:02}-生产情况信息表.pdf": text for i in range(25)}
    files.update({f"{other}/data/生产情况信息表.pdf": text for other in others})
    files[named] = b"[Page 1]\ncover"
    files[body] = text
    publish(store, {path: (value, 1) for path, value in files.items()})
    with store._transaction() as db:
        db.executemany(
            "INSERT INTO items VALUES('one',?,1,0,1)",
            ((path,) for path in ("active/A", project, *others)),
        )
    await run(store, Session(files))

    path_hit = dict(id=named, path=named, excerpt=f"{len(files[named])} B")
    body_hit = dict(id=body, path=body, excerpt="正文匹配 · 第 2 页")
    hits = store.search(question)
    assert len(hits) == 2
    assert path_hit in hits
    assert body_hit in hits
    assert not store.search(question.replace("BLA", "NDA"))
    assert store.search(f"{project} :: 研制情况信息表") == [body_hit]
    assert not store.search(f"{project} :: {question}")
    store.pause_grant()
    assert store.search(question) == [path_hit]


async def test_question_ignores_verbatim_echo_outside_requested_project(store, monkeypatch):
    configure_pdf_search(store, monkeypatch)
    request = "帮我找 XY21 美国 IND 的采购和验收协议"
    root = "active/XY21 美国 IND"
    wrong = "active/XY22 美国 IND/data/纪要.pdf"
    contracts = [f"{root}/data/{name}协议.pdf" for name in ("采购", "验收")]
    files = dict.fromkeys(contracts, b"[Page 1]\ncover")
    files[wrong] = f"[Page 1]\n{request}".encode()
    publish(store, {p: (data, 1) for p, data in files.items()})
    with store._transaction() as db:
        db.execute("INSERT INTO items VALUES('one',?,1,0,1)", (root,))
    await run(store, Session(files))
    assert [h["path"] for h in store.search(request)] == contracts
    assert [h["path"] for h in store.search("::" + request)] == [wrong]


@pytest.mark.parametrize("question", ["帮我找 XY22 的文件", "帮我找 XY21 和 XY22 的文件"])
async def test_project_request_without_subject_ignores_verbatim_echo(store, monkeypatch, question):
    configure_pdf_search(store, monkeypatch)
    wrong = "active/XY23/data/纪要.pdf"
    data = f"[Page 1]\n{question}".encode()
    publish(store, {wrong: (data, 1)})
    with store._transaction() as db:
        db.executemany(
            "INSERT INTO items VALUES('one',?,1,0,1)", [("active/XY21",), ("active/XY22",)]
        )
    await run(store, Session({wrong: data}))
    assert store.search(question) == []
    assert [hit["path"] for hit in store.search("::" + question)] == [wrong]


@pytest.mark.parametrize("title", ["《质量手册》", "质量手册"])
async def test_page_question_uses_named_document_and_only_the_topic_page(store, monkeypatch, title):
    configure_pdf_search(store, monkeypatch)
    root = "active/Alpha/data"
    files = {f"{root}/{i:02}.pdf": "[Page 1]\n验收标准".encode() for i in range(25)}
    target = f"{root}/质量手册.pdf"
    files[target] = "[Page 1]\n质量手册\n[Page 7]\n验收标准".encode()
    publish(store, {p: (data, 1) for p, data in files.items()})
    await run(store, Session(files))

    hits = store.search(f"{title}哪一页提到了验收标准？")
    assert hits[0]["path"] == target
    assert hits[0]["excerpt"].endswith("正文匹配 · 第 7 页")
    assert store.search(f"{target} :: 验收标准") == [
        dict(id=target, path=target, excerpt="正文匹配 · 第 7 页")
    ]


async def test_page_question_prioritizes_physical_page_over_title_window(store, monkeypatch):
    configure_pdf_search(store, monkeypatch)
    root = "active/XY21/data"
    files = {f"{root}/验收标准-{i}.pdf": b"[Page 1]\ncover" for i in range(26)}
    target = f"{root}/附件.pdf"
    files[target] = "[Page 1]\ncover\n[Page 4]\n验收标准".encode()
    publish(store, {p: (data, 1) for p, data in files.items()})
    with store._transaction() as db:
        db.execute("INSERT INTO items VALUES('one','active/XY21',1,0,1)")
    await run(store, Session(files))
    request = "XY21 的哪一页提到了验收标准？"
    assert store.search(request)[0] == dict(id=target, path=target, excerpt="正文匹配 · 第 4 页")
    assert store.search("验收标准")[0]["path"] != target
    store.pause_grant()
    assert all("正文匹配" not in hit["excerpt"] for hit in store.search(request))


def test_scoped_question_prefers_matching_filename_over_short_parent_hits(store):
    root = "active/XY21"
    paths = [f"{root}/data/设备交接/{n:02}.pdf" for n in range(26)]
    target = f"{root}/data/设备交接/入库登记与设备交接确认单.pdf"
    publish(store, dict.fromkeys([*paths, target], (b"cover", 1)))
    with store._transaction() as db:
        db.execute("INSERT INTO items VALUES('one',?,1,0,1)", (root,))
    hits = store.search("XY21 的设备交接材料帮我找找。")
    assert len(hits) == 25
    assert hits[0]["path"] == target
    assert [h["path"] for h in store.search("设备交接")] == paths[:25]


def test_scoped_lookup_relaxes_generic_suffix_only_after_miss(store):
    root = "active/XY21"
    paths = [f"{root}/data/{name}.pdf" for name in ("验收记录", "采购申请材料", "采购申请单", "原料")]
    publish(store, dict.fromkeys(paths, (b"cover", 1)))
    with store._transaction() as db:
        db.execute("INSERT INTO items VALUES('one',?,1,0,1)", (root,))
    assert [h["path"] for h in store.search("XY21 的验收记录材料在哪？")] == paths[:1]
    assert [h["path"] for h in store.search("XY21 的采购申请材料在哪？")] == paths[1:2]
    assert not store.search("XY21 的原料材料在哪？")
    assert not store.search("XY21 的《验收记录材料》在哪？")
    assert not store.search("验收记录材料")


async def test_question_excludes_nested_conflicts_before_both_limits(store, monkeypatch):
    configure_pdf_search(store, monkeypatch)
    project = "active/XY21（美国IND）_%"
    other = "active/XY21（中国IND）"
    inside = f"{project}/data"
    path = f"{inside}/有效范围内的质量协议.pdf"
    body = f"{inside}/附件.pdf"
    text = "[Page 1]\n质量协议".encode()
    files = {f"{inside}/XY22/{i:02}质量协议.pdf": text for i in range(25)}
    files[f"{inside}/中国NDA/质量协议.pdf"] = text
    files[f"{other}/data/质量协议.pdf"] = text
    files[path] = b"[Page 1]\ncover"
    files[body] = text
    publish(store, {p: (data, 1) for p, data in files.items()})
    with store._transaction() as db:
        db.executemany("INSERT INTO items VALUES('one',?,1,0,1)", [(project,), (other,)])
    await run(store, Session(files))
    hits = store.search("帮我找 XY21 美国 IND 阶段的《质量协议》")
    assert {hit["path"] for hit in hits} == {path, body}
    assert all(other not in hit["path"] for hit in store.search("帮我找美国 IND 的《质量协议》"))


async def test_version_question_balances_title_and_body_matches_across_terms(store, monkeypatch):
    configure_pdf_search(store, monkeypatch)
    root = "active/Alpha/data"
    files = {}
    newest = []
    for term in ("采购协议", "验收协议"):
        text = f"[Page 1]\n{term}".encode()
        files[f"{root}/{term}.pdf"] = (b"[Page 1]\ncover", 11)
        files[f"{root}/{term}-x.pdf"] = (text, 9)
        named = f"{root}/{term}-y.pdf"
        newest.append(named)
        files[named] = (text, 10)
    combined = f"{root}/说明.pdf"
    files[combined] = ("[Page 1]\n采购协议\n[Page 2]\n验收协议".encode(), 2)
    publish(store, files)
    await run(store, Session({p: data for p, (data, _) in files.items()}))
    hits = store.search("采购和验收协议应该用哪版？")
    assert [h["path"] for h in hits[:2]] == newest
    assert [h["excerpt"] for h in hits if h["path"] == combined] == ["正文匹配 · 第 1、2 页"]
    assert len({h["path"] for h in hits}) == len(hits) == 7
    assert store.search("采购协议")[0]["path"] == f"{root}/采购协议.pdf"


async def test_exact_title_survives_body_and_name_fusion(store, monkeypatch):
    configure_pdf_search(store, monkeypatch)
    root = "active/Alpha/data"
    target = f"{root}/综合/采购协议.jpg"
    files = {f"{root}/{n:02}采购协议说明.pdf": "[Page 1]\n采购协议".encode() for n in range(25)}
    publish(store, {**{p: (data, 1) for p, data in files.items()}, target: (b"image", 1)})
    await run(store, Session(files))
    hits = store.search("帮我找《采购协议》")
    assert hits[0] == dict(id=target, path=target, excerpt="5 B")
    assert len(hits) == len({h["path"] for h in hits}) == 25
    assert all("正文匹配" in h["excerpt"] for h in hits[1:])
    assert store.search("采购协议应该用哪版？")[0]["path"] in files


async def test_question_uses_filename_of_body_hit_beyond_path_window(store, monkeypatch):
    configure_pdf_search(store, monkeypatch)
    root = "active/Alpha/data"
    files = {f"{root}/{i:02}验收协议.pdf": b"[Page 1]\ncover" for i in range(25)}
    long_name = f"{root}/供应商/设备移交验收协议.pdf"
    files[long_name] = "[Page 1]\n验收协议".encode()
    publish(store, {p: (data, 1) for p, data in files.items()})
    await run(store, Session(files))
    hits = store.search("帮我找一下验收协议")
    assert hits[0]["path"] == long_name
    assert hits[0]["excerpt"] == f"{len(files[long_name])} B · 正文匹配 · 第 1 页"
    assert len(hits) == 25


@pytest.mark.parametrize("body_only", [True, False])
async def test_question_reserves_a_turn_for_each_requested_subject(store, monkeypatch, body_only):
    configure_pdf_search(store, monkeypatch)
    root = "active/Alpha/data"
    files = {f"{root}/{i:02}采购协议.pdf": "[Page 1]\n采购协议".encode() for i in range(25)}
    second = f"{root}/附件.pdf" if body_only else f"{root}/验收协议.pdf"
    files[second] = "[Page 1]\n验收协议".encode() if body_only else b"[Page 1]\ncover"
    publish(store, {p: (data, 1) for p, data in files.items()})
    await run(store, Session(files))
    hits = store.search("采购和验收协议应该用哪版？")
    assert len(hits) == 25
    assert hits[1]["path"] == second


async def test_question_without_project_searches_globally_after_literal_miss(store, monkeypatch):
    configure_pdf_search(store, monkeypatch)
    policy = "公司制度/差旅报销规定.pdf"
    literal = "active/Alpha/data/搜索差旅报销规定.pdf"
    body = "active/Beta/data/财务手册.pdf"
    files = {policy: b"x", literal: b"[Page 1]\ncover", body: "[Page 1]\n差旅报销规定".encode()}
    publish(store, {path: (value, 1) for path, value in files.items()})
    await run(store, Session(files))

    hits = store.search("差旅报销规定在哪里？")
    assert {hit["path"] for hit in hits} == {policy, literal, body}
    assert [hit["path"] for hit in store.search("搜索差旅报销规定")] == [literal]


def test_body_search_probes_current_paths_after_fts(store):
    statements = []
    with store._transaction() as db:
        db.set_trace_callback(statements.append)
        store.bodies.match_ids(db, "交接编号")
        db.set_trace_callback(None)
        query = next(s for s in statements if "content_fts MATCH" in s)
        plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + query)]
    assert any("SEARCH i USING PRIMARY KEY" in step and "path=?" in step for step in plan), plan


async def test_skip_classification(store):
    files = {
        "active/Alpha/data/blank.pdf": pdf(),
        "active/Alpha/data/locked.pdf": pdf(True),
        A: b"invalid",
    }
    publish(store, {k: (v, 1) for k, v in files.items()})
    await run(store, Session(files))
    assert store.bodies.status()["counts"] == {"no_text": 1, "encrypted": 1, "parse": 1}
    assert store.bodies.batch() is None


@pytest.mark.parametrize("stop", ["unmount", "revoke"])
async def test_do_not_publish_after_missing_receipt_or_revocation(store, stop):
    def end():
        if stop == "unmount":
            raise ConnectorError("source_read")
        store.pause_grant(revoke=True)

    publish(store, {A: (b"x", 1)})
    with pytest.raises(ConnectorError):
        await run(store, Session({}, end))
    assert store.bodies.status()["counts"] == {"pending": 1}


@pytest.mark.parametrize("denied", [False, True])
async def test_schedule_preserves_due_or_blocks_on_denial(store, denied):
    data = word()
    publish(store, {A: (data, 3)})
    expected = store.grant_status()

    @asynccontextmanager
    async def connect(account, password):
        assert store.grant_status() == ("blocked", None)
        if denied:
            raise ConnectorError("authentication")
        yield Session({A: data})

    grant = SimpleNamespace(account="fixture", open=lambda _: "synthetic")
    index = ShareIndexer(
        store, SimpleNamespace(connect=connect), "test", grant=grant, check_memory=lambda: None
    )
    index.schedule()
    try:
        await asyncio.sleep(0)
        await asyncio.wait_for(index._job, 10)
        if denied:
            assert store.grant_status() == ("blocked", None)
            assert store.bodies.status()["error"] == "authentication"
        else:
            assert store.grant_status() == expected
            assert store.bodies.status()["counts"] == {"ready": 1}
            await index.pause()
            assert not store.search("合成行政字段")
    finally:
        await index.stop()


async def test_parallel_read_and_dedup(store, monkeypatch):
    files = {f"active/Alpha/data/{i}.docx": bytes([i // 2]) for i in range(20)}
    publish(store, {p: (data, 1) for p, data in files.items()})
    store.bodies = BodyQueue(store, Plan(SCOPE, "Alpha", 4))
    calls = []
    four = asyncio.Event()

    async def parse(path, data, **kwargs):
        calls.append(data)
        if len(calls) == 4:
            four.set()
        await asyncio.wait_for(four.wait(), 2)
        return "field label"

    monkeypatch.setattr("library.share_index.body.extract", parse)
    await run(store, Session(files))
    status = store.bodies.status()
    assert status["runtime"]["peak"] == 4 and status["runtime"]["active"] == 0
    assert status["counts"] == {"ready": 20} and status["reused"] == 10
    assert len(calls) == len(set(calls)) == 10
    assert len(store.search("field label")) == 20
    store.bodies = BodyQueue(store, Plan(SCOPE, "Alpha", 1))
    assert store.bodies.batch() is None


@pytest.mark.parametrize("cancel", [False, True])
async def test_scan_uses_released_session_while_parsing(store, monkeypatch, cancel):
    store.bodies = BodyQueue(store, Plan(SCOPE, "Alpha", 4))
    publish(store, {A: (b"x", 1)})
    assert store.bodies.batch()
    processing = asyncio.Event()
    resume = asyncio.Event()
    scanning = asyncio.Event()
    events = []

    async def parse(*_, **kwargs):
        processing.set()
        await resume.wait()
        return "field label"

    async def part(session, generation, run_id, deadline):
        if not events:
            await session.finish()
            return False
        assert events == ["released", "released"]
        await processing.wait()
        scanning.set()
        await resume.wait()
        with store._transaction() as db:
            db.execute("DELETE FROM queue")
            db.execute("INSERT INTO items VALUES(?,?,0,1,?)", (generation, A, "1"))
        await session.finish()
        return True

    @asynccontextmanager
    async def connect(account, password):
        assert store.grant_status() == ("blocked", None)
        yield Session({A: b"x"}, lambda: events.append("released"))

    monkeypatch.setattr("library.share_index.body.extract", parse)
    monkeypatch.setattr(store, "scan_part", part)
    grant = SimpleNamespace(account="fixture", open=lambda _: "synthetic")
    index = ShareIndexer(
        store, SimpleNamespace(connect=connect), "test", grant=grant, check_memory=lambda: None
    )
    index.sync_now()
    try:
        await asyncio.wait_for(scanning.wait(), 3)
        assert store.bodies.active == 1 and store.status()["phase"] == "scanning"
        if cancel:
            await index.pause(revoke=True)
            assert store.grant_status() == ("empty", None)
            assert store.bodies.status()["counts"] == {"pending": 1}
        else:
            resume.set()
            await asyncio.wait_for(index._job, 3)
            assert store.status()["phase"] == "succeeded"
            assert store.bodies.batch() is None
            assert store.bodies.during_scan == 1
            assert store.search("field label")
        assert store.bodies.active == 0
    finally:
        await index.stop()
