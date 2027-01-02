"""Bounded derived-only work on a published private catalogue. No mirror or agent writes."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath

from library.document_revisions._weknora_worker import WEKNORA_COMMIT

from . import publication
from .connector import BodyScope, CatalogueSession, ConnectorError, is_sidecar, valid_path
from .content import initialize_content
from .extract import (
    DOCREADER_REVISION, MAX_BODY_BYTES, MAX_TEXT_BYTES, PUBLISHED_READERS, ExtractError, extract,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Plan:
    scope: BodyScope
    project: str | None = None
    workers: int = 1
    incremental: bool = False

    def __post_init__(self):
        if type(self.incremental) is not bool:
            raise ValueError("Invalid incremental mode")
        if type(self.workers) is not int or not 1 <= self.workers <= 4:
            raise ValueError("Invalid extraction parallelism")

    @classmethod
    def read(cls, filename: str):
        raw = json.loads(Path(filename).read_text(encoding="utf-8"))
        scope = BodyScope(raw["root"], tuple(raw["branches"]))
        project = raw["project"]
        if project is not None and (not valid_path(project) or "/" in project):
            raise ValueError("Invalid project selector")
        return cls(scope, project, raw.get("workers", 1), raw.get("incremental", False))

    def accepts(self, path, size):
        return self.scope.accepts(path, size) and (
            self.project is None or path.startswith(self.scope.root + "/" + self.project + "/")
        )

    @property
    def key(self):
        # The scope controls visibility. The reader pin only controls new work.
        return json.dumps([self.scope.root, self.scope.branches, self.project])

    def adopt_scope(self, db):
        # Match the entire historical key. Changing scope still requires reconciliation.
        for commit, revision in (
            ("71c32af9273482e0dad013d0e3bea2f4d719516c", 4),
            (WEKNORA_COMMIT, DOCREADER_REVISION),
        ):
            old = json.dumps([self.scope.root, self.scope.branches, self.project, commit, revision])
            db.execute("UPDATE directory_cursor SET policy=? WHERE policy=?", (self.key, old))
            db.execute("UPDATE body_plan SET policy=? WHERE policy=?", (self.key, old))
        db.execute("""UPDATE body_job SET parser=?,attempts=0,digest=NULL,reused=0
            WHERE status='pending' AND parser!=? AND EXISTS (SELECT 1 FROM body_plan WHERE policy=?)""",
            (DOCREADER_REVISION, DOCREADER_REVISION, self.key))


class BodyQueue:
    def __init__(self, store, plan):
        self.store = store
        self.plan = plan
        self.ocr = None
        self.active = 0
        self.peak = 0
        self.batches = 0
        self.during_scan = 0
        self.processed = 0
        self.read_bytes = 0
        self.read_seconds = 0.0
        self.started = time.monotonic()
        with self.store._transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS body_plan(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    generation TEXT, policy TEXT, updated REAL, error TEXT);
                INSERT OR IGNORE INTO body_plan(singleton) VALUES(1);
                CREATE TABLE IF NOT EXISTS body_job(path TEXT PRIMARY KEY, size INTEGER NOT NULL,
                    modified TEXT NOT NULL, parser INTEGER NOT NULL, status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0, digest TEXT, reused INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS body_pending ON body_job(status,attempts);
                CREATE INDEX IF NOT EXISTS body_digest ON body_job(digest, parser);
            """)
            initialize_content(db)
            # Fresh edits in an already inspected directory should not wait for
            # the initial backlog. Keep this hint separate from extraction attempts.
            db.executescript("""
                CREATE TABLE IF NOT EXISTS body_edits(path TEXT PRIMARY KEY);
                CREATE TRIGGER IF NOT EXISTS edit_done AFTER UPDATE OF status ON body_job
                WHEN new.status!='pending' BEGIN
                    DELETE FROM body_edits WHERE path=new.path;
                END;
                CREATE TRIGGER IF NOT EXISTS edit_removed AFTER DELETE ON body_job BEGIN
                    DELETE FROM body_edits WHERE path=old.path;
                END;
            """)
            if os.getenv('LIBRARY_PRIVATE_OCR_QUEUE') == '1':
                from .ocr_queue import Completion, initialize

                initialize(db)
                self.ocr = Completion(self)
            else:
                db.execute("BEGIN IMMEDIATE")
            publication.initialize(db)
            self.plan.adopt_scope(db)
            # Unchanged paths never reappear in a delta. Retire just their derived
            # jobs, without changing the plan key or invalidating unrelated clues.
            candidates = db.execute("SELECT path FROM body_job WHERE instr(path, '/._') > 0")
            sidecars = [(path,) for (path,) in candidates if is_sidecar(path)]
            db.executemany("DELETE FROM body_job WHERE path=?", sidecars)

    @staticmethod
    def clear(db):
        db.execute("DELETE FROM documents")
        db.execute("DELETE FROM body_job")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='body_content'").fetchone():
            db.execute("DELETE FROM body_content")
        db.execute("UPDATE body_plan SET generation=NULL,policy=NULL,updated=NULL,error=NULL")

    def reconcile(self, scan_id=None):
        with self.store._transaction() as db:
            # A full scope can have more path metadata than the private tmpfs holds.
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT b.published,p.generation,p.policy FROM binding b, body_plan p,state s
                WHERE b.root=? AND s.source=? AND b.published IS NOT NULL
                AND ((? IS NULL AND s.phase='succeeded') OR (s.phase='scanning' AND s.run_id=?))""",
                ("broker:" + self.store.source, self.store.source, scan_id, scan_id),
            ).fetchone()
            if not row:
                return None
            gen, old, policy = row
            if old != gen or policy != self.plan.key:
                if scan_id is not None:
                    return None
                self.plan_jobs(db, gen)
            return gen

    def plan_jobs(self, db, gen):
        # Reconcile against the complete generation even after a missed cycle. Only
        # metadata is read here. Keep unchanged successful rows and their FTS entries.
        root = self.plan.scope.root
        if self.plan.project:
            root += "/" + self.plan.project
        db.execute(
            "CREATE TEMP TABLE IF NOT EXISTS eligible(path TEXT PRIMARY KEY,size INTEGER,modified TEXT,parser INTEGER) WITHOUT ROWID"
        )
        db.execute("DELETE FROM eligible")
        rows = db.execute(
            """SELECT path,size,modified FROM items WHERE generation=? AND directory=0
                         AND path>=? AND path<?""",
            (gen, root + "/", root + "0"),
        )
        db.executemany(
            "INSERT INTO eligible VALUES(?,?,?,?)",
            ((path, n, m, DOCREADER_REVISION) for path, n, m in rows if self.plan.accepts(path, n)),
        )
        db.execute("""DELETE FROM body_job WHERE NOT EXISTS (SELECT 1 FROM eligible e
            WHERE e.path=body_job.path AND e.size=body_job.size AND e.modified=body_job.modified)""")
        # Switch only work that has not run. Existing publications keep their provenance.
        db.execute(
            """UPDATE body_job SET parser=?, attempts=0, digest=NULL, reused=0
            WHERE status='pending' AND parser!=?""",
            (DOCREADER_REVISION, DOCREADER_REVISION),
        )
        db.execute("""INSERT OR IGNORE INTO body_job(path,size,modified,parser,status)
                    SELECT path,size,modified,parser,'pending' FROM eligible""")
        db.execute(
            "UPDATE body_job SET status='pending' WHERE status IN ('unavailable','parse') AND attempts<2 AND parser=?",
            (DOCREADER_REVISION,),
        )
        db.execute(
            "UPDATE body_plan SET generation=?,policy=?,updated=?,error=NULL",
            (gen, self.plan.key, time.time()),
        )

    def apply_changes(self, db, generation):
        """Apply a confirmed slice in the same transaction as its source changes."""
        if not db.execute(
            "SELECT 1 FROM body_plan WHERE generation=? AND policy=?", (generation, self.plan.key)
        ).fetchone():
            self.plan_jobs(db, generation)
            return
        db.execute("DELETE FROM body_job WHERE path IN (SELECT path FROM changes)")
        changed = db.execute(
            """SELECT i.path,i.size,i.modified FROM changes c CROSS JOIN items i
            WHERE i.generation=? AND i.path=c.path AND i.directory=0""",
            (generation,),
        )
        db.executemany(
            "INSERT INTO body_job(path,size,modified,parser,status) VALUES(?,?,?,?,'pending')",
            (
                (path, size, stamp, DOCREADER_REVISION)
                for path, size, stamp in changed
                if self.plan.accepts(path, size)
            ),
        )
        db.execute(
            """UPDATE body_job SET status='pending' WHERE status IN ('unavailable','parse')
            AND attempts<2 AND parser=? AND path IN (SELECT path FROM verified_files)""",
            (DOCREADER_REVISION,),
        )
        db.execute("""INSERT OR IGNORE INTO body_edits(path)
            SELECT c.path FROM changes c CROSS JOIN verified_files f CROSS JOIN body_job j
            WHERE f.path=c.path AND f.known_parent AND j.path=c.path AND j.status='pending'""")

    def status(self):
        with self.store._transaction() as db:
            result = dict(db.execute("SELECT updated,error FROM body_plan").fetchone())
            result["counts"] = dict(
                db.execute(
                    """SELECT CASE WHEN parser NOT IN (?,?) AND status!='pending' THEN 'legacy'
                    ELSE status END AS kind,count(*) FROM body_job GROUP BY kind""",
                    PUBLISHED_READERS,
                )
            )
            result["unique_texts"] = db.execute(
                """SELECT count(*) FROM body_content c WHERE c.parser IN (?,?)
                   AND EXISTS (SELECT 1 FROM body_job j WHERE j.digest=c.digest
                       AND j.parser=c.parser AND j.status='ready'
                       AND lower(substr(j.path,-length(c.suffix)))=c.suffix)""", PUBLISHED_READERS
            ).fetchone()[0]
            result["pending_edits"] = db.execute("SELECT count(*) FROM body_edits").fetchone()[0]
            result["reused"] = db.execute(
                "SELECT coalesce(sum(reused),0) FROM body_job WHERE parser IN (?,?)", PUBLISHED_READERS
            ).fetchone()[0]
            result["stage"] = "pilot" if self.plan.project else "full"
            if self.ocr:
                from .ocr_queue import status

                result['ocr'] = dict(status(db), active=self.ocr.active, error=self.ocr.error)
            result["runtime"] = dict(
                workers=self.plan.workers,
                active=self.active,
                peak=self.peak,
                batches=self.batches,
                processed=self.processed,
                during_scan=self.during_scan,
                seconds=round(time.monotonic() - self.started, 1),
                read_bytes=self.read_bytes,
                read_seconds=round(self.read_seconds, 2),
            )
            return result

    def fail(self, code):
        with self.store._transaction() as db:
            db.execute("UPDATE body_plan SET error=?", (code,))

    def batch(self, scan_id=None):
        generation = self.reconcile(scan_id)
        if not generation:
            return None
        with self.store._transaction() as db:
            rows = db.execute(
                "SELECT path,size,modified FROM body_job WHERE status='pending' AND attempts=0 ORDER BY rowid LIMIT 96"
            ).fetchall()
            if self.plan.incremental and rows:
                edits = db.execute("""SELECT j.path,j.size,j.modified FROM body_edits e
                    CROSS JOIN body_job j WHERE j.path=e.path AND j.status='pending' AND j.attempts=0
                    ORDER BY e.rowid LIMIT 48""").fetchall()
                if edits:
                    # Alternate so even a short batch advances both queues.
                    ordered = {}
                    for i, row in enumerate(rows):
                        if i < len(edits):
                            ordered[edits[i][0]] = edits[i]
                        ordered[row[0]] = row
                    rows = list(ordered.values())[:96]
            if not rows and scan_id is None:
                # Keep retries separate so two 1 GiB workers fit under the
                # private service's 3 GiB cap. Never wait for a second wave.
                rows = db.execute(
                    "SELECT path,size,modified FROM body_job WHERE status='pending' "
                    "AND attempts>0 ORDER BY attempts,rowid LIMIT ?", (min(self.plan.workers, 2),)
                ).fetchall()
            if not rows and scan_id is None:
                rows = publication.batch(db)
        if not rows:
            return None
        return generation, rows

    def cached(self, key):
        digest, parser, suffix = key
        with self.store._transaction() as db:
            row = db.execute(
                """SELECT j.status,d.text FROM body_job j LEFT JOIN body_content d
                ON d.digest=j.digest AND d.parser=j.parser AND d.suffix=?
                WHERE j.digest=? AND j.parser=? AND lower(substr(j.path,?))=?
                AND j.status IN ('ready','no_text','encrypted','long') LIMIT 1""",
                (suffix, digest, parser, -len(suffix), suffix),
            ).fetchone()
        if row and (row[0] != "ready" or row[1]):
            return row[0], row[1] or ""
        return None

    async def _parse(self, slots, path, data, isolated_memory, *, recovery=False):
        async with slots:
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                body = await extract(path, data, isolated_memory=isolated_memory, source_sync=True,
                                     recovery=recovery)
                return ("ready" if body else "no_text"), body
            except ExtractError as exc:
                if exc.code == "limit":
                    retry = isolated_memory and not recovery and exc.reason in {
                        "memory", "timeout", "cpu", "killed",
                    }
                    log.info("Private reader limit reason=%s recovery=%s retry=%s",
                             exc.reason or "unknown", recovery, retry)
                    if retry:
                        # Publish the attempt only after the broker releases the mount.
                        # The scheduler reserves attempts>0 for a separate protected wave.
                        return "pending", ""
                return exc.code, ""
            finally:
                self.active -= 1

    async def collect(
        self,
        session: CatalogueSession,
        work,
        deadline,
        isolated_memory,
        released: asyncio.Event | None = None,
    ):
        """One ordered wire reader feeds a bounded set of isolated parser processes."""
        generation, rows = work
        recovery = False
        if isolated_memory and released is None and 0 < len(rows) <= min(self.plan.workers, 2):
            with self.store._transaction() as db:
                recovery = all(db.execute(
                    "SELECT 1 FROM body_job WHERE path=? AND size=? AND modified=? "
                    "AND status='pending' AND attempts>0 AND parser=?",
                    (path, size, stamp, DOCREADER_REVISION),
                ).fetchone() for path, size, stamp in rows)
        slots = asyncio.Semaphore(min(2, self.plan.workers) if recovery else self.plan.workers)
        tasks = {}
        sources = []
        read_bytes = 0
        read_seconds = 0.0
        derived = 0
        sizes = {}
        child_cap = MAX_BODY_BYTES if isolated_memory else MAX_TEXT_BYTES
        # During a listing, prefetch only a short slice and return the broker to
        # enumeration. Bound the tail to three worker waves during scans, one otherwise.
        max_pending = self.plan.workers * (3 if released is not None else 1)
        try:
            for path, size, stamp in rows:
                while True:
                    pending = []
                    for k, task in tasks.items():
                        if not task.done():
                            pending.append(task)
                        elif k not in sizes:
                            sizes[k] = len(task.result()[1].encode("utf8"))
                    # Reserve once per distinct child. The next read could be a
                    # cached OCR transcript, even for a smaller local reader.
                    reserved = derived + sum(sizes.values()) + len(pending) * child_cap
                    fits = reserved + MAX_BODY_BYTES <= 8 * 1024**2
                    if (fits and len(pending) < max_pending) or not pending or released is not None:
                        break
                    await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if not fits or len(pending) >= max_pending:
                    break
                if time.monotonic() >= deadline or (
                    released is not None and read_bytes + size > 96 * 1024**2
                ):
                    break
                if not self.plan.accepts(path, size):
                    raise ConnectorError("source_read")
                started = time.monotonic()
                data = await session.read_selected(path, size, int(stamp))
                read_seconds += time.monotonic() - started
                if data is None:
                    sources.append((path, size, stamp, None, False, ("unavailable", "")))
                    continue
                read_bytes += len(data)
                digest = sha256(data).hexdigest()
                key = (digest, DOCREADER_REVISION, PurePosixPath(path).suffix.lower())
                cached = None if key in tasks else self.cached(key)
                if cached:
                    derived += len(cached[1].encode("utf8"))
                reused = cached is not None or key in tasks
                if not reused:
                    tasks[key] = asyncio.create_task(
                        self._parse(slots, path, data, isolated_memory, recovery=recovery)
                    )
                del data
                sources.append((path, size, stamp, key, reused, cached))
            # Release the mount as soon as all reads are acknowledged. Parsers
            # can finish in memory while the next catalogue slice is running.
            await session.finish()
            if released is not None:
                released.set()
            if tasks:
                await asyncio.gather(*tasks.values())
            complete = []
            for path, size, stamp, key, reused, cached in sources:
                state, body = cached or tasks[key].result()
                complete.append((path, size, stamp, key[0] if key else None, state, body, reused))
            return generation, complete, read_bytes, read_seconds
        finally:
            for task in tasks.values():
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks.values(), return_exceptions=True)

    def publish(self, result, scan_id=None):
        generation, complete, read_bytes, read_seconds = result
        with self.store._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                """SELECT 1 FROM body_plan p,binding b,state s,saved_grant g
                WHERE p.generation=b.published AND p.generation=? AND p.policy=? AND s.source=?
                AND b.root=? AND g.state='active'
                AND ((? IS NULL AND s.phase='succeeded') OR (s.phase='scanning' AND s.run_id=?))""",
                (
                    generation,
                    self.plan.key,
                    self.store.source,
                    "broker:" + self.store.source,
                    scan_id,
                    scan_id,
                ),
            ).fetchone():
                raise ConnectorError("interrupted")
            for path, size, stamp, digest, status, body, reused in complete:
                if not db.execute(
                    """UPDATE body_job SET status=CASE WHEN ?='pending' AND attempts>0
                        THEN 'limit' ELSE ? END,digest=?,reused=?,attempts=attempts+1
                    WHERE status='pending' AND path=? AND size=? AND modified=? AND parser=?""",
                    (status, status, digest, reused, path, size, stamp, DOCREADER_REVISION),
                ).rowcount:
                    if scan_id is not None:
                        raise ConnectorError("interrupted")
                    publication.stage(db, self, path, size, stamp, digest, status, body)
                    continue
                if status == "ready":
                    db.execute(
                        """INSERT INTO body_content(digest,parser,suffix,text) VALUES (?,?,?,?)
                        ON CONFLICT(digest,parser,suffix) DO NOTHING""",
                        (digest, DOCREADER_REVISION, PurePosixPath(path).suffix.lower(), body),
                    )
                if self.ocr and status in ('no_text', 'ready') and path.lower().endswith('.pdf'):
                    db.execute('INSERT OR IGNORE INTO body_ocr(digest,parser) VALUES(?,?)',
                               (digest, DOCREADER_REVISION))
            db.execute("UPDATE body_plan SET error=NULL,updated=?", (time.time(),))
        self.batches += 1
        self.processed += len(complete)
        if scan_id is not None:
            self.during_scan += len(complete)
        self.read_bytes += read_bytes
        self.read_seconds += read_seconds

    def matches(self, query):
        path_filter, _, query = query.rpartition("::")
        with self.store._transaction() as db:
            db.execute("BEGIN")
            # A canonical project/region/stage/format prefix is a structural
            # scope, not a substring (P2 must not match P20 or another parent).
            from .question import QuestionScope

            scope = QuestionScope.parse(path_filter)
            scoped = bool(scope.label()) and path_filter.strip().casefold() == scope.label().casefold()
            if scoped and scope.ambiguous:
                return []
            if scoped:
                db.create_function("in_question_scope", 1, scope.matches_path)
            matches = self.match_ids(db, query, "" if scoped else path_filter, scoped=scoped)
            hints = self.locations(db, (query,), matches)
        return [dict(id=path, path=path, excerpt=hint) for path, hint in hints.items()]

    def match_ids(
        self, db, query: str, path_filter: str = "", *, scoped: bool = False,
        prefer_title: str | None = None, alternatives: tuple[str, ...] = (),
    ) -> dict[str, int]:
        """Rank authorized current paths in the caller's read snapshot."""
        query = query.strip()
        if len(query) < 3:
            return {}
        phrase = ' OR '.join(
            'text : "' + term.replace('"', '""') + '"' for term in (query, *alternatives)
        )
        path_filter = path_filter.strip()
        bounds = "AND in_question_scope(j.path)" if scoped else ""
        # Prefer the named document before truncation. Only the requested
        # topic participates in FTS and physical-page location.
        ordering = "(instr(lower(j.path),lower(?))>0) DESC, " if prefer_title else ""
        priority = (prefer_title,) if prefer_title else ()
        # Keep FTS ahead of the path tables even before SQLite has statistics.
        # Check the current item and grant for each match before applying LIMIT.
        rows = db.execute(
            f"""SELECT j.path,d.id FROM binding b
            JOIN body_plan p ON p.generation=b.published AND p.policy=?
            JOIN saved_grant g ON g.state='active'
            CROSS JOIN content_fts
            CROSS JOIN body_content d ON d.id=content_fts.rowid
            CROSS JOIN body_job j ON j.digest=d.digest AND j.parser=d.parser AND j.status='ready'
                AND lower(substr(j.path,-length(d.suffix)))=d.suffix
            CROSS JOIN items i ON i.generation=b.published AND i.path=j.path AND i.size=j.size AND i.modified=j.modified
            WHERE b.root=? AND i.directory=0 AND j.parser IN (?,?) AND content_fts MATCH ?
            AND (?='' OR instr(lower(j.path),lower(?))) {bounds} ORDER BY {ordering}rank, j.path LIMIT 25""",
            (self.plan.key, "broker:" + self.store.source, *PUBLISHED_READERS, phrase,
             path_filter, path_filter, *priority),
        )
        return dict(rows)

    def locations(
        self, db, terms: tuple[str, ...], matches: dict[str, int], *, page_first: bool = False,
    ) -> dict[str, str]:
        """Locate the phrase in selected documents. Return hints only."""
        locations = {}
        checked = set()
        if self.ocr and matches:
            from .ocr_queue import pages

            folded = [term.strip().casefold() for term in terms if len(term.strip()) >= 3]
            for path, key in matches.items():
                if key in checked or not path.lower().endswith('.pdf'):
                    continue
                checked.add(key)
                text = db.execute('SELECT text FROM body_content WHERE id=?', (key,)).fetchone()[0]
                try:
                    found = []
                    for number, value in pages(text).items():
                        page = value.casefold()
                        if any(term in page for term in folded):
                            found.append(str(number))
                            if len(found) == 6:
                                break
                except ExtractError:
                    continue
                if found:
                    locations[key] = '正文匹配 · 第 ' + '、'.join(found) + ' 页'
        paths = sorted(matches, key=lambda path: matches[path] not in locations) if page_first else matches
        return {path: locations.get(matches[path], '正文匹配') for path in paths}
