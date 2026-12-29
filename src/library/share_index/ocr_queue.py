"""Page-level completion of the pinned DocReader transcript, within a private catalogue."""

from __future__ import annotations

import asyncio
import base64
from hashlib import sha256
import json
import logging
import re
import time

from .connector import ConnectorError
from .extract import DOCREADER_REVISION, MAX_BODY_BYTES, MAX_TEXT_BYTES, ExtractError, extract
from .ocr_relay import MAX_RASTER, OCR_CONCURRENCY, recognize

_MARK = re.compile(r"(?m)^\[Page ([1-9][0-9]{0,2})\]\n")
log = logging.getLogger(__name__)


def pages(text):
    marks = list(_MARK.finditer(text))
    if text and (not marks or marks[0].start()):
        raise ExtractError("mapping")
    result = {}
    for i, mark in enumerate(marks):
        n = int(mark[1])
        if result and n <= max(result):
            raise ExtractError("mapping")
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        result[n] = text[mark.end() : end].strip()
    return result


def addition(native, text):
    # Match complete runs only. Do not equate different signs, decimals or units.
    if "\x00" in text or _MARK.search(text):
        raise ExtractError("mapping")
    existing = {"".join(row.split()) for row in native.splitlines()}
    return "\n".join(
        row for row in text.splitlines() if "".join(row.split()) not in existing
    ).strip()


