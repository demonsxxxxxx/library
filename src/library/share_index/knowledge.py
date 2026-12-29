"""Opt-in durable compilation for an isolated catalogue of synthetic sources.

The caller supplies a trusted, complete fragment inventory for one path. Tasks
carry identities only. A result must still match the private catalogue when
published. No model, transport or service is started by this module.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import groupby
from pathlib import PurePosixPath
from threading import Lock
from uuid import uuid4
from weakref import WeakSet

from .body import BodyQueue
from .extract import PUBLISHED_READERS
from .knowledge_clues import Clues, Fragment, Ticket, bind_fragment, verify_clues

_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS knowledge_task(
    id TEXT PRIMARY KEY NOT NULL,
    path TEXT NOT NULL, locator TEXT NOT NULL, scope TEXT NOT NULL,
    subject TEXT NOT NULL, title TEXT NOT NULL,
    digest TEXT NOT NULL, parser INTEGER NOT NULL, suffix TEXT NOT NULL,
    start INTEGER NOT NULL CHECK(start>=0), length INTEGER NOT NULL CHECK(length>0),
    rules TEXT NOT NULL, fingerprint TEXT NOT NULL,
    token TEXT, deadline REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
    verified INTEGER NOT NULL DEFAULT 0 CHECK(verified IN (0,1)),
    CHECK((token IS NULL AND deadline=0) OR
          (token IS NOT NULL AND deadline>0 AND verified=0)),
    UNIQUE(path,locator)
);
CREATE INDEX IF NOT EXISTS knowledge_pending ON knowledge_task(rules,verified,deadline);
CREATE INDEX IF NOT EXISTS knowledge_content ON knowledge_task(digest,parser,suffix);
CREATE INDEX IF NOT EXISTS knowledge_claims ON knowledge_task(token) WHERE token IS NOT NULL;
CREATE TABLE IF NOT EXISTS knowledge_link(
    task TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('alias','reference')),
    term TEXT NOT NULL, target TEXT NOT NULL,
    start INTEGER NOT NULL CHECK(start>=0), length INTEGER NOT NULL CHECK(length>0),
    PRIMARY KEY(task,kind,term,target)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS knowledge_terms ON knowledge_link(term);

-- Private index connections can have foreign key enforcement disabled.
CREATE TRIGGER IF NOT EXISTS knowledge_drop_links AFTER DELETE ON knowledge_task BEGIN
    DELETE FROM knowledge_link WHERE task=OLD.id;
END;
-- Both full and incremental publication populate changes before writing published.
-- Incremental updates can assign the SAME generation again.
CREATE TRIGGER IF NOT EXISTS knowledge_delta AFTER UPDATE OF published ON binding BEGIN
    DELETE FROM knowledge_task WHERE path IN (SELECT path FROM changes);
    DELETE FROM knowledge_task WHERE NEW.published IS NULL;
END;
CREATE TRIGGER IF NOT EXISTS knowledge_unbind AFTER DELETE ON body_job BEGIN
    DELETE FROM knowledge_task WHERE path=OLD.path;
END;
CREATE TRIGGER IF NOT EXISTS knowledge_repoint AFTER UPDATE OF parser ON body_job
WHEN OLD.parser!=NEW.parser BEGIN
    DELETE FROM knowledge_task WHERE path=OLD.path;
END;
CREATE TRIGGER IF NOT EXISTS knowledge_replan AFTER UPDATE OF policy ON body_plan
WHEN OLD.policy IS NOT NEW.policy BEGIN
    DELETE FROM knowledge_task;
END;
-- OCR completion replaces the text while digest, parser and suffix may all match.
CREATE TRIGGER IF NOT EXISTS knowledge_rewrite AFTER DELETE ON body_content BEGIN
    DELETE FROM knowledge_task WHERE digest=OLD.digest AND parser=OLD.parser AND suffix=OLD.suffix;
END;
CREATE TRIGGER IF NOT EXISTS knowledge_revoke AFTER DELETE ON saved_grant BEGIN
    DELETE FROM knowledge_task;
END;
-- Resume with the same sealed grant preserves previously verified links.
CREATE TRIGGER IF NOT EXISTS knowledge_new_grant AFTER UPDATE OF envelope ON saved_grant
WHEN NEW.envelope IS NOT OLD.envelope BEGIN
    DELETE FROM knowledge_task;
END;
CREATE TRIGGER IF NOT EXISTS knowledge_pause AFTER UPDATE OF state ON saved_grant
WHEN NEW.state!='active' BEGIN
    UPDATE knowledge_task SET token=NULL,deadline=0 WHERE token IS NOT NULL;
END;
"""

