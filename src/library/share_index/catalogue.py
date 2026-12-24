"""SMB catalogue with optional scoped extraction and publication after release."""
from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone

from library.share_index.connector import CatalogueSession, ConnectorError
from library.share_index import partitions
from library.share_index.store import IndexStore
from library.source_catalog.manifest import InventoryLedger


class CatalogueStore(IndexStore, InventoryLedger):
    _catalogue = True
    bodies = None

    def _initialize(self) -> None:
        with self._transaction() as db:
            # Never open a legacy body index as a catalogue, even with an identical label.
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='state'").fetchone() and not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='catalogue_status'"
            ).fetchone():
                raise ValueError("Use a separate private directory for the catalogue")
            self.bind(db, "broker:" + self.source)
            db.execute("""CREATE TABLE IF NOT EXISTS catalogue_status(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                folders INTEGER NOT NULL DEFAULT 0, files INTEGER NOT NULL DEFAULT 0,
                added INTEGER NOT NULL DEFAULT 0, modified INTEGER NOT NULL DEFAULT 0,
                missing INTEGER NOT NULL DEFAULT 0, scanned INTEGER NOT NULL DEFAULT 0
            )""")
            db.execute("INSERT OR IGNORE INTO catalogue_status(singleton) VALUES(1)")
            partitions.initialize(db)
        super()._initialize()

    def status(self) -> dict:
        value = super().status()
        with self._transaction() as db:
            row = db.execute("SELECT folders,files,added,modified,missing,scanned FROM catalogue_status").fetchone()
        value["catalogue"] = {"source_id": self.source, **dict(row)}
        if self.bodies:
            value["parsing"] = self.bodies.status()
            if self.bodies.plan.incremental:
                with self._transaction() as db:
                    value['refresh'] = partitions.progress(db)
        return value

    def search(self, query: str) -> list[dict]:
        if self.bodies and '::' in query:
            return self.bodies.matches(query)
        with self._transaction() as db:
            rows = db.execute("""SELECT i.path,i.size FROM items i JOIN binding b ON b.published=i.generation
                WHERE i.directory=0 AND b.root=? AND instr(lower(i.path),lower(?))
                ORDER BY length(i.path),i.path LIMIT 25""",
                              ("broker:" + self.source, query))
            hits = [{"id": row[0], "path": row[0], "excerpt": f"{row[1]:,} B"} for row in rows]
        if self.bodies and len(hits) < 25:
            paths = {hit['path'] for hit in hits}
            hits.extend(hit for hit in self.bodies.matches(query) if hit['path'] not in paths)
        return hits[:25]

    def document(self, entry_id: str) -> None:
        # Catalogue search returns locations, never a cached body or a preview ID.
        return None

    def _clear_rows(self, db) -> None:
        partitions.reset(db)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='body_job'").fetchone():
            from .body import BodyQueue
            BodyQueue.clear(db)
        db.execute("DELETE FROM items")
        db.execute("DELETE FROM changes")
        db.execute("DELETE FROM queue")
        db.execute("UPDATE binding SET pending=NULL,published=NULL,observed=NULL,started=NULL")
        db.execute("UPDATE catalogue_status SET folders=0,files=0,added=0,modified=0,missing=0,scanned=0")

    def start_generation(self, run_id: str) -> str:
        with self._transaction() as db:
            if not db.execute("SELECT 1 FROM state WHERE run_id=? AND phase='scanning'", (run_id,)).fetchone():
                raise ConnectorError("interrupted")
            # A checkpoint from a previous owner session must not survive a new grant.
            generation = self._start(db, False)
            db.execute("UPDATE catalogue_status SET scanned=0")
            return generation

    async def scan_part(self, session: CatalogueSession, generation: str, run_id: str, deadline: float) -> bool:
        """Use bounded transactions; pause before the broker's per-connection deadline."""
        with self._transaction() as db:
            while True:
                paths = [row[0] for row in db.execute("SELECT path FROM queue ORDER BY rowid LIMIT 128")]
                if not paths:
                    await session.finish()
                    return True
                if time.monotonic() >= deadline:
                    await session.finish()
                    return False
                batch = []
                for path in paths:
                    rows = await session.listing(path)
                    batch.append((path, rows))
                    if time.monotonic() >= deadline or sum(len(items) for _, items in batch) >= 4096:
                        break
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    self._guard(db, generation)
                    if not db.execute("SELECT 1 FROM state WHERE run_id=? AND phase='scanning'", (run_id,)).fetchone():
                        raise ConnectorError("interrupted")
                    for path, rows in batch:
                        if db.execute("DELETE FROM queue WHERE path=?", (path,)).rowcount != 1:
                            raise ConnectorError("source_changed")
                        db.executemany("INSERT INTO items VALUES(?,?,?,?,?)", (
                            (generation, name, folder, size, str(modified)) for name, folder, size, modified in rows
                        ))
                        db.executemany("INSERT INTO queue(path) VALUES (?)", (
                            (name,) for name, folder, _, _ in rows if folder
                        ))
                    db.execute("UPDATE catalogue_status SET scanned=scanned+?", (len(batch),))

    def publish_catalogue(self, run_id: str, generation: str) -> None:
        def complete(db: sqlite3.Connection, generation: str) -> None:
            files, folders = db.execute("SELECT count(*)-sum(directory),sum(directory) FROM items WHERE generation=?",
                                        (generation,)).fetchone()
            if not files:
                raise ConnectorError("source_read")
            partitions.reset(db)
            delta = dict(db.execute("SELECT status,count(*) FROM changes GROUP BY status"))
            added, modified = delta.get("added", 0), delta.get("modified", 0)
            db.execute("UPDATE catalogue_status SET files=?,folders=?,added=?,modified=?,missing=?",
                       (files, folders + 1, added, modified, delta.get("not_seen", 0)))
            if not db.execute("""UPDATE state SET phase='succeeded',error=NULL,last_success=?,
                indexed=?,unchanged=?,skipped=0 WHERE run_id=? AND phase='publishing' AND source=?""",
                              (datetime.now(timezone.utc).isoformat(), added + modified, files - added - modified,
                               run_id, self.source)).rowcount:
                raise ConnectorError("interrupted")

        with self._transaction() as db:
            self._publish(db, generation, complete)
