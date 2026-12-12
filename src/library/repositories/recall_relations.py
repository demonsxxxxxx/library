"""Optional one-hop reads, bounded inside the caller's transaction."""
from __future__ import annotations

import sqlite3
import time
from contextlib import asynccontextmanager

from sqlalchemy import Integer, String, bindparam, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from library.repositories.entries import ACTIVE_LIFECYCLES

BUDGET_MS = 300


class RelationTimeout(TimeoutError):
    """Only the optional expansion exceeded its budget."""


def _statement(sqlite: bool):
    # Only constant identifiers are interpolated. On SQLite the CROSS JOINs
    # preserve the index-led loop order even when the statistics are stale.
    join = "CROSS JOIN" if sqlite else "JOIN"
    branches = []
    for left, right in (("a", "b"), ("b", "a")):
        hint = f"INDEXED BY ix_entry_relations_{left}" if sqlite else ""
        branches.append(f"""
            SELECT r.entry_{right}_id AS other_id, r.entry_{left}_id AS anchor_id,
                   r.observation_count AS observations
              FROM entry_relations AS r {hint}
              {join} file_entries AS a ON a.id = r.entry_{left}_id
              {join} file_entries AS b ON b.id = r.entry_{right}_id
              {join} files AS fa ON fa.id = a.file_id
              {join} files AS fb ON fb.id = b.file_id
             WHERE r.entry_{left}_id IN :anchors AND r.entry_{right}_id NOT IN :anchors
               AND r.vetted IS TRUE AND a.lifecycle IN :active AND b.lifecycle IN :active
               AND a.deleted_at IS NULL AND b.deleted_at IS NULL
               AND fa.deleted_at IS NULL AND fb.deleted_at IS NULL
               AND fa.ingest_status = 'done' AND fb.ingest_status = 'done'
        """)
    return text(" UNION ALL ".join(branches) + """
        ORDER BY observations DESC, other_id, anchor_id LIMIT :max_rows
    """).bindparams(
        bindparam("anchors", type_=String(), expanding=True),
        bindparam("active", type_=String(), expanding=True),
        bindparam("max_rows", type_=Integer()),
    )


@asynccontextmanager
async def _sqlite_budget(conn: AsyncConnection):
    driver = (await conn.get_raw_connection()).driver_connection
    previous = (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar_one()
    deadline = time.monotonic() + BUDGET_MS / 1000
    expired = False

    def progress():
        nonlocal expired
        expired = time.monotonic() >= deadline
        return int(expired)

    try:
        await conn.exec_driver_sql(f"PRAGMA busy_timeout={min(previous, BUDGET_MS)}")
        await driver.set_progress_handler(progress, 500)
        yield
    except DBAPIError as exc:
        code = getattr(exc.orig, "sqlite_errorcode", None)
        if (expired and code == sqlite3.SQLITE_INTERRUPT) or code == sqlite3.SQLITE_BUSY:
            raise RelationTimeout from exc
        raise
    finally:
        # Cancellation by the user may already have invalidated this connection.
        if not conn.invalidated and not conn.closed:
            await driver.set_progress_handler(None, 0)
            await conn.exec_driver_sql(f"PRAGMA busy_timeout={previous}")


@asynccontextmanager
async def _postgres_budget(conn: AsyncConnection):
    # An interrupted statement aborts the current transaction. Roll back only
    # this savepoint, preserving the caller's earlier work and timeout setting.
    set_timeout = text("SELECT set_config('statement_timeout', :value, true)")
    try:
        async with conn.begin_nested():
            previous = int((await conn.execute(text(
                "SELECT setting FROM pg_settings WHERE name='statement_timeout'"
            ))).scalar_one())
            target = min(previous, BUDGET_MS) if previous else BUDGET_MS
            await conn.execute(set_timeout, {"value": f"{target}ms"})
            yield
            await conn.execute(set_timeout, {"value": f"{previous}ms"})
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "57014":
            raise RelationTimeout from exc
        raise


async def eligible_neighbors(db: AsyncSession, anchors: list[str], max_rows: int):
    conn = await db.connection()
    sqlite = conn.dialect.name == "sqlite"
    budget = _sqlite_budget if sqlite else _postgres_budget
    async with budget(conn):
        result = await conn.execute(_statement(sqlite), {
            "anchors": anchors, "active": ACTIVE_LIFECYCLES, "max_rows": max_rows,
        })
        return result.all()