# Probe each candidate's current path. Without statistics, SQLite can otherwise
# start a single-link lookup by scanning the entire published generation.
_SOURCE = """
    CROSS JOIN items i ON i.path=j.path AND i.generation=b.published AND i.directory=0
        AND i.modified=j.modified AND i.size=j.size
    JOIN body_plan p ON p.generation=b.published AND p.policy=:policy AND p.error IS NULL
    JOIN saved_grant g ON g.state='active'
    JOIN state s ON s.source=:source
    JOIN body_content c ON c.digest=j.digest AND c.parser=j.parser
        AND lower(substr(j.path,-length(c.suffix)))=c.suffix
    WHERE b.root=:root AND j.parser IN (:prior,:parser) AND j.status='ready'
"""
_CURRENT = (
    """
    CROSS JOIN body_job j ON j.path=t.path AND j.digest=t.digest AND j.parser=t.parser
    JOIN binding b ON b.root=:root
"""
    + _SOURCE
    + " AND c.suffix=t.suffix AND t.rules=:rules"
)


@dataclass(frozen=True)
class Claim:
    id: str
    token: str
    fingerprint: str


@dataclass(frozen=True)
class Link:
    """An internal navigation hint with a character range in the archived body."""

    kind: str
    target: str
    path: str
    revision: str
    locator: str
    start: int
    length: int


