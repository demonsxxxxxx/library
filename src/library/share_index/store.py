from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


@dataclass(frozen=True)
class Derived:
    path: str
    digest: str
    mtime_ns: int
    size: int
    revision: int
    text: str | None  # None is an unchanged reference, not a stored document.


class IndexStore:
    _catalogue = False

    def __init__(self, directory: Path, source: str) -> None:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / "index.sqlite3"
        self.source = source
        self._initialize()

    @contextmanager
    def _transaction(self, *, timeout: float = 2):
        db = sqlite3.connect(self.path, timeout=timeout)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _initialize(self) -> None:
        with self._transaction() as db:
            # A text-mode restart must not re-use a catalogue's saved grant.
            if not self._catalogue and db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='catalogue_status'"
            ).fetchone():
                raise ValueError("Use a separate private directory for the text index")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS state (
                    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                    source TEXT NOT NULL, run_id TEXT, phase TEXT NOT NULL, error TEXT,
                    last_success TEXT, indexed INTEGER NOT NULL DEFAULT 0,
                    unchanged INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS saved_grant (
                    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                    envelope BLOB NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('active','paused','blocked')),
                    due REAL, CHECK((state='active') = (due IS NOT NULL))
                );
                CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE,
                    digest TEXT NOT NULL, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL,
                    revision INTEGER NOT NULL, text TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS body_fts USING fts5(
                    path, text, content='documents', content_rowid='rowid', tokenize='trigram'
                );
                CREATE TRIGGER IF NOT EXISTS body_add AFTER INSERT ON documents BEGIN
                    INSERT INTO body_fts(rowid, path, text) VALUES(new.rowid, new.path, new.text);
                END;
                CREATE TRIGGER IF NOT EXISTS body_remove AFTER DELETE ON documents BEGIN
                    INSERT INTO body_fts(body_fts, rowid, path, text)
                    VALUES('delete', old.rowid, old.path, old.text);
                END;
                CREATE TRIGGER IF NOT EXISTS body_update AFTER UPDATE OF text ON documents BEGIN
                    INSERT INTO body_fts(body_fts, rowid, path, text)
                    VALUES('delete', old.rowid, old.path, old.text);
                    INSERT INTO body_fts(rowid, path, text) VALUES(new.rowid, new.path, new.text);
                END;
            """)
            db.execute("INSERT OR IGNORE INTO state(singleton,source,phase) VALUES(1,?,'idle')", (self.source,))
            # Rebinding discards the previous current generation, rather than exposing
            # old paths under the new source identity.
            if not self._bound(db):
                db.execute("PRAGMA secure_delete=ON")
                db.execute("DELETE FROM saved_grant")
                db.execute("DELETE FROM documents")
                db.execute("""
                    UPDATE state SET source=?, run_id=NULL, phase='idle', error=NULL,
                        last_success=NULL, indexed=0, unchanged=0, skipped=0
                """, (self.source,))
        self.interrupt_unfinished()

    def interrupt_unfinished(self) -> None:
        with self._transaction() as db:
            db.execute("""
                UPDATE state SET phase='interrupted', error='interrupted', run_id=NULL
                WHERE source=? AND phase IN ('connecting','scanning','publishing')
            """, (self.source,))

    def _bound(self, db) -> bool:
        return db.execute("SELECT source FROM state WHERE singleton=1").fetchone()[0] == self.source

    def status(self) -> dict:
        with self._transaction() as db:
            row = db.execute("""
                SELECT phase,error,last_success,indexed,unchanged,skipped FROM state WHERE source=?
            """, (self.source,)).fetchone()
            if row is None:
                raise RuntimeError("share index binding changed")
            return dict(row)

    def grant_status(self) -> tuple[str, float | None]:
        with self._transaction() as db:
            row = db.execute("""
                SELECT g.state,g.due FROM saved_grant g JOIN state s ON s.source=?
            """, (self.source,)).fetchone()
            return (row[0], row[1]) if row else ("empty", None)

    def reserve_grant(self) -> bytes | None:
        # Fence BEFORE trying AD, even if the process dies before the broker
        # reports a denial. A verified connection is required to re-arm it.
        with self._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._bound(db):
                raise RuntimeError("share index binding changed")
            row = db.execute("SELECT envelope FROM saved_grant WHERE state!='blocked'").fetchone()
            if not row:
                return None
            db.execute("UPDATE saved_grant SET state='blocked',due=NULL")
            return row[0]

    def activate_grant(self, run_id: str, envelope: bytes, due: float) -> bool:
        with self._transaction() as db:
            return self._activate_grant(db, run_id, envelope, due)

    def _activate_grant(self, db: sqlite3.Connection, run_id: str, envelope: bytes, due: float) -> bool:
        db.execute("PRAGMA secure_delete=ON")
        return db.execute("""
            INSERT INTO saved_grant(singleton,envelope,state,due)
            SELECT 1,?,'active',? FROM state WHERE source=? AND run_id=? AND phase='scanning'
            ON CONFLICT(singleton) DO UPDATE SET
                envelope=excluded.envelope,state=excluded.state,due=excluded.due
        """, (envelope, due, self.source, run_id)).rowcount == 1

    def pause_grant(self, *, revoke: bool = False, run_id: str | None = None) -> None:
        with self._transaction() as db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            if not self._bound(db):
                raise RuntimeError("share index binding changed")
            # A late broker ready must not be able to restore a revoked grant.
            # Fence the active run and its authorization in the same commit.
            if run_id is not None:
                db.execute("""
                    UPDATE state SET phase='interrupted',error='interrupted',run_id=NULL
                    WHERE run_id=? AND phase IN ('connecting','scanning','publishing')
                """, (run_id,))
            if revoke:
                db.execute("DELETE FROM saved_grant")
            else:
                db.execute("UPDATE saved_grant SET state='paused',due=NULL WHERE state='active'")

    def begin(self, run_id: str) -> bool:
        with self._transaction() as db:
            return db.execute("""
                UPDATE state SET run_id=?,phase='connecting',error=NULL,indexed=0,unchanged=0,skipped=0
                WHERE source=? AND phase NOT IN ('connecting','scanning','publishing')
            """, (run_id, self.source)).rowcount == 1

    def phase(self, run_id: str, phase: str, error: str | None = None) -> bool:
        with self._transaction() as db:
            return db.execute("""
                UPDATE state SET phase=?,error=? WHERE source=? AND run_id=?
                    AND phase IN ('connecting','scanning','publishing')
            """, (phase, error, self.source, run_id)).rowcount == 1

    def fingerprints(self) -> dict[str, tuple[str, int, int]]:
        with self._transaction() as db:
            if not self._bound(db):
                raise RuntimeError("share index binding changed")
            rows = db.execute("SELECT path,digest,revision,length(CAST(text AS BLOB)) FROM documents")
            return {row[0]: (row[1], row[2], row[3]) for row in rows}

    def publish(self, run_id: str, rows: list[Derived], skipped: int) -> bool:
        with self._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            state = db.execute("SELECT 1 FROM state WHERE source=? AND run_id=? AND phase='publishing'",
                               (self.source, run_id)).fetchone()
            if state is None:
                return False
            db.execute("CREATE TEMP TABLE keep(path TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO keep VALUES(?)", ((row.path,) for row in rows))
            db.execute("DELETE FROM documents WHERE path NOT IN (SELECT path FROM keep)")
            unchanged = 0
            for row in rows:
                if row.text is None:
                    unchanged += 1
                    db.execute("UPDATE documents SET mtime_ns=? WHERE path=?", (row.mtime_ns, row.path))
                    continue
                db.execute("""
                    INSERT INTO documents(id,path,digest,mtime_ns,size,revision,text)
                    VALUES(:id,:path,:digest,:mtime_ns,:size,:revision,:text)
                    ON CONFLICT(path) DO UPDATE SET digest=excluded.digest, mtime_ns=excluded.mtime_ns,
                        size=excluded.size, revision=excluded.revision, text=excluded.text
                """, {**asdict(row), "id": uuid4().hex})
            db.execute("""
                UPDATE state SET phase='succeeded',error=NULL,last_success=?,indexed=?,unchanged=?,skipped=?
            """, (datetime.now(timezone.utc).isoformat(), len(rows) - unchanged, unchanged, skipped))
            return True

    def _clear_rows(self, db) -> None:
        db.execute("DELETE FROM documents")

    def clear(self) -> None:
        with self._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._bound(db):
                raise RuntimeError("share index binding changed")
            db.execute("UPDATE saved_grant SET state='paused',due=NULL WHERE state='active'")
            self._clear_rows(db)
            db.execute("""
                UPDATE state SET phase='idle',run_id=NULL,error=NULL,last_success=NULL,
                    indexed=0,unchanged=0,skipped=0
            """)

    def search(self, query: str) -> list[dict]:
        with self._transaction() as db:
            if len(query) >= 3:
                phrase = '"' + query.replace('"', '""') + '"'
                rows = db.execute("""
                    SELECT d.id,d.path,snippet(body_fts,1,'','', ' … ',18) AS excerpt
                    FROM body_fts JOIN documents d ON d.rowid=body_fts.rowid
                    JOIN state s ON s.source=? WHERE body_fts MATCH ?
                    ORDER BY rank,d.path LIMIT 25
                """, (self.source, phrase))
            else:
                rows = db.execute("""
                    SELECT d.id,d.path,substr(d.text,max(1,instr(lower(d.text),lower(?))-40),160) AS excerpt
                    FROM documents d JOIN state s ON s.source=?
                    WHERE instr(lower(d.path),lower(?)) OR instr(lower(d.text),lower(?))
                    ORDER BY d.path LIMIT 25
                """, (query, self.source, query, query))
            return [dict(row) for row in rows]

    def document(self, entry_id: str) -> dict | None:
        with self._transaction() as db:
            row = db.execute("""
                SELECT d.id,d.path,substr(d.text,1,50000) AS text FROM documents d
                JOIN state s ON s.source=? WHERE d.id=?
            """, (self.source, entry_id)).fetchone()
            return dict(row) if row else None
