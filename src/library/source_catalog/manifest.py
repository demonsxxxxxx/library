"""Durable two-generation metadata inventory over the caller's mounted directory.

A refresh enumerates metadata, never file bodies. Checkpoints belong to an
unpublished scan. The next complete scan computes a delta relative to the last
published one, not relative to a partially populated staging area.
"""
from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4

from library.share_index.connector import valid_path


class SourceUnavailable(RuntimeError):
    """No trustworthy, complete view for the current request."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _absolute(path: Path) -> Path:
    # Use extended Windows paths for long, otherwise ordinary SMB names.
    text = os.path.abspath(path)
    if os.name == "nt" and not text.startswith("\\\\?\\"):
        text = "\\\\?\\UNC\\" + text[2:] if text.startswith("\\\\") else "\\\\?\\" + text
    return Path(text)


@dataclass(frozen=True, slots=True)
class Item:
    path: str
    directory: bool
    size: int
    # SMB can report dates before 1678. Store nanoseconds as decimal text in SQLite.
    modified: int


def _require_directory(info: os.stat_result) -> None:
    if _linked(info) or not stat.S_ISDIR(info.st_mode):
        raise SourceUnavailable("Directory changed or is not an ordinary directory")


def _listing(root: Path, relative: str) -> list[Item]:
    if relative and not valid_path(relative):
        raise SourceUnavailable("Invalid directory in scan checkpoint")
    folder = root.joinpath(*PurePosixPath(relative).parts)
    _require_directory(folder.lstat())
    # A parent may have been replaced since its batch was checkpointed.
    if folder.resolve(strict=True) != root / relative:
        raise SourceUnavailable("Source directory changed during enumeration")
    children = []
    with os.scandir(folder) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if _linked(info) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                continue
            name = f"{relative}/{entry.name}" if relative else entry.name
            # Record unusual names as metadata. Only ordinary, validated paths may be opened.
            if stat.S_ISDIR(info.st_mode) and not valid_path(name):
                raise SourceUnavailable("Unrepresentable source entry")
            directory = stat.S_ISDIR(info.st_mode)
            children.append(Item(name, directory, 0 if directory else info.st_size, info.st_mtime_ns))
    return children


def _check_path(root: Path, relative: str) -> Path:
    if not valid_path(relative):
        raise SourceUnavailable("Invalid relative source path")
    _require_directory(root.lstat())
    path = root
    for part in PurePosixPath(relative).parts:
        path = path / part
        if _linked(path.lstat()):
            raise SourceUnavailable("Links cannot be used as sources")
    if not path.resolve(strict=True).is_relative_to(root.resolve(strict=True)):
        raise SourceUnavailable("Source path left its authorized directory")
    return path


_SCHEMA = """
CREATE TABLE IF NOT EXISTS binding(
    root TEXT PRIMARY KEY, published TEXT, observed TEXT, pending TEXT, started TEXT
);
CREATE TABLE IF NOT EXISTS items(
    generation TEXT NOT NULL, path TEXT NOT NULL, directory INTEGER NOT NULL,
    size INTEGER NOT NULL, modified TEXT NOT NULL, PRIMARY KEY(generation, path)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS item_types ON items(generation,directory);
CREATE TABLE IF NOT EXISTS queue(path TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS changes(path TEXT PRIMARY KEY, status TEXT NOT NULL);
"""


class InventoryLedger:
    """Two-generation publication shared by local listings and the owner-only broker."""

    @staticmethod
    def bind(db, binding: str) -> None:
        db.executescript(_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT root FROM binding").fetchone()
        if row is None:
            db.execute("INSERT INTO binding(root) VALUES (?)", (binding,))
        elif row[0] != binding:
            raise ValueError("State already belongs to a different source")

    @staticmethod
    def _start(db, resume: bool) -> str:
        with db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute("SELECT pending FROM binding").fetchone()[0]
            if resume:
                if pending is None:
                    raise SourceUnavailable("No interrupted refresh to resume")
                return pending
            if pending:
                db.execute("DELETE FROM items WHERE generation=?", (pending,))
            generation = uuid4().hex
            db.execute("UPDATE binding SET pending=?,started=?", (generation, _now()))
            db.execute("DELETE FROM queue")
            db.execute("INSERT INTO queue(path) VALUES ('')")
            return generation

    @staticmethod
    def _guard(db, generation: str) -> None:
        if db.execute("SELECT pending FROM binding").fetchone()[0] != generation:
            raise SourceUnavailable("This refresh has been superseded")

    @classmethod
    def _publish(cls, db: sqlite3.Connection, generation: str, publish) -> dict:
        with db:
            db.execute("BEGIN IMMEDIATE")
            cls._guard(db, generation)
            if db.execute("SELECT 1 FROM queue LIMIT 1").fetchone():
                raise SourceUnavailable("Refresh incomplete")
            old, started = db.execute("SELECT published,started FROM binding").fetchone()
            db.execute("DELETE FROM changes")
            db.execute("""INSERT INTO changes
                SELECT n.path, CASE WHEN o.path IS NULL THEN 'added' ELSE 'modified' END
                FROM items n LEFT JOIN items o
                    ON o.generation=? AND o.directory=0 AND o.path=n.path
                WHERE n.generation=? AND n.directory=0
                  AND (o.path IS NULL OR n.size!=o.size OR n.modified!=o.modified)""", (old, generation))
            # A missing source can mean access loss. Never equate it with deletion.
            db.execute("""INSERT INTO changes
                SELECT o.path, 'not_seen' FROM items o LEFT JOIN items n
                    ON n.generation=? AND n.directory=0 AND n.path=o.path
                WHERE o.generation=? AND o.directory=0 AND n.path IS NULL""", (generation, old))
            # CROSS JOIN keeps changes outermost in SQLite. An OR across generations
            # can spool both inventories' full path keys to disk even for a tiny delta.
            # Only suggest moves: metadata equality cannot prove file identity.
            moves = db.execute("""SELECT count(*) FROM (
                SELECT i.size, i.modified FROM changes c CROSS JOIN items i
                WHERE c.status IN ('added','not_seen')
                  AND i.generation=CASE c.status WHEN 'added' THEN ? ELSE ? END
                  AND i.path=c.path
                GROUP BY i.size, i.modified
                HAVING count(*)=2 AND count(DISTINCT c.status)=2
            )""", (generation, old)).fetchone()[0] if old else 0
            totals = dict(db.execute("SELECT status,count(*) FROM changes GROUP BY status"))
            files, size = db.execute("SELECT count(*),coalesce(sum(size),0) FROM items WHERE generation=? AND directory=0",
                                     (generation,)).fetchone()
            folders = db.execute("SELECT count(*) FROM items WHERE generation=? AND directory=1", (generation,)).fetchone()[0]
            if publish is not None:
                publish(db, generation)
            now = _now()
            db.execute("UPDATE binding SET published=?,observed=?,pending=NULL", (generation, now))
            db.execute("DELETE FROM items WHERE generation NOT IN (?,?)", (generation, old or generation))
            return {"state": "published", "started": started, "observed": now, "generation": generation,
                    "files": files, "directories": folders + 1, "bytes": size,
                    "added": totals.get("added", 0), "modified": totals.get("modified", 0),
                    "not_seen": totals.get("not_seen", 0), "possible_moves": moves,
                    "unchanged": files - totals.get("added", 0) - totals.get("modified", 0)}


class Inventory(InventoryLedger):
    def __init__(self, source: Path, state: Path) -> None:
        if not source.is_absolute() or not state.is_absolute():
            raise ValueError("Use absolute source and state paths")
        _require_directory(source.lstat())
        resolved = source.resolve(strict=True)
        target = state.resolve(strict=False)
        if target.is_relative_to(resolved) or resolved.is_relative_to(target):
            raise ValueError("Private state must be separate from the read-only source")
        if os.name == "nt" and target.drive.startswith("\\\\"):
            raise ValueError("Keep the inventory on the local machine")
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root = _absolute(resolved)
        self.file = target / "source-catalogue.sqlite3"
        if self.file.is_symlink() or (self.file.exists() and (
            not self.file.is_file() or self.file.stat().st_nlink != 1 or _linked(self.file.lstat())
        )):
            raise ValueError("Invalid private inventory path")
        self.binding = os.path.normcase(str(self.root))
        with self.connection() as db:
            self.bind(db, self.binding)

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.file, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def refresh(
        self, *, resume: bool = False, batches: int | None = None,
        publish: Callable[[sqlite3.Connection, str], None] | None = None,
    ) -> dict:
        """Bounded batches of directories; no eligibility limit on a whole project."""
        if batches is not None and batches < 1:
            raise ValueError("Batch count must be positive")
        with self.connection() as db, ThreadPoolExecutor(max_workers=4) as pool:
            generation = self._start(db, resume)
            batch = 0
            while True:
                work = [r[0] for r in db.execute("SELECT path FROM queue ORDER BY rowid LIMIT 128")]
                if not work:
                    return self._publish(db, generation, publish)
                if batches is not None and batch >= batches:
                    return {"state": "paused", "pending_directories": db.execute(
                        "SELECT count(*) FROM queue").fetchone()[0]}
                jobs = [pool.submit(_listing, self.root, path) for path in work]
                listings = [job.result() for job in jobs]
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    self._guard(db, generation)
                    for path, rows in zip(work, listings, strict=True):
                        if db.execute("DELETE FROM queue WHERE path=?", (path,)).rowcount != 1:
                            raise SourceUnavailable("Another refresh already advanced this batch")

                        db.executemany("INSERT INTO items VALUES (?,?,?,?,?)", (
                            (generation, e.path, e.directory, e.size, str(e.modified)) for e in rows
                        ))
                        db.executemany("INSERT INTO queue(path) VALUES (?)", (
                            (e.path,) for e in rows if e.directory
                        ))
                batch += 1

    def folders(self) -> tuple[str, list[str]]:
        with self.connection() as db:
            db.execute("BEGIN")
            state = db.execute("SELECT published,pending FROM binding").fetchone()
            if not state[0] or state[1]:
                raise SourceUnavailable("Complete the current refresh before selecting files")
            rows = db.execute("SELECT path FROM items WHERE generation=? AND directory=1", (state[0],))
            return state[0], [row[0] for row in rows]

    def file_paths(self, scope: str, generation: str) -> list[str]:
        # POSIX separator is strictly less than '0'; use the primary key range,
        # not LIKE (share names may contain percent signs and underscores).
        with self.connection() as db:
            rows = db.execute("""SELECT path FROM items WHERE generation=? AND directory=0
                                 AND path>=? AND path<?""", (generation, scope + "/", scope + "0"))
            return [row[0] for row in rows]

    def current_level(self, directories: list[str], depth: int) -> list[str]:
        """Recheck the project namespace, including new sibling branches, without opening files."""
        parents = [""]
        live = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            for _ in range(depth):
                children = []
                for i in range(0, len(parents), 128):
                    jobs = [pool.submit(_listing, self.root, p) for p in parents[i:i+128]]
                    children.extend(item.path for j in jobs for item in j.result() if item.directory)
                live.extend(children)
                parents = children
        # Retain deeper registered labels for ambiguity checks. Orphans are ignored by _ancestors.
        live.extend(path for path in directories if path.count("/") >= depth)
        return live

    def live_files(self, scope: str, generation: str) -> Iterator[Item]:
        """Never serve a previous listing as live evidence. Recheck the chosen subtree."""
        _check_path(self.root, scope)
        todo = [scope]
        with ThreadPoolExecutor(max_workers=4) as pool:
            while todo:
                jobs = [pool.submit(_listing, self.root, folder) for folder in todo[:128]]
                del todo[:128]
                for job in jobs:
                    for item in job.result():
                        if item.directory:
                            todo.append(item.path)
                        else:
                            yield item
        self.require_current(generation)

    def require_current(self, generation: str) -> None:
        with self.connection() as db:
            if not db.execute("SELECT 1 FROM binding WHERE published=? AND pending IS NULL", (generation,)).fetchone():
                raise SourceUnavailable("Inventory changed during this query")

    def check_item(self, item: Item) -> None:
        info = _check_path(self.root, item.path).stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size != item.size
                or info.st_mtime_ns != item.modified):
            raise SourceUnavailable("Source changed after enumeration")

    def read(self, item: Item, limit: int) -> bytes:
        path = _check_path(self.root, item.path)
        with path.open('rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != item.size or info.st_size > limit:
                raise SourceUnavailable("Cannot verify source file")
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
        current = _check_path(self.root, item.path).stat()
        if (not os.path.samestat(current, after) or current.st_size != item.size
                or current.st_mtime_ns != item.modified or len(data) != item.size or info.st_mtime_ns != item.modified
                or (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise SourceUnavailable("Source changed during read")
        return data
