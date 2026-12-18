"""Dispatch source-only maintenance through Library's leased worker queue."""
from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from library.config import get_settings
from library.db.session import session_scope
from library.repositories import tasks as tasks_repo
from library.source_catalog.sync import SourceSync
from library.tasks.enqueue import enqueue
from library.tasks.kinds import KIND_SOURCE_DERIVE, KIND_SOURCE_REFRESH, task_handler

log = logging.getLogger(__name__)
LOCAL = timezone(timedelta(hours=8))
INTERVAL = timedelta(minutes=30)


async def dispatch_due(now: datetime) -> None:
    """One immediate start, then every 30 minutes. Independent of the LLM scheduler."""
    if not get_settings().source_sync_enabled:
        return
    async with session_scope() as db:
        for kind in (KIND_SOURCE_REFRESH, KIND_SOURCE_DERIVE):
            task = await tasks_repo.find_pending_or_running_by_dedup(db, kind)
            if task and task.status == 'running' and task.lease_expires_at and task.lease_expires_at < now:
                if task.attempts >= task.max_attempts:
                    await tasks_repo.mark_running_dead(
                        db, task_id=task.id, now=now, previous_worker_id=task.locked_by,
                        previous_lease_expires_at=task.lease_expires_at,
                        error="Source sync lease expired beyond max attempts",
                    )
                else:
                    await tasks_repo.revive_running_to_pending(
                        db, task_id=task.id, now=now, previous_worker_id=task.locked_by,
                        previous_lease_expires_at=task.lease_expires_at,
                    )
        last = await tasks_repo.latest_scheduled_start(db, KIND_SOURCE_REFRESH)
        if last is None or now - last >= INTERVAL:
            await enqueue(db, kind=KIND_SOURCE_REFRESH, dedup_key=KIND_SOURCE_REFRESH, max_attempts=2)
        await db.commit()


@task_handler(KIND_SOURCE_REFRESH)
async def refresh_source(payload) -> None:
    settings = get_settings()
    if not settings.source_sync_enabled:
        return
    stopped = threading.Event()
    try:
        sync = await asyncio.to_thread(SourceSync.configured, settings)
        result = await asyncio.to_thread(
            sync.refresh, day=datetime.now(LOCAL).date().isoformat(),
            owner=uuid4().hex, cancelled=stopped.is_set,
        )
        status = await asyncio.to_thread(sync.status)
        if status['counts'].get('pending'):
            async with session_scope() as db:
                await enqueue(db, kind=KIND_SOURCE_DERIVE, dedup_key=KIND_SOURCE_DERIVE)
                await db.commit()
        log.info('Source scan files=%d added=%d modified=%d not_seen=%d daily=%s pending=%d',
                 result['files'], result['added'], result['modified'], result['not_seen'],
                 result['full'], status['counts'].get('pending', 0))
    except Exception as exc:
        # The runner persists exception repr; never pass SMB errors or paths through.
        raise RuntimeError(f'Source refresh failed ({type(exc).__name__})') from None
    finally:
        stopped.set()


@task_handler(KIND_SOURCE_DERIVE)
async def derive_source(payload) -> None:
    settings = get_settings()
    if not settings.source_sync_enabled or not settings.source_sync_scope:
        return
    stopped = threading.Event()
    try:
        sync = await asyncio.to_thread(SourceSync.configured, settings)
        while get_settings().source_sync_enabled:
            state = await sync.derive_one(cancelled=stopped.is_set)
            if state is None:
                return
    except Exception as exc:
        raise RuntimeError(f'Source extraction failed ({type(exc).__name__})') from None
    finally:
        stopped.set()
