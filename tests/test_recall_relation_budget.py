"""Regression coverage for bounded, bidirectional expansion in ordinary recall."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import library.agent.tools.recall_knowledge as recall
from library.agent.tools import ToolContext
from library.db.bootstrap import bootstrap_schema_sync
from library.db.models import EntryRelation, File, FileEntry
from library.repositories import recall_relations as relations


@pytest.fixture
async def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'expansion.sqlite'}")
    try:
        async with engine.begin() as con:
            await con.run_sync(bootstrap_schema_sync)
        async with AsyncSession(engine) as session:
            yield session
    finally:
        await engine.dispose()


async def test_both_endpoints_must_be_eligible_before_ranking(db):
    now = datetime.now(timezone.utc)
    for i, name in enumerate("abcdefgh"):
        await db.execute(insert(File).values(
            id=name, storage_key=name, sha256=f"{i:064x}", size_bytes=1,
            kind="text", ingest_status="failed" if name == "f" else "done",
            deleted_at=now if name == "g" else None,
        ))
        await db.execute(insert(FileEntry).values(
            id=name, file_id=name, display_name=name,
            lifecycle="archived" if name == "e" else "active",
            deleted_at=now if name == "h" else None,
        ))
    for a, b, count in [
        ("a", "b", 7), ("b", "c", 9), ("b", "d", 6), ("a", "c", 11),
        ("c", "d", 20), ("b", "e", 25), ("b", "f", 30), ("b", "g", 40), ("b", "h", 50),
    ]:
        await db.execute(insert(EntryRelation).values(
            entry_a_id=a, entry_b_id=b, observation_count=count, vetted=count != 20,
            source_kind="mine_tag_overlap", note="fixture", last_observed_at=now, created_at=now,
        ))
    result = await recall._one_hop_expansion_ids(db, ["b", "c", "b"], limit=2)
    assert [(row["entry_id"], row["observation_count"]) for row in result] == [("a", 11), ("d", 6)]
    assert set(result[0]["anchor_entry_ids"]) == {"b", "c"}
    assert not await recall._one_hop_expansion_ids(db, ["e", "f", "g", "h"], limit=1)
    assert not await recall._one_hop_expansion_ids(db, [], limit=1)


async def test_empty_graph_uses_both_anchor_indexes(db):
    sql = relations._statement(True).bindparams(anchors=["a"], active=["active"], max_rows=1)
    plan = await db.execute(text("EXPLAIN QUERY PLAN " + str(sql.compile(
        dialect=db.bind.dialect, compile_kwargs={"literal_binds": True},
    ))))
    details = "\n".join(row[-1] for row in plan)
    for side in ("a", "b"):
        assert f"ix_entry_relations_{side}" in details
    assert "SCAN fa" not in details and "SCAN fb" not in details


async def test_optional_sql_interruption_preserves_primary_hits_and_session(db, monkeypatch):
    original = (await db.execute(text("PRAGMA busy_timeout"))).scalar_one()
    await db.execute(text("CREATE TEMP TABLE sentinel (id INTEGER)"))
    await db.execute(text("INSERT INTO sentinel VALUES (1)"))
    monkeypatch.setattr(relations, "BUDGET_MS", 1)
    monkeypatch.setattr(relations, "_statement", lambda _sqlite: text(
        "WITH RECURSIVE t(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM t WHERE x<10000000) "
        "SELECT 'b','a',sum(x) FROM t"
    ))
    monkeypatch.setattr(recall, "search_metadata", AsyncMock(return_value={
        "count": 1, "entries": [{"entry_id": "a", "display_name": "primary"}],
    }))
    monkeypatch.setattr(recall, "run_search_journal", AsyncMock(return_value={"notes": []}))
    monkeypatch.setattr(recall, "semantic_recall_configured", lambda: False)
    monkeypatch.setattr(recall, "rerank_configured", lambda settings: False)
    monkeypatch.setattr(recall, "get_settings", lambda: SimpleNamespace(
        word_revision_recall_enabled=False, pdf_revision_recall_enabled=False,
        section_backfill_min_score=0.5, evidence_selection="quota",
    ))
    result = await recall.recall_knowledge(db, ToolContext("s", "t"), {"text": ["primary"]})
    assert result["candidate_entry_ids"] == result["verify_entry_ids"] == ["a"]
    assert not result["expansion_entry_ids"]
    assert {"stage": "relation_expansion", "error": "query_budget_exceeded"} in result["trace"]["degraded"]
    assert (await db.execute(text("PRAGMA busy_timeout"))).scalar_one() == original
    assert (await db.execute(text(
        "WITH RECURSIVE t(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM t WHERE x<3000) "
        "SELECT max(x) FROM t"
    ))).scalar_one() == 3000
    await db.commit()
    assert (await db.execute(text("SELECT id FROM sentinel"))).scalar_one() == 1


@pytest.mark.parametrize("previous,expected", [(0, "300ms"), (100, "100ms"), (2000, "300ms")])
async def test_postgres_budget_restores_current_setting(previous, expected):
    conn = MagicMock()
    first = MagicMock()
    first.scalar_one.return_value = str(previous)
    conn.execute = AsyncMock(side_effect=[first, None, None])
    async with relations._postgres_budget(conn):
        assert conn.execute.await_args.args[1] == {"value": expected}
    assert conn.execute.await_args.args[1] == {"value": f"{previous}ms"}
    conn.begin_nested.return_value.__aexit__.assert_awaited_once_with(None, None, None)


@pytest.mark.parametrize("state", ["57014", "42703", "user"])
async def test_postgres_only_translates_database_cancellation_after_savepoint_exit(state):
    conn = MagicMock()
    first = MagicMock()
    first.scalar_one.return_value = "0"
    conn.execute = AsyncMock(return_value=first)
    cause = Exception("test")
    cause.sqlstate = state
    expected = {"57014": relations.RelationTimeout, "42703": DBAPIError, "user": asyncio.CancelledError}
    with pytest.raises(expected[state]):
        async with relations._postgres_budget(conn):
            if state == "user":
                raise asyncio.CancelledError
            raise DBAPIError("query", {}, cause)
    conn.begin_nested.return_value.__aexit__.assert_awaited_once()
