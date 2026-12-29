"""Operator-selected reader upgrades. Keep the serving path until the new text passes."""

from __future__ import annotations

import json
from pathlib import PurePosixPath

from .connector import ConnectorError
from .extract import DOCREADER_REVISION, PUBLISHED_READERS, ExtractError


def initialize(db):
    installing = not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='reader_refresh'"
    ).fetchone()
    db.execute("""CREATE TABLE IF NOT EXISTS reader_refresh(
        path TEXT PRIMARY KEY, digest TEXT NOT NULL, previous INTEGER NOT NULL,
        target INTEGER NOT NULL, state TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS refresh_work ON reader_refresh(state,target)")
    db.execute("CREATE INDEX IF NOT EXISTS refresh_target ON reader_refresh(digest,target,state)")
    db.execute("""CREATE TRIGGER IF NOT EXISTS release_refresh AFTER DELETE ON body_job BEGIN
        DELETE FROM reader_refresh WHERE path=OLD.path;
    END""")
    # A serving alias can disappear while the same digest is being verified for
    # a second path. The staged job still owns its transcript and checkpoint.
    if installing:
        db.execute("DROP TRIGGER IF EXISTS release_content")
        db.execute("DROP TRIGGER IF EXISTS release_ocr")
    db.execute("""CREATE TRIGGER IF NOT EXISTS release_content AFTER DELETE ON body_job
        WHEN old.status='ready' BEGIN
            DELETE FROM body_content WHERE digest=old.digest AND parser=old.parser
            AND suffix=lower(substr(old.path,-length(suffix)))
            AND NOT EXISTS(SELECT 1 FROM body_job j WHERE j.status='ready'
                AND j.digest=old.digest AND j.parser=old.parser
                AND lower(substr(j.path,-length(body_content.suffix)))=body_content.suffix)
            AND NOT EXISTS(SELECT 1 FROM reader_refresh WHERE digest=old.digest AND target=old.parser
                AND state='ocr' AND lower(substr(path,-length(body_content.suffix)))=body_content.suffix);
        END""")
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='body_ocr'").fetchone():
        db.execute("""CREATE TRIGGER IF NOT EXISTS release_ocr AFTER DELETE ON body_job
            WHEN old.digest IS NOT NULL AND lower(substr(old.path,-4))='.pdf' BEGIN
                DELETE FROM body_ocr WHERE digest=old.digest AND parser=old.parser
                AND NOT EXISTS(SELECT 1 FROM body_job j WHERE j.digest=old.digest AND j.parser=old.parser
                  AND lower(substr(j.path,-4))='.pdf' AND j.status IN ('no_text','ready'))
                AND NOT EXISTS(SELECT 1 FROM reader_refresh WHERE digest=old.digest AND target=old.parser
                  AND state='ocr' AND lower(substr(path,-4))='.pdf');
            END""")
    # A staged revision has no serving path yet. Discard its text and checkpoint
    # when its last candidate is withdrawn, but never another path's publication.
    for action in ("DELETE", "UPDATE OF state"):
        name = "withdraw" if action == "DELETE" else "reject"
        for table in ("body_content", "body_ocr"):
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                continue
            same_format = (
                "AND suffix=lower(substr(old.path,-length(suffix)))"
                if table == "body_content"
                else "AND lower(substr(old.path,-4))='.pdf'"
            )
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS refresh_{name}_{table} AFTER {action} ON reader_refresh
                WHEN old.state='ocr' BEGIN
                DELETE FROM {table} WHERE digest=old.digest AND parser=old.target {same_format}
                  AND NOT EXISTS(SELECT 1 FROM reader_refresh WHERE digest=old.digest AND target=old.target
                      AND state='ocr' AND lower(substr(path,-4))=lower(substr(old.path,-4)))
                  AND NOT EXISTS(SELECT 1 FROM body_job WHERE digest=old.digest AND parser=old.target
                      AND status IN ('ready','no_text') AND lower(substr(path,-4))=lower(substr(old.path,-4)));
            END""")


def request(queue, rowid: int):
    """An internal catalogue row, never a path from a client. No automatic backfill."""
    with queue.store._transaction() as db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            """SELECT j.path,j.size,j.digest,j.parser FROM body_job j
            JOIN binding b ON b.root=? JOIN body_plan p ON p.policy=? AND p.generation=b.published
            JOIN items i ON i.generation=b.published AND i.path=j.path AND i.directory=0
                AND i.modified=j.modified AND i.size=j.size
            JOIN state s ON s.source=? AND s.phase='succeeded' JOIN saved_grant g ON g.state='active'
            WHERE j.rowid=? AND p.error IS NULL AND j.status='ready' AND j.parser=?""",
            (
                "broker:" + queue.store.source,
                queue.plan.key,
                queue.store.source,
                rowid,
                PUBLISHED_READERS[0],
            ),
        ).fetchone()
        if not old or not queue.plan.accepts(old["path"], old["size"]):
            raise ConnectorError("interrupted")
        if (
            old["path"].lower().endswith(".pdf")
            and db.execute("SELECT 1 FROM sqlite_master WHERE name='body_ocr'").fetchone()
        ):
            if db.execute(
                """SELECT 1 FROM body_ocr WHERE digest=? AND parser=?
                    AND state='pending'""",
                (old["digest"], old["parser"]),
            ).fetchone():
                raise ValueError("Complete the published OCR checkpoint first")
        db.execute(
            """INSERT INTO reader_refresh VALUES(?,?,?,?,'pending')
            ON CONFLICT(path) DO UPDATE SET state='pending' WHERE state NOT IN ('pending','ocr')""",
            (old["path"], old["digest"], old["parser"], DOCREADER_REVISION),
        )


