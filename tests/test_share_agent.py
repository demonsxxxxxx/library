"""Exercise the owner adapter against the private catalogue and MCP dispatcher."""

import io
import json
import sqlite3

import httpx
import pytest
from test_share_partitions import A, B, PLAN, populate
from test_share_partitions import store as fixture

from library.mcp_server import handle_message, run_stdio_server
from library.share_index.ocr_queue import initialize
from tools.share_agent import _session

store = fixture
QUESTION = "请问这次项目交付实际花费了多少钱？"
TEXT = (
    "前言" * 200
    + "\n交付记录\n部门 | 金额\n甲 | 15\n乙 | 18\n"
    + "续表" * 900
    + "交付记录\n丙 | 19"
)


@pytest.fixture
async def owner(store):
    await populate(store)
    with store._transaction() as db:
        initialize(db)
        db.execute("DELETE FROM body_content")
        db.execute(
            "INSERT INTO body_content(digest,parser,suffix,text) SELECT digest,parser,'.docx',? FROM body_job LIMIT 1",
            (TEXT,),
        )
    queries = []

    def dispatch(request):
        if request.method == "GET":
            assert request.url.path == "/v1/share-index"
            return httpx.Response(
                200, json={**store.status(), "sync": {"state": store.grant_status()[0]}}
            )
        assert request.method == "POST" and request.url.path == "/v1/share-index/search"
        query = json.loads(request.content)["query"]
        queries.append(query)
        return httpx.Response(200, json={"hits": store.search(query)})

    async with httpx.AsyncClient(
        base_url="http://fixture", transport=httpx.MockTransport(dispatch)
    ) as client:
        with _session(
            client, store.path, store.source, PLAN, lambda path, digest: digest == "same"
        ) as session:
            yield session, queries


def request(name, **arguments):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


async def call(session, name, **arguments):
    response = await handle_message(request(name, **arguments), session_tools=session)
    result = response["result"]
    value = json.loads(result["content"][0]["text"])
    assert result["isError"] == ("error" in value)
    return value


async def search(session, query=QUESTION):
    value = await call(session, "share_search", query=query, terms=["交付记录"])
    return [hit["id"] for hit in value["hits"]]


async def test_exclusive_tools_over_stdio(owner):
    session, _ = owner
    messages = [
        {"jsonrpc": "2.0", "id": 0, "method": "tools/list"},
        request("share_search", query=QUESTION, terms=["交付记录"]),
    ]
    stdin = io.StringIO("".join(json.dumps(m) + "\n" for m in messages))
    stdout = io.StringIO()
    assert await run_stdio_server(stdin=stdin, stdout=stdout, session_tools=session) == 0
    replies = {r["id"]: r["result"] for r in map(json.loads, stdout.getvalue().splitlines())}
    assert {tool["name"] for tool in replies[0]["tools"]} == {"share_search", "share_read"}
    assert len(json.loads(replies[1]["content"][0]["text"])["hits"]) == 2
    assert await call(session, "read_files", ids=[A]) == {"error": "unknown_tool"}


async def test_agent_retries_reads_table_and_checks_exact_quote(owner):
    session, queries = owner
    with pytest.raises(sqlite3.OperationalError, match="readonly"), session.db:
        session.db.execute("DELETE FROM items")
    assert not (await call(session, "share_search", query=QUESTION))["hits"]
    ids = await search(session)
    assert queries == [QUESTION, "::交付记录"] and len(ids) == 2
    result = await call(session, "share_read", ids=ids, term="交付记录")
    first, second = result["passages"]
    assert first["text"] == second["text"] == TEXT[first["start"] : first["end"]]
    assert "部门 | 金额\n甲 | 15\n乙 | 18" in first["text"]
    assert first["next_start"] == first["end"] < len(TEXT)
    for passage in (first, second):
        evidence = passage["evidence_id"]
        (proof,) = await session.verify([(evidence, "甲 | 15")])
        assert proof["path"] in (A, B) and proof["digest"] == "same"
        assert TEXT[proof["start"] : proof["end"]] == "甲 | 15"
        for bad in ("甲 | 18", "丙 | 19", "续表", ""):
            assert await session.verify([(evidence, "甲 | 15"), (evidence, bad)]) is None
    more = await call(
        session, "share_read", ids=ids[:1], start=first["next_match"], term="交付记录"
    )
    assert "丙 | 19" in more["passages"][0]["text"]
    absent = await call(session, "share_read", ids=ids[:1], term="缺少的字段")
    assert absent["passages"] == [{"id": ids[0], "status": "no_match"}]


async def test_related_title_requires_actual_read_and_verification(owner, store):
    session, queries = owner
    query = "P2 的会议记录去哪里看？"
    target = "active/P2/data/会议纪要.docx"
    with store._transaction() as db:
        db.execute("UPDATE items SET path=? WHERE path=?", (target, B))
        db.execute("UPDATE body_job SET path=? WHERE path=?", (target, B))
        db.execute("UPDATE body_content SET text=?", ("会议纪要\n部门 | 金额\n甲 | 15",))
    result = await call(session, "share_search", query=query)
    assert queries == [query] and not result["window_full"]
    (hit,) = result["hits"]
    assert hit["title"] == "会议纪要.docx" and hit["readable"]
    assert not session.evidence
    assert await session.verify([(hit["id"], "甲 | 15")]) is None
    read = await call(session, "share_read", ids=[hit["id"]], term="金额")
    evidence = read["passages"][0]["evidence_id"]
    (proof,) = await session.verify([(evidence, "甲 | 15")])
    assert proof["path"] == target
    store.pause_grant(revoke=True)
    assert await session.verify([(evidence, "甲 | 15")]) is None


