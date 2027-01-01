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
            assert request.url.params.get("view") == "authorization"
            return httpx.Response(
                200,
                json={
                    "catalogue": {"source_id": store.source},
                    "sync": {"state": store.grant_status()[0]},
                },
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
        {**request("share_search", query=QUESTION, rewrite_terms=["交付记录"]), "id": 2},
    ]
    stdin = io.StringIO("".join(json.dumps(m) + "\n" for m in messages))
    stdout = io.StringIO()
    assert await run_stdio_server(stdin=stdin, stdout=stdout, session_tools=session) == 0
    replies = {r["id"]: r["result"] for r in map(json.loads, stdout.getvalue().splitlines())}
    assert {tool["name"] for tool in replies[0]["tools"]} == {"share_search", "share_read"}
    assert len(json.loads(replies[1]["content"][0]["text"])["hits"]) == 2
    tool = next(t for t in replies[0]["tools"] if t["name"] == "share_search")
    assert tool["inputSchema"]["properties"]["rewrite_terms"]["maxItems"] == 2
    assert len(json.loads(replies[2]["content"][0]["text"])["hits"]) == 2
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


async def test_fact_followup_uses_original_scope_and_explicit_terms_win(owner):
    session, queries = owner
    question = "查一下 P2 三次交付记录的金额分别是多少？"
    result = await call(session, "share_search", query=question)
    assert [h["relative_path"] for h in result["hits"]] == [B]
    assert result["hits"][0]["hint"] == "正文匹配"
    assert queries == [question, "P2::交付记录"]
    assert (await call(session, "share_read", ids=[result["hits"][0]["id"]], term="金额"))[
        "passages"
    ][0]["evidence_id"]
    assert not (await call(session, "share_search", query=question, terms=["无关条款"]))["hits"]
    assert queries[-1] == "P2::无关条款" and len(queries) == 3


async def test_partial_overlap_needs_current_source_and_read_before_citation(owner, store):
    session, queries = owner
    query = "P2 的交付记录里，两个部门各自报了多少钱来着？"
    result = await call(session, "share_search", query=query)
    assert queries == [query]
    assert [h["relative_path"] for h in result["hits"]] == [B]
    hit = result["hits"][0]
    assert hit["hint"] == "相关词命中"
    assert not session.evidence
    read = await call(session, "share_read", ids=[hit["id"]], term="交付记录")
    evidence = read["passages"][0]["evidence_id"]
    assert await session.verify([(evidence, "甲 | 15")])
    with store._transaction() as db:
        db.execute("UPDATE body_job SET status='pending' WHERE path=?", (B,))
    assert not (await call(session, "share_search", query=query))["hits"]


async def test_related_recall_uses_both_published_readers_and_current_grant(owner, store):
    session, _ = owner
    query = "交付记录里还记了哪些开支呢？"
    with store._transaction() as db:
        db.execute("UPDATE body_job SET parser=4 WHERE path=?", (B,))
        db.execute(
            "INSERT INTO body_content(digest,parser,suffix,text) VALUES('same',4,'.docx',?)",
            ("旧版交付记录与开支",),
        )
    hits = (await call(session, "share_search", query=query))["hits"]
    assert {hit["relative_path"] for hit in hits} == {A, B}
    assert all(hit["readable"] and hit["hint"] == "相关词命中" for hit in hits)
    assert hits[0]["relative_path"] == B
    assert not store.search("P2 中国 IND 的交付记录还记了哪些开支呢？")
    store.pause_grant()
    assert not store.search(query)


@pytest.mark.parametrize(
    "query", ["P2::交付记录备案", "查一下 P2 《交付记录备案》", "P2 交付记录备案在哪一页？"]
)
async def test_partial_overlap_cannot_satisfy_exact_or_page_lookup(owner, store, query):
    assert not store.search(query)


@pytest.mark.parametrize("name", ["XY43申请表", "XY43检查表"])
async def test_ordinary_filename_with_code_preserves_literal_lookup(store, owner, name):
    path = "active/P2/data/" + name + ".docx"
    add_listing(store, path)
    assert [hit["path"] for hit in store.search(name)] == [path]