def batch(db):
    return db.execute(
        """SELECT j.path,j.size,j.modified FROM reader_refresh r
        JOIN body_job j ON j.path=r.path AND j.parser=r.previous AND j.digest=r.digest
        WHERE r.state='pending' AND r.target=? AND j.status='ready' LIMIT 1""",
        (DOCREADER_REVISION,),
    ).fetchall()


def _covers(before, after, suffix):
    # Conservative automatic promotion: keep every prior page's complete text
    # on that page. A changed reading order needs review, not a silent switch.
    from .ocr_queue import pages

    if not before or not after.strip() or not before.strip():
        return False
    try:
        left, right = (
            (pages(before), pages(after)) if suffix == ".pdf" else ({1: before}, {1: after})
        )
    except ExtractError:
        return False
    return all(n in right and text in right[n] for n, text in left.items())


def finish(db, digest, target, suffix, state):
    """Promote only selected paths in the current, acknowledged snapshot."""
    rows = db.execute(
        """SELECT r.path,r.previous
            FROM reader_refresh r JOIN body_job j ON j.path=r.path AND j.parser=r.previous
                AND j.digest=r.digest AND j.status='ready'
            JOIN binding b JOIN items i ON i.path=j.path AND i.generation=b.published
                AND i.size=j.size AND i.modified=j.modified AND i.directory=0
            WHERE r.digest=? AND r.target=? AND r.state='ocr'
                AND lower(substr(j.path,-length(?)))=?""",
        (digest, target, suffix, suffix),
    ).fetchall()
    if not rows:
        return
    texts = dict(
        db.execute(
            "SELECT parser,text FROM body_content WHERE digest=? AND suffix=?", (digest, suffix)
        )
    )
    for path, previous in rows:
        if state not in ("ready", "enriched", "checked") or not _covers(
            texts.get(previous), texts.get(target, ""), suffix
        ):
            db.execute(
                "UPDATE reader_refresh SET state=? WHERE path=?",
                ("review" if state in ("ready", "enriched", "checked") else state, path),
            )
            continue
        db.execute("UPDATE body_job SET parser=?,attempts=1,reused=0 WHERE path=?", (target, path))
        db.execute("DELETE FROM reader_refresh WHERE path=?", (path,))
        if not db.execute(
            """SELECT 1 FROM body_job WHERE digest=? AND parser=? AND
                lower(substr(path,-length(?)))=? AND status IN ('ready','no_text')""",
            (digest, previous, suffix, suffix),
        ).fetchone():
            db.execute(
                "DELETE FROM body_content WHERE digest=? AND parser=? AND suffix=?",
                (digest, previous, suffix),
            )
            if (
                suffix == ".pdf"
                and db.execute("SELECT 1 FROM sqlite_master WHERE name='body_ocr'").fetchone()
            ):
                db.execute("DELETE FROM body_ocr WHERE digest=? AND parser=?", (digest, previous))


def withdraw(db, path, size, stamp):
    """Invalidate just this reference and require a fresh authorized body read."""
    db.execute("DELETE FROM body_job WHERE path=?", (path,))
    db.execute(
        "INSERT INTO body_job(path,size,modified,parser,status) VALUES(?,?,?,?,'pending')",
        (path, size, stamp, DOCREADER_REVISION),
    )


def stage(db, queue, path, size, stamp, digest, status, text):
    """Handle a selected replacement only; normal new jobs never take this path."""
    r = db.execute(
        """SELECT r.* FROM reader_refresh r JOIN body_job j ON r.path=j.path
        AND j.digest=r.digest AND j.parser=r.previous AND j.status='ready'
        JOIN binding b JOIN items i ON i.generation=b.published AND i.path=j.path AND i.directory=0
        AND i.size=j.size AND i.modified=j.modified WHERE j.path=? AND j.size=? AND j.modified=?
        AND r.state='pending' AND r.target=?""",
        (path, size, stamp, DOCREADER_REVISION),
    ).fetchone()
    if not r:
        raise ConnectorError("interrupted")
    suffix = PurePosixPath(path).suffix.lower()
    if digest != r["digest"]:
        # Missing original or changed bytes despite identical metadata: fail closed.
        withdraw(db, path, size, stamp)
        return
    if status != "ready" or not text.strip():
        db.execute(
            "UPDATE reader_refresh SET state=? WHERE path=?",
            ("limit" if status == "pending" else "review" if status == "ready" else status, path),
        )
        return
    key = (digest, DOCREADER_REVISION)
    db.execute(
        "INSERT OR IGNORE INTO body_content(digest,parser,suffix,text) VALUES(?,?,?,?)",
        (*key, suffix, text),
    )
    db.execute("UPDATE reader_refresh SET state='ocr' WHERE path=?", (path,))
    if suffix == ".pdf" and queue.ocr:
        db.execute("INSERT OR IGNORE INTO body_ocr(digest,parser) VALUES(?,?)", key)
        state, evidence = db.execute(
            "SELECT state,evidence FROM body_ocr WHERE digest=? AND parser=?", key
        ).fetchone()
        if state == "pending":
            return
        if any(h.get("review") for h in json.loads(evidence)):
            state = "review"
    else:
        state = "ready"
    finish(db, *key, suffix, state)