def _complete(native, additions, total):
    """Join the private page map only when all physical pages have committed."""
    ordered = []
    size = 0
    for page in range(1, total + 1):
        joined = "\n".join(t for t in (native.get(page), additions.get(str(page))) if t)
        if not joined:
            continue
        block = f"[Page {page}]\n{joined}"
        length = len(block.encode())
        size += length + (2 if ordered else 0)
        if length > MAX_TEXT_BYTES or size > MAX_BODY_BYTES:
            raise ExtractError("limit", reason="output")
        ordered.append(block)
    return "\n\n".join(ordered)


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS body_ocr(
          digest TEXT PRIMARY KEY, parser INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
          total INTEGER NOT NULL DEFAULT 0, seen INTEGER NOT NULL DEFAULT 0,
          sent INTEGER NOT NULL DEFAULT 0, extra TEXT NOT NULL DEFAULT '{}',
          evidence TEXT NOT NULL DEFAULT '[]', attempts INTEGER NOT NULL DEFAULT 0,
          due REAL NOT NULL DEFAULT 0, updated REAL NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS ocr_due ON body_ocr(state,due);
        CREATE TRIGGER IF NOT EXISTS release_ocr AFTER DELETE ON body_job
        WHEN old.digest IS NOT NULL AND lower(substr(old.path,-4))='.pdf' BEGIN
            DELETE FROM body_ocr WHERE digest=old.digest AND parser=old.parser
            AND NOT EXISTS(SELECT 1 FROM body_job j WHERE j.digest=old.digest AND j.parser=old.parser
              AND lower(substr(j.path,-4))='.pdf' AND j.status IN ('no_text','ready'));
        END;
    """)


def enroll(db, rowid=None):
    # Explicit operator backfill. Fresh results join through BodyQueue.publish.
    query = """INSERT OR IGNORE INTO body_ocr(digest,parser)
        SELECT digest,parser FROM body_job WHERE parser=? AND digest IS NOT NULL
        AND status IN ('ready','no_text') AND lower(substr(path,-4))='.pdf' """
    params = [DOCREADER_REVISION]
    if rowid is not None:
        query += " AND rowid=?"
        params.append(rowid)
    return db.execute(query + " ORDER BY rowid", params).rowcount


def status(db):
    return dict(
        counts=dict(db.execute("SELECT state,count(*) FROM body_ocr GROUP BY state")),
        **dict(
            db.execute(
                "SELECT coalesce(sum(seen),0) AS checked_pages,coalesce(sum(sent),0) AS layout_pages, max(updated) AS updated FROM body_ocr"
            ).fetchone()
        ),
    )


class Completion:
    """One selected source per digest. Release SMB before any layout call."""

    def __init__(self, queue):
        self.queue = queue
        self.store = queue.store
        self.active = False
        self.error = None

    def next(self):
        with self.store._transaction() as db:
            row = db.execute(
                """SELECT o.*, j.path,j.size,j.modified,b.published AS generation
                FROM body_ocr o INDEXED BY ocr_due CROSS JOIN body_job j INDEXED BY body_digest
                JOIN binding b ON b.root=? JOIN body_plan p ON p.generation=b.published AND p.policy=?
                JOIN saved_grant g ON g.state='active' JOIN state s ON s.source=? AND s.phase='succeeded'
                WHERE o.state='pending' AND o.due<=? AND o.parser=? AND j.digest=o.digest AND j.parser=o.parser
                AND lower(substr(j.path,-4))='.pdf' AND j.status IN ('ready','no_text')
                ORDER BY o.due,o.rowid LIMIT 1""",
                (
                    "broker:" + self.store.source,
                    self.queue.plan.key,
                    self.store.source,
                    time.time(),
                    DOCREADER_REVISION,
                ),
            ).fetchone()
            if not row:
                return None
            self.guard(db, row)
            return row

    def guard(self, db, row):
        if (
            not self.queue.plan.accepts(row["path"], row["size"])
            or not db.execute(
                """
            SELECT 1 FROM body_job j JOIN body_ocr o ON o.digest=j.digest AND j.parser=o.parser
              JOIN binding b ON b.published=:generation AND b.root=:root
              JOIN items i ON i.generation=b.published AND i.path=j.path AND i.directory=0
                AND i.modified=j.modified AND i.size=j.size
              JOIN body_plan p ON p.generation=b.published AND p.policy=:policy AND p.error IS NULL
              JOIN saved_grant g ON g.state='active' JOIN state s ON s.phase='succeeded' AND s.source=:source
            WHERE j.path=:path AND j.modified=:modified AND j.size=:size AND j.digest=:digest
              AND j.status IN ('ready','no_text') AND j.parser=:parser AND o.state='pending'
              AND o.seen=:seen""",
                dict(
                    row,
                    root="broker:" + self.store.source,
                    policy=self.queue.plan.key,
                    source=self.store.source,
                ),
            ).fetchone()
        ):
            raise ConnectorError("interrupted")

    async def receive(self, session, row):
        with self.store._transaction() as db:
            self.guard(db, row)
        raw = await session.read_selected(row["path"], row["size"], int(row["modified"]))
        await session.finish()
        return raw

    def fail(self, row, code):
        with self.store._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            self.guard(db, row)
            retry = code in {"unavailable", "ocr_error"} and row["attempts"] < 2
            db.execute(
                "UPDATE body_ocr SET attempts=attempts+1,state=?,due=?,updated=? WHERE digest=?",
                ("pending" if retry else code, time.time() + 120, time.time(), row["digest"]),
            )
        self.error = code

    async def process(self, row, raw, *, isolated_memory):
        if not raw or len(raw) != row["size"] or sha256(raw).hexdigest() != row["digest"]:
            self.fail(row, "unavailable")
            return
        pending = {}

        async def submit(jpeg):
            raster = base64.b64decode(jpeg, validate=True)
            if not 0 < len(raster) <= MAX_RASTER:
                raise ExtractError("limit", reason="raster")
            # Read the current checkpoint at dispatch, not at task creation.
            with self.store._transaction() as db:
                self.guard(db, row)
            return await recognize(raster)

        self.active = True
        try:
            with self.store._transaction() as db:
                self.guard(db, row)
                body = db.execute(
                    "SELECT text FROM body_content WHERE digest=? AND parser=? AND suffix='.pdf'",
                    (row["digest"], row["parser"]),
                ).fetchone()
            native = pages(body[0] if body else "")
            folio = re.compile(r"(?:第\s*|page\s*)?(\d+)\s*(?:页|(?:/|of)\s*\d+)?", re.I)
            trusted = []
            for n, value in native.items():
                m = folio.fullmatch(value)
                if not (m and int(m[1]) == n):
                    trusted.append(n)
            total, records = json.loads(
                await extract(
                    row["path"],
                    raw,
                    isolated_memory=isolated_memory,
                    source_sync=True,
                    raster=(row["seen"] + 1, trusted),
                )
            )
            if row["total"] not in (0, total) or not records or max(native, default=0) > total:
                raise ExtractError("mapping")
            for expected, (n, _, _) in enumerate(records, row["seen"] + 1):
                if n != expected or n > total:
                    raise ExtractError("mapping")

            # Only rasters consume slots. A faster later page never advances the
            # checkpoint past an earlier page, including across native/blank pages.
            candidates = iter((n, data) for n, _, data in records if data)
            for n, kind, jpeg in records:
                extra = ""
                evidence = {"page": n, "route": kind}
                if jpeg:
                    while len(pending) < OCR_CONCURRENCY:
                        candidate = next(candidates, None)
                        if candidate is None:
                            break
                        number, data = candidate
                        pending[number] = asyncio.create_task(submit(data))
                    report = await pending.pop(n)
                    extra = addition(native.get(n, ""), report.pop("text"))
                    evidence.update(report, added=bool(extra))
                row = self.save(row, n, total, native, extra, evidence, bool(jpeg))
            self.error = None
        except ExtractError as exc:
            if exc.code == "limit":
                log.info("Private OCR limit reason=%s", exc.reason or "unknown")
            self.fail(row, exc.code)
        except (TimeoutError, OSError, asyncio.IncompleteReadError, ValueError):
            self.fail(row, "ocr_error")
        finally:
            for task in pending.values():
                task.cancel()
            if pending:
                await asyncio.gather(*pending.values(), return_exceptions=True)
            self.active = False

    def save(self, row, n, total, native, extra, evidence, sent):
        history = json.loads(row["evidence"])
        if (
            n != row["seen"] + 1 or n > total or row["total"] not in (0, total)
            or len(history) != row["seen"] or evidence["page"] != n
            or bool(evidence.get("added")) != bool(extra)
        ):
            raise ExtractError("mapping")
        history.append(evidence)
        # Keep the existing per-page checkpoint format. Unfinished pages are
        # never a source for FTS, even after a restart or a failed final write.
        if len(extra.encode()) > MAX_TEXT_BYTES:
            raise ExtractError("limit", reason="output")
        state = "pending"
        text = ""
        with self.store._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            self.guard(db, row)
            if extra:
                db.execute(
                    "UPDATE body_ocr SET extra=json_set(extra,?,?) WHERE digest=?",
                    (f'$."{n}"', extra, row["digest"]),
                )
                size = db.execute(
                    """SELECT sum(length(CAST(value AS BLOB))) FROM body_ocr o,
                       json_each(o.extra) WHERE o.digest=?""", (row["digest"],)
                ).fetchone()[0]
                if size > MAX_BODY_BYTES:
                    raise ExtractError("limit", reason="output")
            if n == total:
                additions = json.loads(
                    db.execute("SELECT extra FROM body_ocr WHERE digest=?", (row["digest"],)).fetchone()[0]
                )
                if (
                    any(h.get("page") != p for p, h in enumerate(history, 1))
                    or set(additions) != {str(h["page"]) for h in history if h.get("added")}
                    or any(not isinstance(t, str) or not t or _MARK.search(t) or "\x00" in t
                           for t in additions.values())
                ):
                    raise ExtractError("mapping")
                if additions:
                    text = _complete(native, additions, total)
                    state = "enriched"
                else:
                    state = "checked" if native else "no_text"
            if text:
                # The existing FTS contract has insert/delete triggers, not update.
                key = (row["digest"], row["parser"])
                db.execute(
                    "DELETE FROM body_content WHERE digest=? AND parser=? AND suffix='.pdf'", key
                )
                db.execute(
                    "INSERT INTO body_content(digest,parser,suffix,text) VALUES(?,? ,'.pdf',?)",
                    (*key, text),
                )
                db.execute(
                    """UPDATE body_job SET status='ready' WHERE digest=? AND parser=? AND status='no_text'
                              AND lower(substr(path,-4))='.pdf'""",
                    key,
                )
                db.execute("UPDATE body_plan SET updated=?", (time.time(),))
            db.execute(
                """UPDATE body_ocr SET total=?,seen=?,sent=sent+?,
                       extra=CASE WHEN ? THEN '{}' ELSE extra END,evidence=?,state=?,
                       attempts=0,due=0,updated=? WHERE digest=?""",
                (
                    total,
                    n,
                    int(sent),
                    n == total,
                    json.dumps(history),
                    state,
                    time.time(),
                    row["digest"],
                ),
            )
            return db.execute(
                "SELECT o.*,? AS path,? AS size,? AS modified,? AS generation FROM body_ocr o WHERE digest=?",
                (row["path"], row["size"], row["modified"], row["generation"], row["digest"]),
            ).fetchone()