async def test_related_lookup_resets_directory_candidate_filter(owner, store, monkeypatch):
    session, _ = owner

    def narrow_to_rejected_titles(db, hint, scopes):
        db.create_function("in_question_scope", 1, lambda path: False)
        return []

    monkeypatch.setattr(store, "_related", narrow_to_rejected_titles)
    monkeypatch.setattr("library.share_index.catalogue.directory_hint", lambda *args: object())
    found = await call(session, "share_search", query="P2 的交付记录里，还有谁参加？")
    assert [hit["relative_path"] for hit in found["hits"]] == [B]


async def test_exact_body_hit_precedes_readable_partial_match(owner, store, monkeypatch):
    session, _ = owner
    pdf = "active/P2/data/金额.pdf"
    add_listing(store, pdf)
    with store._transaction() as db:
        db.execute(
            "INSERT INTO body_job(path,size,modified,parser,status,digest) "
            "SELECT ?,1234,'1700000000000000123',parser,'ready',digest FROM body_job WHERE path=?",
            (pdf, B),
        )
        db.execute(
            "INSERT INTO body_content(digest,parser,suffix,text) "
            "SELECT digest,parser,'.pdf','交付记录' FROM body_job WHERE path=?",
            (pdf,),
        )

    def lookup(q):
        if "::" in q:
            return [dict(path=pdf, excerpt="正文匹配")]
        return [dict(path=B, excerpt="相关词命中")]

    monkeypatch.setattr(store, "search", lookup)
    result = await call(session, "share_search", query="查一下 P2 三次交付记录的金额分别是多少？")
    assert [row["relative_path"] for row in result["hits"]] == [pdf, B]


async def test_fact_uses_remaining_budget_after_filtered_or_location_only_hits(owner, store):
    session, queries = owner
    question = "P2 交付记录的签收日期是哪天？"
    with store._transaction() as db:
        db.execute("UPDATE body_content SET text=text || ? WHERE digest='same'", ("\n" + question,))
        db.execute("UPDATE body_job SET status='pending' WHERE path=?", (B,))
    # A is outside P2, B is not current. No old transcript may survive the retry.
    assert not (await call(session, "share_search", query=question))["hits"]
    assert queries == [question, "P2::签收日期", "P2::交付记录"]
    with store._transaction() as db:
        db.execute("UPDATE body_job SET status='ready' WHERE path=?", (B,))
        db.execute("UPDATE body_content SET text=? WHERE digest='same'", (TEXT,))
    queries.clear()
    location = "active/P2/data/签收日期.pdf"
    add_listing(store, location)
    result = await call(session, "share_search", query=question)
    assert result["hits"][0]["relative_path"] == B
    assert result["hits"][0]["readable"]


async def test_fact_keeps_first_location_and_uses_second_readable_anchor(owner, store, monkeypatch):
    session, queries = owner
    folder = "active/P2/data/美国 IND"
    location, record = f"{folder}/签收日期.pdf", f"{folder}/交付记录.docx"
    add_listing(store, location, record)
    with store._transaction() as db:
        db.execute(
            "INSERT INTO body_job(path,size,modified,parser,status,digest) "
            "SELECT ?,1234,'1700000000000000123',parser,'ready',digest FROM body_job WHERE path=?",
            (record, B),
        )

    def lookup(q):
        if q.endswith("《签收日期》"):
            return [dict(path=location, excerpt="1 B")]
        if q.endswith("《交付记录》"):
            return [dict(path=record, excerpt="正文匹配")]
        return [dict(path=A, excerpt="正文匹配")]

    monkeypatch.setattr(store, "search", lookup)
    result = await call(session, "share_search", query="P2 美国 IND 交付记录的签收日期是哪天？")
    assert len(queries) == 3
    assert [x["relative_path"] for x in result["hits"]] == [record, location]
    assert result["hits"][0]["readable"] and result["hits"][1]["path_only"]


async def test_stage_prefix_collisions_do_not_displace_explicit_phrase(owner, store):
    session, queries = owner
    target = "active/P2/data/美国 IND/验收.docx"
    wrong = [f"active/P2/data/中国 NDA/交付{i:02}.docx" for i in range(25)]
    add_listing(store, *wrong, target)
    with store._transaction() as db:
        db.execute(
            "INSERT INTO items SELECT published,?,1,0,'1' FROM binding", (target.rsplit("/", 1)[0],)
        )
        db.executemany(
            "INSERT INTO body_job(path,size,modified,parser,status,digest) "
            "SELECT ?,1234,'1700000000000000123',parser,'ready',digest FROM body_job WHERE path=?",
            [(p, B) for p in [*wrong, target]],
        )
    result = await call(
        session, "share_search", query="P2 美国 IND 签收日期是哪天？", terms=["交付记录"]
    )
    assert [h["relative_path"] for h in result["hits"]] == [target]
    assert len(queries) <= 3 and result["hits"][0]["readable"]
    assert not (await call(session, "share_search", query="P2 美国 IND", terms=["验收.docx"]))[
        "hits"
    ]


