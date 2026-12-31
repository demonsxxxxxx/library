from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import PurePosixPath
from uuid import uuid4

from library.share_index import partitions
from library.share_index.catalogue import CatalogueStore
from library.share_index.connector import BrokerConnector, CatalogueSession, ConnectorError, SUPPORTED_SUFFIXES, valid_path
from library.share_index.extract import DOCREADER_REVISION, ExtractError, extract
from library.share_index.grant import GrantUnavailable, OwnerGrant
from library.share_index.store import Derived, IndexStore

log = logging.getLogger(__name__)
REFRESH_SECONDS = 30 * 60
READY_WRITE_SECONDS = 5.0
MAX_SCAN_ENTRIES = 5000
MAX_SOURCE_BYTES = 2 * 1024**3
MAX_DERIVED_BYTES = 32 * 1024**2


def sqlite_busy(exc: sqlite3.Error) -> bool:
    return (getattr(exc, "sqlite_errorcode", 0) & 0xff) == sqlite3.SQLITE_BUSY


class RunUnavailable(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ShareIndexer:
    def __init__(
        self, store: IndexStore, connector: BrokerConnector, label: str, *, isolated_memory: bool = False,
        grant: OwnerGrant | None = None, check_memory: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self.connector = connector
        self.label = label
        self.isolated_memory = isolated_memory
        self._job: asyncio.Task | None = None
        self._run_id: str | None = None
        self._cleanup = asyncio.Lock()
        self._retry_after = 0.0
        self.grant = grant
        self._check_memory = check_memory
        self._timer: asyncio.Task | None = None
        self._changed = asyncio.Event()
        self._body_retry = 0.0

    @property
    def refresh_seconds(self) -> int:
        if (isinstance(self.store, CatalogueStore) and self.store.bodies
                and self.store.bodies.plan.incremental):
            return partitions.TICK
        return REFRESH_SECONDS

    def status(self, *, authorization_only: bool = False) -> dict:
        # Read and citation checks need current access, not catalogue statistics.
        if authorization_only:
            value = {"catalogue": {"source_id": self.store.source}}
        else:
            value = {"source_label": self.label, **self.store.status()}
        state, due = self.store.grant_status()
        if self.grant is None and state != "empty":
            state, due = "disabled", None
        if authorization_only:
            return {**value, "sync": {"state": state}}
        if self.grant is not None or state != "empty":
            value["sync"] = {
                "state": state,
                "next_run": datetime.fromtimestamp(due, timezone.utc).isoformat() if due is not None else None,
                "interval_minutes": self.refresh_seconds // 60,
            }
        return value

    def schedule(self) -> None:
        if self.grant is not None and self._timer is None:
            self._timer = asyncio.create_task(self._schedule())

    async def _schedule(self) -> None:
        # One scheduler under the existing exclusive process lease. No browser,
        # queue, or credentials in the timer. Re-evaluate at most a minute late
        # after a wall-clock jump, immediately on a run state change.
        while True:
            self._changed.clear()
            delay = 60.0
            try:
                state, due = self.store.grant_status()
                if due is not None:
                    remaining = due - time.time()
                    if remaining <= 0:
                        self.sync_now(scheduled=True)
                    else:
                        delay = min(delay, remaining)
                        if (state == 'active' and isinstance(self.store, CatalogueStore)
                                and self.store.bodies and not self._cleanup.locked()
                                and (self._job is None or self._job.done())
                                and time.monotonic() >= self._body_retry and remaining > 5):
                            self._body_batch(due)
            except RunUnavailable as exc:
                # A busy job signals completion. A key/policy error has already
                # blocked the grant; report it without untrusted exception data.
                if exc.code == "grant_unavailable":
                    log.error("Private share sync stopped: access could not be verified")
            except (sqlite3.Error, ConnectorError):
                log.error("Unable to read private share schedule")
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=delay)
            except TimeoutError:
                continue

    def _body_batch(self, due: float) -> None:
        work = self.store.bodies.batch()
        ocr = self.store.bodies.ocr
        selected = None
        if not work and ocr and self.isolated_memory:
            selected = ocr.next()
            work = selected
        if not work or self.grant is None or self._check_memory is None:
            return
        envelope = self.store.reserve_grant()
        if envelope is None:
            return
        self._run_id = None
        self._job = asyncio.create_task(self._read_batch(work, envelope, due, ocr=ocr if selected else None))
        self._job.add_done_callback(lambda _: self._changed.set())

    async def _write_ready(self, write: Callable[[sqlite3.Connection], bool]) -> bool:
        # The broker has verified this mount. Retry only the local transaction,
        # including COMMIT. Drop the connection before yielding to pause/revoke.
        deadline = time.monotonic() + READY_WRITE_SECONDS
        while True:
            if self._cleanup.locked() or self._check_memory is None:
                return False
            self._check_memory()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log.error("Private share grant write timed out after broker ready (SQLITE_BUSY)")
                raise RunUnavailable("busy")
            try:
                with self.store._transaction(timeout=min(0.05, remaining)) as db:
                    return write(db)
            except sqlite3.OperationalError as exc:
                if not sqlite_busy(exc):
                    raise
            await asyncio.sleep(min(0.1, max(0, deadline - time.monotonic())))

    async def _scan_ready(self, run_id: str, envelope: bytes | None, due: float) -> bool:
        if envelope is None:
            return self.store.phase(run_id, "scanning")

        def write(db: sqlite3.Connection) -> bool:
            # A revoked run loses its run_id. Commit scanning and its verified
            # grant together, preserving the initial due time across mounts.
            if not db.execute("""UPDATE state SET phase='scanning',error=NULL
                    WHERE source=? AND run_id=? AND phase IN ('connecting','scanning')""",
                    (self.store.source, run_id)).rowcount:
                return False
            return self.store._activate_grant(db, run_id, envelope, due)

        return await self._write_ready(write)

    async def resume_verified_grant(
        self, envelope: bytes, due: float, scan_id: str | None = None,
        *, guard: Callable[[], None] | None = None,
    ) -> bool:
        def write(db: sqlite3.Connection) -> bool:
            if guard is not None:
                guard()
            return db.execute('''UPDATE saved_grant SET state='active',due=?
                WHERE envelope=? AND state='blocked' AND EXISTS
                (SELECT 1 FROM state WHERE source=? AND ((? IS NULL AND phase='succeeded')
                OR (phase='scanning' AND run_id=?)))''',
                (due, envelope, self.store.source, scan_id, scan_id)).rowcount == 1

        return await self._write_ready(write)

    async def _read_batch(self, work, envelope, due, scan_id=None, released=None, *, ocr=None):
        # Only the wire reader owns the mount; parsing can outlive its receipt.
        try:
            self._check_memory()
            deadline = time.monotonic() + (8 if scan_id is not None else 52)
            async with asyncio.timeout(94):
                async with self.connector.connect(self.grant.account, self.grant.open(envelope)) as session:
                    if not isinstance(session, CatalogueSession) or self._cleanup.locked():
                        raise ConnectorError('interrupted')
                    if not await self.resume_verified_grant(envelope, due, scan_id):
                        raise ConnectorError('interrupted')
                    if ocr:
                        raw = await ocr.receive(session, work)
                    else:
                        result = await self.store.bodies.collect(
                            session, work, deadline, self.isolated_memory, released,
                        )
                        if scan_id is not None:
                            return result
                        self.store.bodies.publish(result)
            if ocr:
                await ocr.process(work, raw, isolated_memory=self.isolated_memory)
                if ocr.error == 'ocr_error':
                    self._body_retry = time.monotonic() + 60
        except Exception as exc:
            self._body_retry = time.monotonic() + 60
            code = exc.code if isinstance(exc, (ConnectorError, RunUnavailable)) else type(exc).__name__
            log.error('Private extraction batch stopped (%s)', code)
            if ocr:
                ocr.error = code
            else:
                try:
                    self.store.bodies.fail(code)
                except sqlite3.Error:
                    log.error("Unable to update private extraction status (%s)", code)
        finally:
            if released is not None:
                released.set()

    def _available(self) -> None:
        if self._cleanup.locked() or (self._job is not None and not self._job.done()):
            raise RunUnavailable("busy")
        if time.monotonic() < self._retry_after:
            raise RunUnavailable("cooldown")

    def start(self, username: str, password: str, *, remember: bool = False) -> dict:
        self._available()
        envelope = None
        if remember:
            if self.grant is None or self._check_memory is None:
                raise RunUnavailable("disabled")
            if username != self.grant.account:
                raise RunUnavailable("invalid_request")
            # Do not retry an obsolete secret even if the replacement cannot
            # be sealed or the service exits before AD responds.
            self.store.reserve_grant()
            try:
                self._check_memory()
                envelope = self.grant.seal(password)
            except (OSError, GrantUnavailable):
                raise RunUnavailable("grant_unavailable") from None
        return self._launch(username, password, envelope)

    def sync_now(self, *, scheduled: bool = False) -> dict:
        self._available()
        if self.grant is None or self._check_memory is None:
            raise RunUnavailable("disabled")
        envelope = self.store.reserve_grant()
        if envelope is None:
            raise RunUnavailable("reauthorize")
        try:
            self._check_memory()
            password = self.grant.open(envelope)
        except (OSError, GrantUnavailable):
            raise RunUnavailable("grant_unavailable") from None
        return self._launch(self.grant.account, password, envelope, scheduled=scheduled)

    def _launch(self, username: str, password: str, envelope: bytes | None, *, scheduled=False) -> dict:
        run_id = uuid4().hex
        if not self.store.begin(run_id):
            raise RunUnavailable("busy")
        self._run_id = run_id
        self._job = asyncio.create_task(self._run(run_id, username, password, envelope, scheduled=scheduled))
        self._job.add_done_callback(lambda _: self._changed.set())
        return self.status()

    async def _catalogue_run(
        self, store: CatalogueStore, run_id: str, username: str, password: str, envelope: bytes | None,
        *, scheduled: bool,
    ) -> None:
        overlap = None
        try:
            generation = None
            started = time.time()
            due = started + self.refresh_seconds
            restarted = False
            while True:
                # Each batch session has its own verified mount and terminal unmount.
                # Keep the one-time password only for the duration of its first connection.
                deadline = time.monotonic() + 70
                async with self.connector.connect(username, password) as session:
                    del password
                    if not isinstance(session, CatalogueSession):
                        raise ConnectorError("source_read")
                    if not await self._scan_ready(run_id, envelope, due):
                        return
                    if (store.bodies and store.bodies.plan.incremental and envelope is not None
                            and (scheduled or not store.status()['last_success'])):
                        await partitions.refresh_slice(store, session, run_id, deadline, started=started)
                        return
                    if generation is None:
                        generation = store.start_generation(run_id)
                    try:
                        finished = await store.scan_part(session, generation, run_id, deadline)
                    except ConnectorError as exc:
                        if exc.code != "source_changed" or restarted or envelope is None:
                            raise
                        # Never merge pre-rename rows into a new snapshot. The broker
                        # releases the mount before reporting the change. Reuse the
                        # same grant fence, outer time budget and scheduled deadline.
                        log.info("Private catalogue changed during enumeration; restarting from root once")
                        generation = None
                        restarted = True
                        finished = False
                # Do not change the authorization or published generation until all
                # parsers for this slice have joined. The broker is already free.
                if overlap is not None:
                    result = await overlap
                    if result is not None:
                        store.bodies.publish(result, run_id)
                    overlap = None
                if finished:
                    if store.phase(run_id, "publishing"):
                        store.publish_catalogue(run_id, generation)
                    return
                if envelope is None or self.grant is None or self._check_memory is None:
                    raise RunUnavailable("limit")
                if (generation is not None and store.bodies and store.bodies.plan.workers > 1
                        and not restarted and time.monotonic() >= self._body_retry and due-time.time() > 180):
                    work = store.bodies.batch(scan_id=run_id)
                    if work:
                        saved = store.reserve_grant()
                        if saved is None:
                            raise RunUnavailable("interrupted")
                        released = asyncio.Event()
                        overlap = asyncio.create_task(self._read_batch(work, saved, due, run_id, released))
                        await released.wait()
                        if store.grant_status()[0] != 'active':
                            raise RunUnavailable('grant_unavailable')
                envelope = store.reserve_grant()
                if envelope is None:
                    raise RunUnavailable("interrupted")
                try:
                    self._check_memory()
                    password = self.grant.open(envelope)
                except (GrantUnavailable, OSError):
                    raise RunUnavailable("grant_unavailable") from None
        finally:
            if overlap is not None:
                overlap.cancel()
                await asyncio.gather(overlap, return_exceptions=True)

    async def _run(self, run_id: str, username: str, password: str, envelope: bytes | None, *, scheduled=False) -> None:
        try:
            async with asyncio.timeout(30 * 60):
                if isinstance(self.store, CatalogueStore):
                    scan = self._catalogue_run(self.store, run_id, username, password, envelope, scheduled=scheduled)
                    del username, password
                    await scan
                    return
                async with self.connector.connect(username, password) as files:
                    del username, password
                    # 'ready' verifies the fixed account and mount. Publishing
                    # the search results still requires a complete stream + unmount.
                    if not await self._scan_ready(run_id, envelope, time.time() + REFRESH_SECONDS):
                        return
                    old = self.store.fingerprints()
                    rows: list[Derived] = []
                    seen: set[str] = set()
                    skipped = source_bytes = derived_bytes = 0
                    async for item in files:
                        path = item.path
                        if not valid_path(path) or path in seen:
                            raise RunUnavailable("source_read")
                        seen.add(path)
                        if len(seen) > MAX_SCAN_ENTRIES:
                            raise RunUnavailable("limit")
                        if PurePosixPath(path).suffix.lower() not in SUPPORTED_SUFFIXES:
                            skipped += 1
                            continue
                        body = item.body
                        if body is None:
                            raise RunUnavailable("source_read")
                        size = len(body)
                        source_bytes += size
                        if source_bytes > MAX_SOURCE_BYTES:
                            raise RunUnavailable("limit")
                        digest = sha256(body).hexdigest()
                        text = None
                        previous = old.get(path)
                        if previous is None or previous[:2] != (digest, DOCREADER_REVISION):
                            text = await extract(path, body, isolated_memory=self.isolated_memory)
                            if not text:
                                if path in old:
                                    raise RunUnavailable("parse")
                                skipped += 1
                                continue
                            derived_bytes += len(text.encode("utf-8"))
                        else:
                            derived_bytes += previous[2]
                        if derived_bytes > MAX_DERIVED_BYTES:
                            raise RunUnavailable("limit")
                        rows.append(Derived(path, digest, item.mtime_ns, size, DOCREADER_REVISION, text))
                # Broker completion confirms unmount, not that an absent path
                # was deleted. ACLs can hide paths even for the same account.
                if old.keys() - seen:
                    raise RunUnavailable("source_visibility_changed")
                # Publish only after validated enumeration and release of the session.
                if self.store.phase(run_id, "publishing"):
                    self.store.publish(run_id, rows, skipped)
        except (ConnectorError, ExtractError, RunUnavailable) as exc:
            if exc.code in {"authentication", "mount_denied"}:
                self._retry_after = time.monotonic() + 30
                self.store.reserve_grant()
            self._fail(run_id, "failed", exc.code)
        except asyncio.CancelledError:
            self._fail(run_id, "interrupted", "interrupted")
            raise
        except TimeoutError:
            self._fail(run_id, "failed", "limit")
        except Exception:  # noqa: BLE001 — never log untrusted exception context or secrets.
            self._fail(run_id, "failed", "internal")

    def _fail(self, run_id: str, phase: str, code: str) -> None:
        try:
            self.store.phase(run_id, phase, code)
        except sqlite3.Error:
            log.error("Unable to update private share index status")

    async def pause(self, *, revoke: bool = False) -> dict:
        async with self._cleanup:
            self.store.pause_grant(revoke=revoke, run_id=self._run_id)
            await self._stop_job()
            self._changed.set()
            return self.status()

    async def stop(self) -> None:
        async with self._cleanup:
            if self._timer is not None:
                self._timer.cancel()
                await asyncio.gather(self._timer, return_exceptions=True)
                self._timer = None
            await self._stop_job()

    async def _stop_job(self) -> None:
        job, run_id = self._job, self._run_id
        if job is None:
            return
        try:
            if not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
        finally:
            if job.done() and run_id is not None:
                self._fail(run_id, "interrupted", "interrupted")

    async def clear(self) -> dict:
        # Fence publication before awaiting termination. A start during cleanup
        # is busy until the local job closes its socket. The broker owns the
        # mount; cancelling the socket read cannot acknowledge host cleanup.
        async with self._cleanup:
            self.store.clear()
            await self._stop_job()
            return self.status()
