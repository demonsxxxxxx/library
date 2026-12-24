"""Checkpoint one complete broker listing slice; never infer unseen sibling changes."""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone
from uuid import uuid4

from .connector import ConnectorError

TICK = 10 * 60
DAY = 24 * 3600
SLICE = 2048


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS directory_clock(
            path TEXT PRIMARY KEY, due REAL NOT NULL, hot_until REAL NOT NULL, checked REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS clock_due ON directory_clock(due);
        CREATE TABLE IF NOT EXISTS directory_edges(
            parent TEXT NOT NULL, path TEXT NOT NULL, PRIMARY KEY(parent,path)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS directory_cursor(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), generation TEXT NOT NULL,
            policy TEXT NOT NULL, slices INTEGER NOT NULL DEFAULT 0);
    """)


def progress(db: sqlite3.Connection):
    now = time.time()
    total, unseen, due = db.execute(
        "SELECT count(*),count(*) FILTER (WHERE checked=0),count(*) FILTER (WHERE due<=?) FROM directory_clock",
        (now,),
    ).fetchone()
    row = db.execute("SELECT slices FROM directory_cursor").fetchone()
    return dict(
        mode="incremental",
        directories=total,
        unchecked=unseen,
        due=due,
        slices=row[0] if row else 0,
    )


def reset(db):
    db.execute("DELETE FROM directory_cursor")
    db.execute("DELETE FROM directory_edges")
    db.execute("DELETE FROM directory_clock")


def _pinned(plan, path):
    root = plan.scope.root
    if not path or path == root or root.startswith(path + "/"):
        return True
    if not path.startswith(root + "/"):
        return False
    parts = path[len(root) + 1 :].split("/")
    return (plan.project is None or plan.project == parts[0]) and (
        len(parts) == 1 or (len(parts) == 2 and parts[1] in plan.scope.branches)
    )


def seed(db, generation, plan):
    # Build once on an existing private catalogue or after a manual replacement.
    reset(db)
    db.execute("INSERT INTO directory_clock VALUES(?,0,0,0)", ("",))
    if generation:
        rows = db.execute("SELECT path FROM items WHERE generation=?", (generation,))
        db.executemany(
            "INSERT INTO directory_edges VALUES(?,?)", ((p.rpartition("/")[0], p) for (p,) in rows)
        )
        db.execute(
            """INSERT INTO directory_clock SELECT path,0,0,0 FROM items
                    WHERE generation=? AND directory=1""",
            (generation,),
        )
    db.execute(
        "INSERT INTO directory_cursor(singleton,generation,policy) VALUES(1,?,?)",
        (generation or "", plan.key),
    )


def _guard(db, source, run_id, phase):
    row = db.execute(
        """SELECT b.published FROM binding b,state s,saved_grant g
        WHERE b.root=? AND s.source=? AND s.run_id=? AND s.phase=? AND g.state='active' """,
        ("broker:" + source, source, run_id, phase),
    ).fetchone()
    if not row:
        raise ConnectorError("interrupted")
    return row[0]


def select_slice(store, run_id, now):
    with store._transaction() as db:
        db.execute("BEGIN IMMEDIATE")
        gen = _guard(db, store.source, run_id, "scanning")
        plan = store.bodies.plan
        if not db.execute(
            "SELECT 1 FROM directory_cursor WHERE generation=? AND policy=?", (gen or "", plan.key)
        ).fetchone():
            seed(db, gen, plan)
        # Always reserve a share for the oldest directories. Never depend on a
        # parent timestamp to decide whether its descendants still need a visit.
        hot = []
        cold = []
        for path, until in db.execute(
            "SELECT path,hot_until FROM directory_clock WHERE due<=? ORDER BY due", (now,)
        ):
            if until > now or _pinned(plan, path):
                if len(hot) < SLICE:
                    hot.append(path)
            elif len(cold) < SLICE:
                cold.append(path)
            if len(hot) >= SLICE and len(cold) >= SLICE:
                break
        # Interleave from the start: large directories or the time budget may
        # end a session before it reaches the intended number of directories.
        paths = []
        hi = ci = 0
        while len(paths) < SLICE and (hi < len(hot) or ci < len(cold)):
            if hi < len(hot) and (ci == len(cold) or len(paths) % 4 != 3):
                paths.append(hot[hi])
                hi += 1
            else:
                paths.append(cold[ci])
                ci += 1
    return gen, paths or [""]


def _children(db, gen, path):
    return {
        p: (bool(folder), size, modified)
        for p, folder, size, modified in db.execute(
            """
        SELECT i.path,i.directory,i.size,i.modified FROM directory_edges e CROSS JOIN items i
        WHERE e.parent=? AND i.generation=? AND i.path=e.path""",
            (path, gen),
        )
    }


def _drop_directory(db, gen, path):
    low, high = path + "/", path + "0"
    db.execute(
        """INSERT INTO changes SELECT path,'not_seen' FROM items
        WHERE generation=? AND path>=? AND path<? AND directory=0""",
        (gen, low, high),
    )
    files = db.execute("SELECT changes()").fetchone()[0]
    removed = db.execute(
        "DELETE FROM items WHERE generation=? AND path>=? AND path<?", (gen, low, high)
    ).rowcount
    for table, column in [("directory_clock", "path"), ("directory_edges", "parent")]:
        db.execute(
            f"DELETE FROM {table} WHERE {column}=? OR ({column}>=? AND {column}<?)",
            (path, low, high),
        )
    return removed - files


def apply_slice(store, run_id, generation, listings, now, *, started=None):
    """Publish only complete direct listings, after acknowledgement and release."""
    plan = store.bodies.plan
    with store._transaction() as db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN IMMEDIATE")
        if (
            _guard(db, store.source, run_id, "publishing") != generation
            or not db.execute(
                "SELECT 1 FROM directory_cursor WHERE generation=? AND policy=?",
                (generation or "", plan.key),
            ).fetchone()
        ):
            raise ConnectorError("interrupted")
        gen = generation or uuid4().hex
        if (not generation and "" not in listings) or ("" in listings and not listings[""]):
            raise ConnectorError("source_read")
        db.execute(
            "CREATE TEMP TABLE verified_files(path TEXT PRIMARY KEY, known_parent INTEGER) WITHOUT ROWID"
        )
        db.execute("DELETE FROM changes")
        folders = 0 if generation else 1
        for path in sorted(listings, key=lambda p: p.count("/") + bool(p)):
            clock = db.execute(
                "SELECT checked FROM directory_clock WHERE path=?", (path,)
            ).fetchone()
            if not clock:
                continue  # An ancestor has just disappeared.
            previous = _children(db, gen, path)
            current = {p: (folder, n, str(stamp)) for p, folder, n, stamp in listings[path]}
            if len(current) != len(listings[path]) or any(
                p.rpartition("/")[0] != path for p in current
            ):
                raise ConnectorError("source_read")
            db.executemany(
                "INSERT INTO verified_files VALUES(?,?)",
                ((p, clock[0] > 0 or bool(previous)) for p, info in current.items() if not info[0]),
            )
            for child, (folder, _, _) in previous.items():
                if child in current and current[child][0] == folder:
                    continue
                if folder:
                    folders -= 1 + _drop_directory(db, gen, child)
                else:
                    db.execute("INSERT INTO changes VALUES(?,'not_seen')", (child,))
                db.execute("DELETE FROM items WHERE generation=? AND path=?", (gen, child))
                db.execute("DELETE FROM directory_edges WHERE parent=? AND path=?", (path, child))
            for child, info in current.items():
                old = previous.get(child)
                if info == old:
                    continue
                folder, size, stamp = info
                new = old is None or old[0] != folder
                if new:
                    db.execute("INSERT INTO directory_edges VALUES(?,?)", (path, child))
                if folder:
                    if new:
                        folders += 1
                        db.execute(
                            "INSERT INTO directory_clock VALUES(?,0,?,0)", (child, now + DAY)
                        )
                    else:
                        db.execute(
                            "UPDATE directory_clock SET due=0,hot_until=? WHERE path=?",
                            (now + DAY, child),
                        )
                else:
                    db.execute(
                        "INSERT INTO changes VALUES(?,?)", (child, "added" if new else "modified")
                    )
                db.execute(
                    "INSERT OR REPLACE INTO items VALUES(?,?,?,?,?)",
                    (gen, child, folder, size, stamp),
                )
            changed = previous != current
            db.execute(
                """UPDATE directory_clock SET checked=?,hot_until=max(hot_until,?),
                due=?+CASE WHEN ? OR hot_until>? THEN ? ELSE ? END WHERE path=?""",
                (
                    now,
                    now + DAY if changed else 0,
                    now if started is None else started,
                    changed or _pinned(plan, path),
                    now,
                    TICK,
                    DAY,
                    path,
                ),
            )
        delta = dict(db.execute("SELECT status,count(*) FROM changes GROUP BY status"))
        added, modified, missing = (delta.get(k, 0) for k in ("added", "modified", "not_seen"))
        stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
        db.execute("UPDATE binding SET published=?,observed=?", (gen, stamp))
        db.execute("UPDATE directory_cursor SET generation=?,slices=slices+1", (gen,))
        db.execute(
            """UPDATE catalogue_status SET folders=folders+?, files=files+?,
             added=?,modified=?,missing=?,scanned=?""",
            (folders, added - missing, added, modified, missing, len(listings)),
        )
        store.bodies.apply_changes(db, gen)
        verified = db.execute("SELECT count(*) FROM verified_files").fetchone()[0]
        db.execute(
            """UPDATE state SET phase='succeeded',error=NULL,last_success=?,indexed=?,
            unchanged=?,skipped=0 WHERE run_id=?""",
            (stamp, added + modified, verified - added - modified, run_id),
        )


async def refresh_slice(store, session, run_id, deadline, *, started=None):
    now = time.time()
    generation, paths = select_slice(store, run_id, now)
    listings = {}
    visible_dirs = set()
    count = 0
    for path in paths:
        if listings and (time.monotonic() >= deadline or count >= 16384):
            break
        # A confirmed parent listing can already exclude a moved subtree. Do
        # not ask the broker to open that obsolete path and lose the receipt.
        child = path
        while child:
            parent = child.rpartition("/")[0]
            if parent in listings and child not in visible_dirs:
                break
            child = parent
        if child:
            continue
        try:
            rows = await session.listing(path)
        except ConnectorError as exc:
            if exc.code == "source_changed" and path:
                # Schedule the parent first. Never remove a file on a failed read.
                with store._transaction() as db:
                    db.execute("BEGIN IMMEDIATE")
                    _guard(db, store.source, run_id, "scanning")
                    db.execute(
                        "UPDATE directory_clock SET due=-1,hot_until=? WHERE path=?",
                        (now + DAY, path.rpartition("/")[0]),
                    )
                    # A removed subtree can have thousands of queued children.
                    # Defer them together, or a different child can abort every
                    # attempt to confirm the loss at the parent.
                    db.execute(
                        """UPDATE directory_clock SET due=? WHERE path=? OR (path>=? AND path<?)""",
                        (now + 2 * TICK, path, path + "/", path + "0"),
                    )
            raise
        listings[path] = rows
        visible_dirs.update(p for p, is_dir, _, _ in rows if is_dir)
        count += len(rows)
    await session.finish()
    if not store.phase(run_id, "publishing"):
        raise ConnectorError("interrupted")
    apply_slice(
        store,
        run_id,
        generation,
        listings,
        time.time(),
        started=started if started is not None else now,
    )