async def test_notice_location_stays_ahead_of_readable_reply(owner, store):
    session, _ = owner
    notice = "active/P2/data/资料补交通知书.pdf"
    reply = "active/P2/data/资料补交通知书回复.docx"
    add_listing(store, notice, reply)
    with store._transaction() as db:
        db.execute(
            "INSERT INTO body_job(path,size,modified,parser,status,digest) "
            "SELECT ?,1234,'1700000000000000123',parser,'ready',digest FROM body_job WHERE path=?",
            (reply, B),
        )
    result = await call(session, "share_search", query="找一下 P2 资料补交通知书")
    assert [h["relative_path"] for h in result["hits"]] == [notice, reply]


async def test_project_directory_reuses_only_current_locations(owner, store):
    session, queries = owner
    add_listing(store, "active/P20/data/summary.docx", "active/Other/data/P2.txt")
    result = await call(session, "share_search", query="P2 的项目资料放在哪个目录？")
    assert queries == ["P2 的项目资料放在哪个目录？", "P2"]
    (hit,) = result["hits"]
    assert hit["relative_path"] == B and hit["path_only"] and not hit["readable"]
    assert not session.candidates
    assert await call(session, "share_read", ids=[hit["id"]]) == {"error": "unavailable_candidate"}
    assert not (await call(session, "share_search", query="P2 签收协议放在哪个目录？"))["hits"]
    assert len(queries) == 3


async def test_published_reader_and_exact_content_revision_are_both_required(
    owner, store, monkeypatch
):
    session, _ = owner
    with store._transaction() as db:
        current = db.execute("SELECT parser FROM body_job WHERE path=?", (A,)).fetchone()[0]
        db.execute("UPDATE body_job SET parser=? WHERE path=?", (current + 1, B))
    monkeypatch.setattr("tools.share_agent.PUBLISHED_READERS", (current, current + 1))
    assert (await call(session, "share_search", query="one.docx"))["hits"][0]["readable"]
    assert (await call(session, "share_search", query="two.docx"))["hits"][0]["path_only"]
    with store._transaction() as db:
        db.execute(
            "INSERT INTO body_content(digest,parser,suffix,text) VALUES('same',?,'.docx',?)",
            (current + 1, "新版文字"),
        )
    hit = (await call(session, "share_search", query="two.docx"))["hits"][0]
    assert (await call(session, "share_read", ids=[hit["id"]]))["passages"][0]["text"] == "新版文字"
    monkeypatch.setattr("tools.share_agent.PUBLISHED_READERS", (current + 1,))
    assert (await call(session, "share_search", query="one.docx"))["hits"][0]["path_only"]


async def test_fact_selection_prioritizes_distinct_openable_sources(owner, store, monkeypatch):
    session, _ = owner
    paths = [f"active/P2/data/{i}.docx" for i in range(6)]
    add_listing(store, *paths)
    with store._transaction() as db:
        for path, digest in zip(
            paths, ["denied", "first", "first", "second", "third", "last"], strict=True
        ):
            db.execute(
                "INSERT OR IGNORE INTO body_content(digest,parser,suffix,text) "
                "SELECT ?,parser,'.docx',? FROM body_job WHERE path=?",
                (digest, TEXT + digest, A),
            )
            db.execute(
                "INSERT INTO body_job(path,size,modified,parser,status,digest) "
                "SELECT ?,1234,'1700000000000000123',parser,'ready',? FROM body_job WHERE path=?",
                (path, digest, A),
            )
    session.allow_docx = lambda path, digest: digest != "denied"
    monkeypatch.setattr(
        store, "search", lambda q: [dict(path=p, excerpt="正文匹配") for p in paths]
    )
    fact = await call(session, "share_search", query="P2 交付记录的金额是多少？")
    order = [h["relative_path"] for h in fact["hits"]]
    assert order[:3] == [paths[1], paths[3], paths[4]]
    assert sorted(order) == paths
    listing = await call(session, "share_search", query="帮我找 P2 交付记录")
    assert [h["relative_path"] for h in listing["hits"]] == paths