async def test_respect_scope_and_reject_invalid_input(owner):
    session, queries = owner
    ids = await search(session, "查一下 P2 交付情况")
    assert len(ids) == 1 and session.candidates[ids[0]].path == B
    assert queries == ["P2::交付记录"]
    for args in (
        {"query": A},
        {"query": "P2::记录"},
        {"query": "P2 P3 交付"},
        {"query": QUESTION, "source": "x"},
        {"query": QUESTION, "terms": ["记录"]},
        {"query": QUESTION, "terms": ["abc::def"]},
    ):
        assert "error" in await call(session, "share_search", **args)
    assert len(queries) == 1
    for args in (
        {"ids": ids + [A]},
        {"ids": ids * 2},
        {"ids": ids, "start": True},
        {"ids": ids, "path": B},
        {"ids": ids, "start": -1},
    ):
        assert "error" in await call(session, "share_read", **args)
    assert not session.evidence


async def test_owner_policy_and_ids_are_conversation_local(owner, store):
    session, _ = owner
    ids = await search(session)
    with _session(session.client, store.path, store.source, PLAN, lambda p, d: p == B) as other:
        assert "error" in await call(other, "share_read", ids=ids)
        results = await call(
            other, "share_search", query="交付记录", terms=["交付记录", "部门 | 金额"]
        )
        hits = results["hits"]
        assert len(hits) == 2 and {hit["readable"] for hit in hits} == {False, True}
        assert "active/" not in str(results) and "甲 |" not in str(results)
        assert "error" in await call(other, "share_read", ids=[hit["id"] for hit in hits])
    assert not other.candidates and not other.evidence


@pytest.mark.parametrize(
    "edit",
    [
        "UPDATE saved_grant SET state='paused',due=NULL",
        "UPDATE saved_grant SET envelope=x'0011'",
        "UPDATE body_content SET text='changed'",
        "UPDATE items SET modified=2 WHERE directory=0",
        "UPDATE body_plan SET error='stale'",
    ],
)
async def test_recheck_on_read_and_delivery(owner, store, edit):
    session, _ = owner
    ids = await search(session)
    result = await call(session, "share_read", ids=ids, term="交付记录")
    evidence = result["passages"][0]["evidence_id"]
    with store._transaction() as db:
        db.execute(edit)
    assert await session.verify([(evidence, "甲 | 15")]) is None
    assert "error" in await call(session, "share_read", ids=ids)
    assert not session.evidence


async def test_pdf_and_ocr_are_locations_only(owner, store):
    session, _ = owner
    pdf = B.removesuffix("docx") + "pdf"
    with store._transaction() as db:
        db.execute("INSERT INTO body_ocr(digest,parser) SELECT digest,parser FROM body_job LIMIT 1")
        db.execute("UPDATE items SET path=? WHERE path=?", (pdf, B))
        db.execute("UPDATE body_job SET path=?,digest='pdf' WHERE path=?", (pdf, B))
        db.execute(
            "INSERT INTO body_content(digest,parser,suffix,text) SELECT 'pdf',parser,'.pdf',? FROM body_job LIMIT 1",
            (TEXT,),
        )
    hits = (await call(session, "share_search", query="交付记录"))["hits"]
    assert len(hits) == 2 and not any(hit["readable"] for hit in hits)
    assert "error" in await call(session, "share_read", ids=[hit["id"] for hit in hits])


async def test_change_during_search_or_auth_failure_never_issues_passage(owner, store, monkeypatch):
    session, _ = owner
    post = session.client.post

    async def racing_post(*args, **kwargs):
        result = await post(*args, **kwargs)
        with store._transaction() as db:
            db.execute("UPDATE saved_grant SET envelope=x'0102'")
        return result

    monkeypatch.setattr(session.client, "post", racing_post)
    assert await call(session, "share_search", query="交付记录") == {"error": "source_changed"}
    assert not session.candidates
    monkeypatch.setattr(session.client, "post", post)
    ids = await search(session)

    async def denied(*args, **kwargs):
        return httpx.Response(401, request=httpx.Request("GET", "http://fixture/secret"))

    monkeypatch.setattr(session.client, "get", denied)
    assert await call(session, "share_read", ids=ids) == {"error": "unavailable"}
    assert not session.candidates and not session.evidence


async def test_authorization_change_in_second_document_blocks_entire_batch(owner):
    session, _ = owner
    ids = await search(session)
    passages = (await call(session, "share_read", ids=ids))["passages"]
    quotes = [(p["evidence_id"], "甲 | 15") for p in passages]
    assert len(await session.verify(quotes)) == 2
    session.allow_docx = lambda path, digest: path == session.candidates[ids[0]].path
    assert await session.verify(quotes) is None
    assert not session.evidence


async def test_unexpected_errors_omit_private_details(owner, monkeypatch):
    session, _ = owner

    async def failed(*args, **kwargs):
        raise RuntimeError("private detail " + A)

    monkeypatch.setattr(session.client, "post", failed)
    assert await call(session, "share_search", query=QUESTION) == {"error": "unavailable"}
