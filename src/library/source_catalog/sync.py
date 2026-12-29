"""Owner-only incremental projections from the published inventory, not the upload vault."""
from __future__ import annotations

import asyncio
import sqlite3
from collections import Counter
from hashlib import sha256
from pathlib import Path, PurePosixPath
from uuid import uuid4

from library.share_index.connector import MAX_FILE_BYTES, SUPPORTED_SUFFIXES, is_sidecar, valid_path
from library.share_index.extract import DOCREADER_REVISION, PUBLISHED_READERS, ExtractError, extract

from .manifest import Inventory, Item, SourceUnavailable, _now

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_state(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), scope TEXT NOT NULL,
    generation TEXT, owner TEXT, last_full TEXT, last_run TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS current_source(
    path TEXT PRIMARY KEY, size INTEGER NOT NULL, modified TEXT NOT NULL,
    parser INTEGER NOT NULL, status TEXT NOT NULL, revision TEXT
);
CREATE INDEX IF NOT EXISTS source_work ON current_source(status);
CREATE TABLE IF NOT EXISTS source_revision(
    id TEXT PRIMARY KEY, path TEXT NOT NULL, digest TEXT NOT NULL, parser INTEGER NOT NULL,
    recorded TEXT NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS source_content ON source_revision(digest, parser);
"""


def _eligible(item: Item) -> str:
    name = PurePosixPath(item.path)
    if (not valid_path(item.path) or name.name.startswith('~$') or is_sidecar(item.path)
            or name.suffix.lower() not in SUPPORTED_SUFFIXES):
        return 'metadata'
    if not 0 < item.size <= MAX_FILE_BYTES:
        return 'limit'
    return 'pending'


class SourceSync:
    """Atomic inventory + work publication. A missing path loses its active revision only."""

    def __init__(self, inventory: Inventory, scope: str):
        if scope and not valid_path(scope):
            raise ValueError('Invalid body scope')
        self.inv = inventory
        self.scope = scope
        with self.inv.connection() as db:
            db.executescript(_SCHEMA)
            db.execute('INSERT OR IGNORE INTO sync_state(singleton,scope) VALUES(1,?)', (scope,))
            if db.execute('SELECT scope FROM sync_state').fetchone()[0] != scope:
                raise SourceUnavailable('Use a separate private state for a different scope')

    @classmethod
    def configured(cls, settings):
        if not settings.source_sync_enabled:
            raise SourceUnavailable('Source sync disabled')
        root = Path(settings.source_sync_root)
        home = Path(settings.library_home)
        if not home.is_absolute() or not root.is_absolute():
            raise SourceUnavailable('Absolute source and home required')
        return cls(Inventory(root, home / 'source-catalogue'), settings.source_sync_scope)

    def refresh(self, *, day: str, owner: str, cancelled=lambda: False) -> dict:
        # Claim before enumeration. A superseded background thread cannot publish.
        with self.inv.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if cancelled():
                raise SourceUnavailable('Delivery cancelled')
            db.execute('UPDATE sync_state SET owner=?,error=NULL', (owner,))
            full = db.execute('SELECT last_full FROM sync_state').fetchone()[0] != day
        counts = Counter()

        def publish(db, generation):
            if cancelled() or db.execute('SELECT owner FROM sync_state').fetchone()[0] != owner:
                raise SourceUnavailable('Delivery lost')
            if not db.execute('SELECT 1 FROM items WHERE generation=? LIMIT 1', (generation,)).fetchone():
                raise SourceUnavailable('Empty source; check mount')
            if self.scope:
                self._plan(db, generation, full, counts)
            db.execute('''UPDATE sync_state SET generation=?,last_full=?,last_run=?,owner=NULL,error=NULL''',
                       (generation, day, _now()))

        try:
            result = self.inv.refresh(publish=publish)
        except Exception:
            with self.inv.connection() as db:
                db.execute("UPDATE sync_state SET error='scan_failed',owner=NULL WHERE owner=?", (owner,))
            raise
        return {**result, 'full': full, **counts}

    def _plan(self, db: sqlite3.Connection, generation: str, full: bool, counts: Counter) -> None:
        if not db.execute('SELECT 1 FROM items WHERE generation=? AND path=? AND directory=1',
                          (generation, self.scope)).fetchone():
            raise SourceUnavailable('Scope unavailable')
        # The diff alone is insufficient after a crash or a missed processing cycle.
        counts['suspended'] = db.execute('''DELETE FROM current_source AS c WHERE NOT EXISTS
            (SELECT 1 FROM items i WHERE i.generation=? AND i.path=c.path AND i.directory=0)''',
            (generation,)).rowcount
        rows = db.execute('''SELECT i.path,i.size,i.modified,c.status,c.parser,c.size,c.modified
            FROM items i LEFT JOIN current_source c ON i.path=c.path
            WHERE i.generation=? AND i.directory=0 AND i.path>=? AND i.path<?''',
            (generation, self.scope + '/', self.scope + '0'))
        changes = []
        for path, size, stamp, state, parser, old_size, old_stamp in rows:
            retire_sidecar = state != 'metadata' and is_sidecar(path)
            if (old_size, old_stamp) == (size, stamp) and not retire_sidecar:
                # Do not silently queue a full reparse when the parser changes.
                # Retrieval verifies compatible published rows against the live original.
                if parser != DOCREADER_REVISION and state != 'pending':
                    counts['kept'] += 1
                    continue
                # Catch replacements preserving both size and mtime once per local day.
                verify = full and state in {'ready', 'no_text', 'encrypted', 'long', 'parse'}
                if parser == DOCREADER_REVISION and state != 'unavailable' and not verify:
                    counts['kept'] += 1
                    continue
            status = _eligible(Item(path, False, size, int(stamp)))
            counts[status] += 1
            changes.append((path, size, stamp, DOCREADER_REVISION, status))
        # Clear old pointers immediately, even if extraction of the replacement later fails.
        db.executemany('''INSERT INTO current_source(path,size,modified,parser,status) VALUES(?,?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET size=excluded.size,modified=excluded.modified,
            parser=excluded.parser,status=excluded.status,revision=NULL''', changes)

    def _current(self, db) -> str:
        row = db.execute('''SELECT s.generation FROM sync_state s JOIN binding b
            ON s.generation=b.published WHERE b.pending IS NULL AND s.owner IS NULL
            AND s.error IS NULL AND s.scope=? AND b.root=?''', (self.scope, self.inv.binding)).fetchone()
        if not row:
            raise SourceUnavailable('No current verified scan')
        return row[0]

    def status(self) -> dict:
        with self.inv.connection() as db:
            db.execute('BEGIN')
            row = db.execute('''SELECT s.last_full,s.last_run,s.error,s.generation,b.pending,
                b.published,s.owner FROM sync_state s CROSS JOIN binding b''').fetchone()
            current = bool(row[3] and row[3] == row[5] and not (row[4] or row[6] or row[2]))
            return {'current': current, 'last_full': row[0], 'last_run': row[1], 'error': row[2],
                    'counts': dict(db.execute('''SELECT CASE WHEN parser NOT IN (?,?) AND status NOT IN ('pending','metadata')
                        THEN 'legacy' ELSE status END AS kind,count(*) FROM current_source GROUP BY kind''',
                        PUBLISHED_READERS)),
                    'history': db.execute('SELECT count(*) FROM source_revision').fetchone()[0],
                    'delta': dict(db.execute('SELECT status,count(*) FROM changes GROUP BY status'))}

    def _next(self):
        with self.inv.connection() as db:
            db.execute('BEGIN')
            generation = self._current(db)
            row = db.execute("SELECT path,size,modified FROM current_source WHERE status='pending' LIMIT 1").fetchone()
            if row is None:
                return None
            if not self.scope or not row[0].startswith(self.scope + '/'):
                raise SourceUnavailable('Entry outside configured scope')
            return generation, Item(row[0], False, row[1], int(row[2]))

    def _existing(self, path, digest):
        # Reuse text only after a fresh authorized read. Never transfer source identity.
        suffix = PurePosixPath(path).suffix.lower()
        with self.inv.connection() as db:
            return db.execute('''SELECT id,status,path,body,parser FROM source_revision
                WHERE digest=? AND parser=? AND lower(substr(path,?))=?
                AND status NOT IN ('parse','limit') ORDER BY (path=?) DESC LIMIT 1''',
                (digest, DOCREADER_REVISION, -len(suffix), suffix, path)).fetchone()

    def _finish(self, generation, item, status, digest, body, revision, cancelled, parser):
        with self.inv.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if cancelled() or generation != self._current(db):
                raise SourceUnavailable('Refresh superseded this extraction')
            if digest and not revision:
                revision = uuid4().hex
                db.execute('INSERT INTO source_revision VALUES(?,?,?,?,?,?,?)',
                           (revision, item.path, digest, parser, _now(), status, body))
            if not db.execute('''UPDATE current_source SET status=?,revision=?,parser=?
                WHERE path=? AND status='pending' AND size=? AND modified=?''',
                (status, revision, parser, item.path, item.size, str(item.modified))).rowcount:
                raise SourceUnavailable('Extraction no longer pending')

    async def derive_one(self, *, cancelled=lambda: False) -> str | None:
        work = await asyncio.to_thread(self._next)
        if not work:
            return None
        generation, item = work
        parser = DOCREADER_REVISION
        digest = revision = None
        body = ''
        try:
            data = await asyncio.to_thread(self.inv.read, item, MAX_FILE_BYTES)
            digest = sha256(data).hexdigest()
            previous = await asyncio.to_thread(self._existing, item.path, digest)
            if previous:
                existing, status, old_path, body, parser = previous
                if old_path == item.path:
                    revision = existing
            else:
                try:
                    body = await extract(item.path, data, source_sync=True)
                    status = 'ready' if body else 'no_text'
                except ExtractError as err:
                    status = err.code
            await asyncio.to_thread(self.inv.check_item, item)
        except (OSError, SourceUnavailable):
            status, digest, revision, body = 'unavailable', None, None, ''
        await asyncio.to_thread(self._finish, generation, item, status, digest, body, revision, cancelled, parser)
        return status

    async def retry_word_images(self) -> dict[str, int]:
        """Repair v2 header/footer failures only, without refreshing or draining other work."""
        if not self.scope:
            raise SourceUnavailable('No configured body scope')
        with self.inv.connection() as db:
            db.execute('BEGIN')
            generation = self._current(db)
            rows = db.execute('''SELECT c.path,c.size,c.modified,c.revision,r.digest
                FROM current_source c JOIN source_revision r ON c.revision=r.id AND c.path=r.path
                WHERE c.path>=? AND c.path<? AND c.parser=2 AND r.parser=2
                AND c.status='parse' AND r.status='parse' AND lower(substr(c.path,-5))='.docx' ''',
                (self.scope + '/', self.scope + '0')).fetchall()
        counts = Counter(candidates=len(rows))
        for path, size, stamp, prior, digest in rows:
            item = Item(path, False, size, int(stamp))
            try:
                data = await asyncio.to_thread(self.inv.read, item, MAX_FILE_BYTES)
                if sha256(data).hexdigest() != digest:
                    counts['changed'] += 1
                    continue
                body = await extract(path, data, source_sync=True, repair_only=True)
                await asyncio.to_thread(self.inv.check_item, item)
            except ExtractError as exc:
                counts[exc.code] += 1
                continue
            except (OSError, SourceUnavailable):
                counts['unavailable'] += 1
                continue
            status = 'ready' if body else 'no_text'
            with self.inv.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                if generation != self._current(db):
                    raise SourceUnavailable('Retry superseded by a refresh')
                new = uuid4().hex
                if not db.execute('''UPDATE current_source SET status=?,revision=?,parser=?
                    WHERE path=? AND status='parse' AND revision=? AND parser=2''',
                    (status, new, DOCREADER_REVISION, path, prior)).rowcount:
                    raise SourceUnavailable('Original revision is no longer current')
                db.execute('INSERT INTO source_revision VALUES(?,?,?,?,?,?,?)',
                           (new, path, digest, DOCREADER_REVISION, _now(), status, body))
            counts[status] += 1
        return dict(counts)

    def find(self, term: str, *, project: str | None = None) -> list[str]:
        """Optionally restrict lookup to one exact child directory before ranking hits."""
        if project is not None and (not valid_path(project) or '/' in project):
            raise ValueError('Specify one project directory')
        if not term.strip() or not self.scope:
            return []
        scope = self.scope if project is None else f'{self.scope}/{project}'
        prefix = scope + '/'
        with self.inv.connection() as db:
            db.execute('BEGIN')
            generation = self._current(db)
            rows = db.execute('''SELECT c.path,c.size,c.modified,r.digest FROM current_source c
                JOIN source_revision r ON c.revision=r.id AND c.path=r.path
                WHERE c.path>=? AND c.path<? AND c.status='ready'
                AND c.parser IN (?,?) AND r.parser=c.parser AND r.status='ready'
                AND instr(r.body,?)>0 ORDER BY c.path''', (prefix, scope + '0', *PUBLISHED_READERS, term)).fetchall()
        # Do not hold the SQLite read lock during network reads.
        hits = []
        for path, size, stamp, digest in rows:
            if not path.startswith(prefix):
                continue
            try:
                data = self.inv.read(Item(path, False, size, int(stamp)), MAX_FILE_BYTES)
            except (OSError, SourceUnavailable):
                continue
            if sha256(data).hexdigest() == digest:
                hits.append(path)
            if len(hits) == 25:
                break
        self.inv.require_current(generation)
        return hits