async def test_independent_term_ranks_fuse_without_counting_repeated_rows(
    owner, store, monkeypatch
):
    session, queries = owner
    hits = {p: {"path": p, "excerpt": "正文匹配"} for p in (A, B)}
    first = [hits[A], hits[A], hits[B]]
    second = [hits[B]]
    monkeypatch.setattr(store, "search", lambda q: first if q.endswith("交付记录") else second)
    result = await call(
        session, "share_search", query=QUESTION, terms=["交付记录", " 交付记录", "签收日期"]
    )
    assert [h["relative_path"] for h in result["hits"]] == [B, A]
    assert queries == ["::交付记录", "::签收日期"]


async def test_scope_verified_before_automatic_body_search_and_on_return(owner, store, monkeypatch):
    session, queries = owner
    current = "active/P2 美国 IND/data/交付记录.docx"
    conflict = "active/P2 美国 NDA/data/交付记录.docx"
    add_listing(store, current, conflict)
    question = "查一下 P2 美国 IND 三次交付记录的金额是多少？"
    monkeypatch.setattr(
        store,
        "search",
        lambda q: (
            [] if q == question else [dict(path=p, excerpt="1 B") for p in [conflict, current]]
        ),
    )
    result = await call(session, "share_search", query=question)
    assert queries == [question, "查一下 P2 美国 IND 《交付记录》"]
    assert [h["relative_path"] for h in result["hits"]] == [current]
    assert result["hits"][0]["path_only"]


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
        assert {hit["relative_path"] for hit in hits} == {A, B}
        assert all(hit["title"] == hit["relative_path"].split("/")[-1] for hit in hits)
        assert all(not hit["path_only"] for hit in hits)
        assert "甲 |" not in str(results) and str(store.path) not in str(results)
        assert "error" in await call(other, "share_read", ids=[hit["id"] for hit in hits])
    assert not other.candidates and not other.evidence


def add_listing(store, *paths):
    with store._transaction() as db:
        db.executemany(
            "INSERT INTO items SELECT published,?,0,1234,'1700000000000000123' FROM binding",
            [(path,) for path in paths],
        )


async def test_owner_search_keeps_only_published_locations_and_fences_reads(owner, store):
    session, _ = owner
    outside = "archive/P2/not-indexed/移交清册.xlsx"
    pending = "active/P2/data/移交清册.docx"
    add_listing(store, outside, pending, "archive/P20/移交清册.xlsx")
    with store._transaction() as db:
        db.execute("INSERT INTO items VALUES('old','archive/P2/移交清册旧版.pdf',0,42,'1')")
        db.execute("INSERT INTO items SELECT published,'archive/P2',1,0,'1' FROM binding")
        db.execute("INSERT INTO items SELECT published,'archive/P20',1,0,'1' FROM binding")
        db.execute(
            "INSERT INTO body_job(path,size,modified,parser,status) "
            "SELECT ?,1234,'1700000000000000123',parser,'pending' FROM body_job LIMIT 1",
            (pending,),
        )
    result = await call(session, "share_search", query="P2 的移交清册在哪？")
    assert {h["relative_path"] for h in result["hits"]} == {outside, pending}
    for hit in result["hits"]:
        assert hit["path_only"] and not hit["readable"] and not hit.get("page_readable")
        assert hit["size_bytes"] == 1234 and hit["modified_ns"] == "1700000000000000123"
        assert hit["hint"] == "1,234 B" and "evidence_id" not in hit
        assert await call(session, "share_read", ids=[hit["id"]]) == {
            "error": "unavailable_candidate"
        }
        assert await session.verify([(hit["id"], hit["title"])]) is None
    assert not session.evidence
    assert not (await call(session, "share_search", query=QUESTION, terms=["移交清册"]))["hits"]
    with store._transaction() as db:
        db.execute("DELETE FROM items WHERE path=?", (outside,))
    hits = (await call(session, "share_search", query="P2 的移交清册在哪？"))["hits"]
    assert [hit["relative_path"] for hit in hits] == [pending]


