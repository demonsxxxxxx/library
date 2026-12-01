from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from hashlib import sha256
from pathlib import PurePosixPath
from uuid import uuid4

from library.share_index.connector import BrokerConnector, ConnectorError, valid_path
from library.share_index.extract import PARSER_REVISION, SUPPORTED_SUFFIXES, ExtractError, extract
from library.share_index.store import Derived, IndexStore

log = logging.getLogger(__name__)
MAX_SCAN_ENTRIES = 5000
MAX_SOURCE_BYTES = 2 * 1024**3
MAX_DERIVED_BYTES = 32 * 1024**2


class RunUnavailable(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ShareIndexer:
    def __init__(
        self, store: IndexStore, connector: BrokerConnector, label: str, *, isolated_memory: bool = False,
    ) -> None:
        self.store = store
        self.connector = connector
        self.label = label
        self.isolated_memory = isolated_memory
        self._job: asyncio.Task | None = None
        self._run_id: str | None = None
        self._cleanup = asyncio.Lock()
        self._retry_after = 0.0

    def status(self) -> dict:
        return {"source_label": self.label, **self.store.status()}

    def start(self, username: str, password: str) -> dict:
        if self._cleanup.locked() or (self._job is not None and not self._job.done()):
            raise RunUnavailable("busy")
        if time.monotonic() < self._retry_after:
            raise RunUnavailable("cooldown")
        run_id = uuid4().hex
        if not self.store.begin(run_id):
            raise RunUnavailable("busy")
        self._run_id = run_id
        self._job = asyncio.create_task(self._run(run_id, username, password))
        return self.status()

    async def _run(self, run_id: str, username: str, password: str) -> None:
        try:
            async with asyncio.timeout(30 * 60):
                async with self.connector.connect(username, password) as files:
                    del username, password
                    if not self.store.phase(run_id, "scanning"):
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
                        if previous is None or previous[:2] != (digest, PARSER_REVISION):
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
                        rows.append(Derived(path, digest, item.mtime_ns, size, PARSER_REVISION, text))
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

    async def stop(self) -> None:
        async with self._cleanup:
            await self._stop_job()

    async def _stop_job(self) -> None:
        job, run_id = self._job, self._run_id
        if job is None or run_id is None:
            return
        try:
            if not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
        finally:
            if job.done():
                self._fail(run_id, "interrupted", "interrupted")

    async def clear(self) -> dict:
        # Fence publication before awaiting termination. A start during cleanup
        # is busy until the local job closes its socket. The broker owns the
        # mount; cancelling the socket read cannot acknowledge host cleanup.
        async with self._cleanup:
            self.store.clear()
            await self._stop_job()
            return self.status()