class KnowledgeIndex:
    """Explicitly install the two tables in a synthetic private catalogue."""

    # One catalogue instance per owner lease. Workers share that instance.
    _owners: WeakSet = WeakSet()
    _startup = Lock()

    def __init__(self, queue: BodyQueue, *, rules: str):
        if not rules.strip():
            raise ValueError("Missing compilation rules version")
        self.queue = queue
        self.rules = rules
        with self._startup:
            if queue.store not in self._owners:
                with queue.store._transaction() as db:
                    db.executescript(_SCHEMA)
                    db.execute(
                        "UPDATE knowledge_task SET token=NULL,deadline=0 WHERE token IS NOT NULL"
                    )
                self._owners.add(queue.store)

    def _params(self) -> dict:
        return dict(
            source=self.queue.store.source,
            root="broker:" + self.queue.store.source,
            policy=self.queue.plan.key,
            prior=PUBLISHED_READERS[0],
            parser=PUBLISHED_READERS[1],
            rules=self.rules,
        )

    def refresh(self, path: str, inventory: Iterable[Fragment]) -> int:
        """Replace one file's inventory. Return the number of new tasks."""
        inventory = tuple(inventory)
        withdrawn = [doc.id for doc in inventory if not doc.eligible]
        if withdrawn:
            # Commit explicit denials first. A bad sibling must never restore
            # the withdrawn fragment's links or an outstanding worker token.
            with self.queue.store._transaction() as db:
                db.execute("BEGIN IMMEDIATE")
                if not self.queue.store._bound(db):
                    raise ValueError("Source binding changed")
                db.executemany(
                    "DELETE FROM knowledge_task WHERE path=? AND id=?",
                    ((path, key) for key in withdrawn),
                )
        with self.queue.store._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            source = db.execute(
                "SELECT j.digest,j.size,c.text,j.parser FROM body_job j JOIN binding b ON b.root=:root "
                + _SOURCE
                + " AND j.path=:path",
                dict(self._params(), path=path),
            ).fetchone()
            if not source or not self.queue.plan.accepts(path, source[1]):
                raise ValueError("No authorized current source")
            digest, _, text, parser = source
            suffix = PurePosixPath(path).suffix.lower()
            if (
                suffix == ".pdf"
                and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='body_ocr'"
                ).fetchone()
                and db.execute(
                    "SELECT 1 FROM body_ocr WHERE digest=? AND parser=? AND state='enriched'",
                    (digest, parser),
                ).fetchone()
            ):
                raise ValueError("OCR-enriched source is ineligible")

            previous = dict(
                db.execute("SELECT id,fingerprint FROM knowledge_task WHERE path=?", (path,))
            )
            pending = []
            seen = set()
            for fragment in inventory:
                if fragment.id in seen:
                    raise ValueError("Duplicate source identity")
                seen.add(fragment.id)
                ticket = bind_fragment(fragment, self.rules)
                if ticket is None:
                    continue
                start = text.find(fragment.text)
                if (
                    digest != ticket.revision
                    or not fragment.text.strip()
                    or start < 0
                    or text.find(fragment.text, start + 1) >= 0
                ):
                    raise ValueError("Expected one current source fragment")
                if previous.get(ticket.id) == ticket.fingerprint:
                    del previous[ticket.id]
                    continue
                pending.append(
                    (
                        ticket.id,
                        path,
                        ticket.locator,
                        fragment.scope,
                        fragment.subject,
                        fragment.title,
                        digest,
                        parser,
                        suffix,
                        start,
                        len(fragment.text),
                        self.rules,
                        ticket.fingerprint,
                    )
                )
            db.executemany("DELETE FROM knowledge_task WHERE id=?", ((key,) for key in previous))
            db.executemany(
                """INSERT INTO knowledge_task(
                id,path,locator,scope,subject,title,digest,parser,suffix,start,length,rules,fingerprint
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                pending,
            )
            return len(pending)

    def claim(self, *, limit: int, lease_seconds: float = 60) -> list[Claim]:
        """Reserve a batch for processing outside the writer transaction."""
        if limit <= 0 or lease_seconds <= 0:
            raise ValueError("Expected a positive batch and lease")
        with self.queue.store._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            rows = db.execute(
                "SELECT t.id,t.fingerprint FROM knowledge_task t "
                + _CURRENT
                + """
                AND t.verified=0 AND t.deadline<=:now
                ORDER BY t.deadline,t.rowid LIMIT :limit""",
                dict(self._params(), now=now, limit=limit),
            )
            jobs = [Claim(key, uuid4().hex, fingerprint) for key, fingerprint in rows]
            db.executemany(
                """UPDATE knowledge_task SET token=?,deadline=?,attempts=attempts+1
                            WHERE id=?""",
                ((job.token, now + lease_seconds, job.id) for job in jobs),
            )
            return jobs

    def publish(self, job: Claim, row: dict) -> Clues:
        """Recheck the lease and literal evidence in the same transaction as the links."""
        with self.queue.store._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                """SELECT t.scope,t.subject,t.title,t.digest,t.locator,t.start,
                         substr(c.text,t.start+1,t.length) AS fragment FROM knowledge_task t """
                + _CURRENT
                + """ AND t.id=:id AND t.token=:token AND t.fingerprint=:fp
                   AND t.deadline>:now AND t.verified=0""",
                dict(
                    self._params(), id=job.id, token=job.token, fp=job.fingerprint, now=time.time()
                ),
            ).fetchone()
            if not current:
                raise ValueError("Stale or unauthorized compilation")
            scope, subject, title, revision, locator, start, text = current
            source = Fragment(
                job.id, scope, subject, title, revision, locator, text, "synthetic", True
            )
            ticket = bind_fragment(source, self.rules)
            if ticket is None or ticket.fingerprint != job.fingerprint:
                raise ValueError("Changed fragment")
            verified = verify_clues(source, ticket, row)
            links = [("alias", spoken, formal) for spoken, formal in verified.aliases]
            links.extend(("reference", number, number) for number in verified.refs)
            db.executemany(
                """INSERT INTO knowledge_link(task,kind,term,target,start,length)
                VALUES(?,?,?,?,?,?)""",
                (
                    (job.id, kind, term, target, start + verified.start, len(verified.quote))
                    for kind, term, target in links
                ),
            )
            db.execute(
                "UPDATE knowledge_task SET verified=1,token=NULL,deadline=0 WHERE id=?", (job.id,)
            )
            return verified

    def verified(self, scope: str) -> list[tuple[Fragment, Clues]]:
        """Rebuild one small synthetic replay from a single authorized snapshot.

        Targets without links need only their identity and title. Recheck linked
        fragments against the original source before using their saved edges.
        """
        result = []
        with self.queue.store._transaction() as db:
            rows = db.execute(
                """SELECT t.id,t.subject,t.title,t.digest,t.locator,t.fingerprint,t.verified,
                          l.kind,l.term,l.target,l.start-t.start AS offset,l.length,
                          CASE WHEN l.task IS NOT NULL THEN substr(c.text,t.start+1,t.length)
                               ELSE '' END AS fragment
                   FROM knowledge_task t LEFT JOIN knowledge_link l ON l.task=t.id """
                + _CURRENT
                + " AND t.scope=:scope ORDER BY t.id,l.kind,l.term,l.target",
                dict(self._params(), scope=scope),
            )
            for key, group in groupby(rows, lambda row: row["id"]):
                links = list(group)
                first = links[0]
                # A pending title can invalidate an apparently unique reference.
                if not first["verified"]:
                    raise ValueError("Incomplete compilation snapshot")
                doc = Fragment(
                    key,
                    scope,
                    first["subject"],
                    first["title"],
                    first["digest"],
                    first["locator"],
                    first["fragment"],
                    "synthetic",
                    True,
                )
                ticket = Ticket(key, doc.revision, doc.locator, first["fingerprint"])
                if first["kind"] is None:
                    result.append((doc, Clues(ticket, "", 0, (), (), ())))
                    continue
                current = bind_fragment(doc, self.rules)
                if current is None or current.fingerprint != ticket.fingerprint:
                    raise ValueError("Changed compilation source")
                start, length = first["offset"], first["length"]
                if not 0 <= start < start + length <= len(doc.text) or any(
                    (row["offset"], row["length"]) != (start, length) for row in links
                ):
                    raise ValueError("Invalid saved quotation range")
                aliases = [[r["term"], r["target"]] for r in links if r["kind"] == "alias"]
                refs = [r["term"] for r in links if r["kind"] == "reference"]
                clues = verify_clues(
                    doc,
                    ticket,
                    dict(
                        id=key,
                        role="术语" if aliases else "导航",
                        aliases=aliases,
                        refs=refs,
                        quote=doc.text[start : start + length],
                    ),
                )
                result.append((doc, clues))
        return result

    def links(self, scope: str, subject: str, term: str) -> list[Link]:
        """Return all current alternatives for the caller's exact subject and term."""
        with self.queue.store._transaction() as db:
            rows = db.execute(
                """SELECT l.kind,l.target,t.path,t.digest,t.locator,l.start,l.length
                   FROM knowledge_link l CROSS JOIN knowledge_task t ON t.id=l.task """
                + _CURRENT
                + """ AND t.verified=1 AND t.scope=:scope AND t.subject=:subject
                   AND l.term=:term ORDER BY t.path,t.locator,l.kind,l.target""",
                dict(self._params(), scope=scope, subject=subject, term=term),
            )
            return [Link(*row) for row in rows]