async def test_fusion_protects_first_three_ready_hits_and_fills_remaining_slots(owner, store):
    session, _ = owner
    ready = [f"active/P2/data/索引校核-{i}.docx" for i in range(6)]
    locations = [f"Z/索引校核-{i}.jpg" for i in range(3)]
    add_listing(store, *ready, *locations)
    with store._transaction() as db:
        db.executemany(
            "INSERT INTO body_job(path,size,modified,parser,status,digest) "
            "SELECT ?,1234,'1700000000000000123',parser,'ready',digest FROM body_job WHERE path=?",
            [(path, A) for path in ready],
        )
    hits = (await call(session, "share_search", query="索引校核"))["hits"]
    expected = ready[:3] + locations[:2] + ready[3:] + locations[2:]
    assert [hit["relative_path"] for hit in hits] == expected
    assert [hit["path_only"] for hit in hits[:5]] == [False, False, False, True, True]
    assert await call(session, "share_read", ids=[hits[0]["id"], hits[3]["id"]]) == {
        "error": "unavailable_candidate"
    }
    assert not session.evidence
    assert (await call(session, "share_read", ids=[hits[0]["id"]]))["passages"]


async def test_busy_search_discards_candidates_and_recovers_after_unlock(owner, store):
    session, _ = owner
    ids = await search(session)
    session.db.execute("PRAGMA busy_timeout=5")
    with store._transaction() as db:
        db.execute("BEGIN EXCLUSIVE")
        assert await call(session, "share_search", query=QUESTION) == {"error": "busy"}
    assert await call(session, "share_read", ids=ids) == {"error": "unavailable_candidate"}
    assert await search(session)


@pytest.mark.parametrize("state", ["blocked", "paused", "revoked"])
async def test_location_search_respects_active_owner_grant(owner, store, state):
    session, _ = owner
    target = "archive/保管目录/移交清册.pdf"
    add_listing(store, target)
    assert (await call(session, "share_search", query="移交清册"))["hits"]
    if state == "blocked":
        store.reserve_grant()
    else:
        store.pause_grant(revoke=state == "revoked")
    result = await call(session, "share_search", query="移交清册")
    assert result == {"error": "grant_unavailable"}
    assert await call(session, "share_search", query="没有的材料") == result


async def test_full_listing_and_scope_change(owner, store):
    session, _ = owner
    paths = [f"archive/档案-{i:02}.pdf" for i in range(26)]
    add_listing(store, *paths)
    result = await call(session, "share_search", query="档案")
    assert result["window_full"]
    assert [hit["relative_path"] for hit in result["hits"]] == paths[:25]
    assert all(hit["path_only"] for hit in result["hits"]) and not session.candidates
    with _session(session.client, store.path, "wrong-source", PLAN, lambda *_: True) as other:
        assert await call(other, "share_search", query="档案") == {"error": "unavailable"}


async def test_only_current_metadata_survives_stale_body_and_forged_hint(owner, store, monkeypatch):
    session, _ = owner
    old = (await search(session))[0]
    with store._transaction() as db:
        db.execute("UPDATE items SET modified='3',size=987 WHERE path=?", (A,))
    monkeypatch.setattr(
        store,
        "search",
        lambda q: [
            {"path": A, "excerpt": "正文匹配 · 第 88 页 · 私有正文"},
            {"path": A, "excerpt": "duplicate"},
            {"path": "active/P/data", "excerpt": "folder"},
            {"path": "outside/never-published", "excerpt": "fake"},
            {"path": "../other", "excerpt": "bad"},
        ],
    )
    (hit,) = (await call(session, "share_search", query="one.docx"))["hits"]
    assert hit["relative_path"] == A and hit["hint"] == "987 B" and hit["path_only"]
    assert not session.candidates
    assert "error" in await call(session, "share_read", ids=[old])
    assert "error" in await call(session, "share_read", ids=[hit["id"]])
    assert not (await call(session, "share_search", query=QUESTION, terms=["交付记录"]))["hits"]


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


