"""Synthetic originals through the owner catalogue and real worker queue."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from io import BytesIO

import pytest
from docx import Document
from pypdf import PdfWriter
from sqlalchemy import select

from library.config import get_settings
from library.db.engine import dispose_engine, get_engine
from library.db.models import Base, Task
from library.db.session import session_scope
from library.source_catalog import manifest
from library.source_catalog.manifest import Inventory, SourceUnavailable
from library.source_catalog.sync import SourceSync
from library.tasks.handlers.source_sync import dispatch_due
from library.tasks.kinds import KIND_SOURCE_DERIVE, KIND_SOURCE_REFRESH
from library.tasks.runner import TaskRunner


def word(text):
    doc = Document()
    doc.add_paragraph(text)
    target = BytesIO()
    doc.save(target)
    return target.getvalue()


@pytest.fixture
def library(tmp_path):
    root = tmp_path / 'source'
    folder = root / 'project'
    folder.mkdir(parents=True)
    return folder, SourceSync(Inventory(root, tmp_path / 'state'), 'project')


async def drain(sync):
    states = []
    while result := await sync.derive_one():
        states.append(result)
    return states


async def test_changes_revoke_old_text_before_extract_and_keep_history(library, monkeypatch):
    folder, sync = library
    path = folder / 'details.docx'
    path.write_bytes(word('original label'))
    (folder.parent / 'elsewhere.docx').write_bytes(word('outside'))
    (folder / '~$lock.docx').write_bytes(b'not an original')
    (folder / 'tracker.xlsx').write_bytes(b'metadata only')
    first = sync.refresh(day='2026-08-01', owner='1')
    assert first['full'] and first['pending'] == 1 and first['metadata'] == 2
    assert await drain(sync) == ['ready']
    assert sync.find('original label') == ['project/details.docx'] and not sync.find('outside')
    sync.refresh(day='2026-08-01', owner='2')
    assert not await drain(sync)
    path.write_bytes(word('replacement label'))
    assert not sync.find('original label')
    assert sync.refresh(day='2026-08-01', owner='3')['modified'] == 1
    assert not sync.find('original label') and not sync.find('replacement label')
    assert await drain(sync) == ['ready'] and sync.find('replacement label')
    assert sync.status()['history'] == 2
    async def unexpected_parse(*args, **kwargs):
        pytest.fail('An identical, authorized original should reuse the derived text')

    monkeypatch.setattr('library.source_catalog.sync.extract', unexpected_parse)
    renamed = path.rename(folder / 'renamed.docx')
    delta = sync.refresh(day='2026-08-01', owner='4')
    assert delta['suspended'] == delta['possible_moves'] == 1
    assert not sync.find('replacement label')
    assert await drain(sync) == ['ready']
    assert sync.find('replacement label') == ['project/renamed.docx']
    renamed.unlink()
    assert sync.refresh(day='2026-08-01', owner='5')['suspended'] == 1
    assert not sync.find('replacement label') and sync.status()['history'] == 3


async def test_preserved_size_and_time_daily_check_and_metadata_only(library, tmp_path):
    folder, sync = library
    first = word('first body')
    second = word('second body')
    size = max(len(first), len(second))
    path = folder / 'first.docx'
    path.write_bytes(first.ljust(size, b' '))
    stamp = path.stat().st_mtime_ns
    sync.refresh(day='01', owner='first')
    assert await drain(sync) == ['ready']
    path.write_bytes(second.ljust(size, b' '))
    os.utime(path, ns=(stamp, stamp))
    sync.refresh(day='01', owner='later')
    assert not await drain(sync) and not sync.find('first body')
    assert sync.refresh(day='02', owner='next')['full']
    assert await drain(sync) == ['ready'] and sync.find('second body')
    sync.refresh(day='03', owner='reuse')
    await drain(sync)
    assert sync.status()['history'] == 2
    metadata = SourceSync(Inventory(folder.parent, tmp_path / 'separate'), '')
    metadata.refresh(day='01', owner='metadata')
    assert not await drain(metadata) and not metadata.find('body')
    with pytest.raises(SourceUnavailable):
        SourceSync(sync.inv, 'another')
    with pytest.raises(ValueError):
        SourceSync(sync.inv, '../another')


async def test_disconnect_keeps_generation_and_recovery_rechecks_permissions(library, monkeypatch):
    folder, sync = library
    path = folder / 'a.docx'
    path.write_bytes(word('check role'))
    old = sync.refresh(day='01', owner='first')
    await drain(sync)

    def deny(*args):
        raise PermissionError('secret path')

    with monkeypatch.context() as patch:
        patch.setattr(manifest, '_listing', deny)
        with pytest.raises(PermissionError):
            sync.refresh(day='01', owner='offline')
    assert not sync.status()['current'] and sync.status()['error'] == 'scan_failed'
    with sync.inv.connection() as db:
        assert db.execute('SELECT published FROM binding').fetchone()[0] == old['generation']
    with pytest.raises(SourceUnavailable):
        sync.find('check role')
    sync.refresh(day='01', owner='back')
    assert sync.find('check role') and sync.status()['history'] == 1
    with monkeypatch.context() as patch:
        patch.setattr(sync.inv, 'read', deny)
        assert not sync.find('check role')
        path.write_bytes(word('another label'))
        sync.refresh(day='01', owner='lost')
        assert await drain(sync) == ['unavailable']
    sync.refresh(day='01', owner='restored')
    assert await drain(sync) == ['ready'] and sync.find('another label')


async def test_limits_empty_and_encrypted_are_not_retry_loops(library):
    folder, sync = library
    for name, pages in [('blank', 1), ('encrypted', 1), ('long', 201)]:
        pdf = PdfWriter()
        for _ in range(pages):
            pdf.add_blank_page(100, 100)
        if name == 'encrypted':
            pdf.encrypt('synthetic')
        pdf.write(folder / (name + '.pdf'))
    (folder / 'bad.docx').write_bytes(b'not a document')
    sync.refresh(day='01', owner='first')
    assert sorted(await drain(sync)) == ['encrypted', 'long', 'no_text', 'parse']
    sync.refresh(day='01', owner='retry')
    assert not await drain(sync)


async def test_targeted_retry_ignores_unrelated_failures_and_keeps_old_success(library, monkeypatch):
    folder, sync = library
    good = folder / 'good.docx'
    broken = folder / 'broken.docx'
    good.write_bytes(word('stable text'))
    broken.write_bytes(b'not a docx')
    (folder / 'broken.pdf').write_bytes(b'not a pdf')
    with monkeypatch.context() as old:
        old.setattr('library.source_catalog.sync.DOCREADER_REVISION', 2)
        sync.refresh(day='01', owner='first')
        assert sorted(await drain(sync)) == ['parse', 'parse', 'ready']
    assert sync.refresh(day='01', owner='retry')['kept'] == 3
    assert not await drain(sync)
    assert await sync.retry_word_images() == {'candidates': 1, 'parse': 1}
    assert sync.status()['history'] == 3
    assert sync.status()['counts'] == {'legacy': 3}
    assert not sync.find('stable text')  # No results from a different parser.
    with sync.inv.connection() as db:
        assert 'stable text' in db.execute("SELECT body FROM source_revision WHERE status='ready'").fetchone()[0]
    # A different path with identical bytes needs a new DocReader revision.
    (folder / 'new.docx').write_bytes(good.read_bytes())
    sync.refresh(day='01', owner='added')
    assert await drain(sync) == ['ready']
    assert sync.find('stable text') == ['project/new.docx']


async def test_stale_parse_cannot_publish_after_new_scan(library, monkeypatch):
    folder, sync = library
    path = folder / 'source.docx'
    path.write_bytes(word('old'))
    sync.refresh(day='01', owner='first')

    async def replace(*args, **kwargs):
        path.write_bytes(word('changed source'))
        sync.refresh(day='01', owner='next')
        return 'old'

    monkeypatch.setattr('library.source_catalog.sync.extract', replace)
    with pytest.raises(SourceUnavailable):
        await sync.derive_one()
    assert not sync.find('old') and sync.status()['history'] == 0


@pytest.fixture
async def worker_home(tmp_path, monkeypatch):
    root = tmp_path / 'source'
    (root / 'project').mkdir(parents=True)
    (root / 'project' / 'draft.docx').write_bytes(word('sample label'))
    for key, value in dict(LIBRARY_HOME=str(tmp_path / 'app'), DB_BACKEND='sqlite',
                           SOURCE_SYNC_ROOT=str(root), SOURCE_SYNC_SCOPE='project',
                           SOURCE_SYNC_ENABLED='true', WORKER_SCHEDULER_ENABLED='false',
                           WORKER_POLL_INTERVAL_SECONDS='0.03', LLM_DEFAULT_API_KEY='').items():
        monkeypatch.setenv(key, value)
    await dispose_engine()
    get_settings.cache_clear()
    async with get_engine().begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield get_settings()
    finally:
        await dispose_engine()
        get_settings.cache_clear()


async def rows():
    async with session_scope() as db:
        return list(await db.scalars(select(Task).order_by(Task.created_at)))


async def test_real_worker_no_model_cadence_restart_and_no_unrelated_maintenance(worker_home):
    worker = TaskRunner()
    await worker.start()
    try:
        async with asyncio.timeout(20):
            while True:
                tasks = await rows()
                if len(tasks) == 2 and all(t.status == 'done' for t in tasks):
                    break
                await asyncio.sleep(0.05)
    finally:
        await worker.stop()
    assert [t.kind for t in tasks] == [KIND_SOURCE_REFRESH, KIND_SOURCE_DERIVE]
    assert all(not t.payload for t in tasks)
    assert SourceSync.configured(worker_home).find('sample label')
    start = tasks[0].started_at
    await dispatch_due(start + timedelta(minutes=29))
    assert len(await rows()) == 2
    await dispatch_due(start + timedelta(minutes=30))
    await dispatch_due(start + timedelta(minutes=31))
    assert len(await rows()) == 3
    worker_home.source_sync_enabled = False
    assert await worker._claim_batch(1) == []
    worker_home.source_sync_enabled = True
    claimed = await worker._claim_batch(1)
    assert len(claimed) == 1
    # Expire the stored lease, not just the dispatcher's clock. The queue compares
    # scheduled_at with the runner's clock during the subsequent claim.
    now = datetime.now(timezone.utc)
    async with session_scope() as db:
        stale = await db.get(Task, claimed[0])
        stale.lease_expires_at = now - timedelta(seconds=1)
        await db.commit()
    await dispatch_due(now)
    assert (await rows())[-1].status == 'pending'
    assert await worker._claim_batch(1) == claimed
    await worker._process(claimed[0])
    assert len(await rows()) == 3 and (await rows())[-1].status == 'done'
    assert SourceSync.configured(worker_home).status()['history'] == 1