async def test_first_turn_rewrite_retains_original_and_evidence(owner, store):
    session, queries = owner
    question = "这次被打回来了，多久要再交？"
    with store._transaction() as db:
        db.execute("DELETE FROM body_content")
        db.execute("INSERT INTO body_content(digest,parser,suffix,text) SELECT digest,parser,'.docx',? FROM body_job LIMIT 1",
                   ("材料补正期限为十五个工作日。",))
    assert not (await call(session, "share_search", query=question))["hits"]
    queries.clear()
    result = await call(session, "share_search", query=question,
                        rewrite_terms=["材料补正期限", "重新提交时限"])
    assert len(queries) == 3 and queries[0] == question
    assert {h["relative_path"] for h in result["hits"]} == {A, B}
    hit = result["hits"][0]
    assert hit["rewrite_only"] and hit["readable"] and not session.evidence
    assert await session.verify([(hit["id"], "材料补正期限为十五个工作日。")]) is None
    read = await call(session, "share_read", ids=[hit["id"]], term="材料补正期限")
    evidence = read["passages"][0]["evidence_id"]
    assert await session.verify([(evidence, "材料补正期限为十五个工作日。")])
    store.pause_grant(revoke=True)
    assert await session.verify([(evidence, "材料补正期限为十五个工作日。")]) is None


async def test_rewrite_keeps_original_match_and_deduplicates(owner, store):
    session, queries = owner
    question = "交付记录有哪些？"
    result = await call(session, "share_search", query=question,
                        rewrite_terms=["交付记录", " 交付记录"])
    assert len(queries) == 2 and queries[0] == question
    assert result["hits"] and all(not h["rewrite_only"] for h in result["hits"])
    for kwargs in ({"rewrite_terms": ["两字"]},
                   {"rewrite_terms": ["交付记录", "签收日期", "费用金额"]},
                   {"rewrite_terms": ["交付记录"], "terms": ["交付记录"]},
                   {"rewrite_terms": ["交付记录》《其他文件"]}):
        assert await call(session, "share_search", query=question, **kwargs) == {"error": "invalid_terms"}
    assert len(queries) == 2


async def test_rewrites_do_not_change_exact_or_directory_query(owner):
    session, queries = owner
    for query in ("《先审批再上传》", "one.docx", "P2 的资料放在哪个目录？",
                  "《交付记录》哪一页提到日期？"):
        baseline = await call(session, "share_search", query=query)
        queries.clear()
        rewritten = await call(session, "share_search", query=query,
                               rewrite_terms=["先上传再审批"])
        assert [h["relative_path"] for h in rewritten["hits"]] == [h["relative_path"] for h in baseline["hits"]]
        assert all("rewrite_only" not in h for h in rewritten["hits"])
        assert all("先上传再审批" not in q for q in queries)


async def test_rewrite_applies_region_before_limit(owner, store):
    session, queries = owner
    # Same text in 25 other-market files, and one valid region-only target.
    target = "active/P2/data/美国/验收.docx"
    wrong = [f"active/P2/data/中国/验收{i:02}.docx" for i in range(25)]
    add_listing(store, *wrong, target)
    with store._transaction() as db:
        db.executemany("INSERT INTO items SELECT published,?,1,0,'1' FROM binding",
                       [(target.rsplit("/", 1)[0],), (wrong[0].rsplit("/", 1)[0],)])
        db.execute("DELETE FROM body_content")
        db.execute("INSERT INTO body_content(digest,parser,suffix,text) SELECT digest,parser,'.docx',? FROM body_job LIMIT 1",
                   ("材料补正期限为十日。",))
        db.executemany(
            "INSERT INTO body_job(path,size,modified,parser,status,digest) "
            "SELECT ?,1234,'1700000000000000123',parser,'ready',digest FROM body_job WHERE path=?",
            [(p, B) for p in [*wrong, target]],
        )
    assert len(store.search("::材料补正期限")) == 25
    assert target not in {h["path"] for h in store.search("::材料补正期限")}
    query = "美国这次打回来了，多久要再交？"
    result = await call(session, "share_search", query=query,
                        rewrite_terms=["材料补正期限", "重新提交时限"])
    assert queries[0] == query and len(queries) == 3
    assert [h["relative_path"] for h in result["hits"]] == [target]
    assert result["hits"][0]["readable"]
    queries.clear()
    result = await call(session, "share_search", query=query,
                        rewrite_terms=["中国材料补正期限", "P9重新提交时限"])
    assert all(not h["relative_path"].startswith("active/P2/data/中国") for h in result["hits"])
    assert not any("P9" in q or "中国" in q for q in queries)
