"""SMB catalogue with optional scoped extraction and publication after release."""
from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from itertools import zip_longest

from library.share_index.connector import CatalogueSession, ConnectorError
from library.share_index import partitions
from library.share_index.navigation import DirectoryHint, directory_hint, notice_reply
from library.share_index.path_hints import EXACT_TITLE, norm, title_rank
from library.share_index.question import (
    RELATED_HINT,
    QuestionScope,
    parse_question,
    prefers_recent,
    project_folder_query,
    related_terms,
)
from library.share_index.store import IndexStore
from library.source_catalog.manifest import InventoryLedger

_RESULT_LIMIT = 25
_PATH_PREFIX = 15


def _interleave(groups: list[dict]) -> dict:
    """Give each phrase a turn at every rank, retaining the first occurrence."""
    if len(groups) == 1:
        return groups[0]
    ranked = {}
    for row in zip_longest(*(group.items() for group in groups)):
        for entry in row:
            if entry is not None:
                ranked.setdefault(*entry)
    return ranked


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
            # Incremental refresh can replace items within one generation.
            db.execute("BEGIN")
            request = parse_question(query)
            scope = request.scope if request else QuestionScope.parse(query)
            folder = project_folder_query(query, scope)
            hint = directory_hint(query, scope) if request is None else None
            related = related_terms(query, scope) if self.bodies else ()
            if request is None and not hint and not related and not scope.formats and not folder:
                return self._search_terms(db, (query,))
            if scope.ambiguous or (request and not request.terms and scope.label() and not folder):
                return []
            scopes = []
            if scope.codes or scope.stages or scope.regions:
                # A different project's notes may quote the whole question.
                # Confirm explicit scope before either retrieval channel runs.
                rows = db.execute(
                    """SELECT i.path FROM items i JOIN binding b ON b.published=i.generation
                    WHERE b.root=? AND i.directory=1""", ("broker:" + self.source,),
                )
                scopes = scope.directories(row[0] for row in rows)
                if not scopes:
                    return []
                # Test each FTS match against its ancestors, not every root in
                # the catalogue. A subdirectory may introduce a conflicting ID.
                roots = set(scopes)

                def in_scope(path: str) -> bool:
                    directory = path.rpartition('/')[0]
                    parent = directory
                    while parent:
                        if parent in roots:
                            return scope.matches_path(path)
                        parent = parent.rpartition('/')[0]
                    return False

                db.create_function("in_question_scope", 1, in_scope)
                if folder:
                    # The confirmed roots and per-path predicate supply all
                    # constraints. Directory names need not contain a literal label.
                    entries = self._path_metadata(db, "", tuple(scopes), rank_titles=False)
                    return self._hits(list(entries), {p: size for p, (size, _) in entries.items()}, {})
            elif scope.formats:
                in_scope = scope.matches_path
                db.create_function("in_question_scope", 1, in_scope)
            else:
                hits = self._search_terms(db, (query,))
                if hits or (request and not request.terms):
                    return hits
            if request:
                hits = self._search_terms(
                    db, request.terms, tuple(scopes), question=query,
                    page_title=request.title if request.page else None, scoped=bool(scope.formats),
                )
                if not hits and request.fallback:
                    hits = self._search_terms(db, request.fallback, tuple(scopes), question=query, scoped=bool(scope.formats))
                if hits or request.page:
                    return hits
                hint = directory_hint(query, scope)
            elif scopes or scope.formats:
                hits = self._search_terms(db, (query,), tuple(scopes), question=query, scoped=bool(scope.formats))
                if hits:
                    return hits
            hits = []
            if hint:
                if scope.formats and not scopes:
                    hits = self._related(db, hint, (), scoped=True)
                else:
                    hits = self._related(db, hint, tuple(scopes))
            if hits or not related:
                return hits
            # The same FTS query enforces publication, scope and grant before
            # LIMIT. Partial overlap only suggests documents to investigate.
            # Directory hints can temporarily narrow in_question_scope to
            # filename candidates. A new FTS search needs the whole scope.
            if scopes or scope.formats:
                db.create_function("in_question_scope", 1, in_scope)
            matches = self.bodies.match_ids(
                db, related[0], scoped=bool(scopes or scope.regions or scope.formats), alternatives=related[1:],
            )
            selected = self._rank_related(db, query, matches)
            return self._hits(selected, {}, dict.fromkeys(selected, RELATED_HINT))

    @staticmethod
    def _rank_related(db, query: str, matches: dict[str, int]) -> list[str]:
        """Use the title and opening to break broad matches; keep BM25 on ties."""
        if len(matches) < 2:
            return list(matches)
        pairs = set(re.findall(r"(?=([一-鿿]{2}))", query))
        # Only current, authorized FTS winners (at most 25). Text stays in the
        # private index process, including when the opening contains OCR.
        openings = dict(db.execute(
            "SELECT id,substr(text,1,1800) FROM body_content WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(matches.values())),),
        ))

        def coverage(path):
            name = path.rpartition("/")[2]
            opening = openings[matches[path]]
            return sum((pair in opening) + 2 * (pair in name) for pair in pairs)

        return sorted(matches, key=coverage, reverse=True)

    def _related(self, db, hint: DirectoryHint, scopes: tuple[str, ...], *, scoped: bool = False) -> list[dict]:
        """Return a small number of location hints from the same authorized snapshot."""
        directories = "json_each(?) s CROSS JOIN" if scopes else ""
        bounds = "AND i.path>=s.value||'/' AND i.path<s.value||'0'" if scopes else ""
        # Run the cheap literal test before the Python ancestor conflict check.
        allowed = "AND in_question_scope(i.path)" if scopes or scoped else ""
        params = (json.dumps(scopes),) if scopes else ()
        rows = db.execute(
            f"""SELECT i.path,i.size FROM {directories} items i
                JOIN binding b ON b.published=i.generation JOIN saved_grant g ON g.state='active'
                WHERE i.directory=0 AND b.root=? {bounds} AND instr(i.path,?) {allowed}""",
            (*params, "broker:" + self.source, hint.title),
        )
        choices = {}
        for path, size in rows:
            match = hint.match(path)
            if match:
                choices[path] = (*match, size)
        if not choices:
            if self.bodies and (scopes or scoped) and not hint.examples:
                return self._opening_hits(db, hint)
            return []
        confirmed = {}
        if self.bodies:
            # These paths already passed the original scope checks. Restrict
            # the last FTS lookup to the eligible subset before its own limit.
            db.create_function("in_question_scope", 1, choices.__contains__)
            confirmed = self.bodies.match_ids(db, hint.title, scoped=True)
        ranked = []
        for path, (named, _, _) in choices.items():
            if named or path in confirmed:
                ranked.append((path not in confirmed, -title_rank(path, hint.title), len(path), path))
        selected = []
        projects = set()
        contents = set()
        for _, _, _, path in sorted(ranked):
            _, project, _ = choices[path]
            content = confirmed.get(path)
            if (project and project in projects) or (content is not None and content in contents):
                continue
            projects.add(project)
            if content is not None:
                contents.add(content)
            selected.append(path)
            if len(selected) == 5:
                break
        # Locate the canonical document kind only in the final, FTS-confirmed
        # files. A matching title by itself cannot establish a physical page.
        visible = {path: confirmed[path] for path in selected if path in confirmed}
        locations = self.bodies.locations(db, (hint.title,), visible) if self.bodies and visible else {}
        sizes = {path: f"{choices[path][2]:,} B" for path in selected}
        return self._hits(selected, sizes, locations)

    def _opening_hits(self, db, hint: DirectoryHint) -> list[dict]:
        """Try the archived first-page heading when scoped names give no clue."""
        # match_ids applies the original scope, current revision and grant
        # before LIMIT. Inspect one extra character to detect clipped headings.
        matches = self.bodies.match_ids(db, hint.title, scoped=True)
        selected = {}
        checked = set()
        for path, key in matches.items():
            if key in checked or not path.lower().endswith(".pdf"):
                continue
            if not hint.compatible_name(path.rpartition("/")[2]):
                continue
            checked.add(key)
            opening = db.execute(
                "SELECT substr(text, 1, 181) FROM body_content WHERE id=?", (key,)
            ).fetchone()[0]
            if hint.opening_title(opening):
                selected[path] = key
                if len(selected) == 5:
                    break
        locations = self.bodies.locations(db, (hint.title,), selected)
        return self._hits(list(selected), {}, locations)

    def _path_metadata(
        self, db, query: str, scopes: tuple[str, ...], *, rank_titles: bool, scoped: bool = False,
    ) -> dict[str, tuple[str, int]]:
        # SQLite lower() folds ASCII letters only. Skip per-path folding when
        # it cannot change whether the literal matches.
        match = "instr(i.path, ?)"
        if any(c.isascii() and c.isalpha() for c in query):
            match = "instr(lower(i.path), lower(?))"
        # Each non-overlapping directory drives its own indexed path range.
        # '/' sorts immediately before '0', including for literal % and _.
        directories = ""
        bounds = ""
        priority = "path_title_rank(i.path, ?)" if rank_titles else "0"
        params = (norm(query),) if rank_titles else ()
        if scopes:
            directories = "json_each(?) s CROSS JOIN"
            bounds = "AND i.path>=s.value||'/' AND i.path<s.value||'0'"
            params += (json.dumps(scopes),)
        if scopes or scoped:
            match += " AND in_question_scope(i.path)"
        # item_types covers generation, directory and path. Look up file
        # sizes only for the short list, even after SQLite runs ANALYZE.
        rows = db.execute(
            f"""WITH candidates AS (
                SELECT i.generation,i.path,{priority} AS named
                FROM {directories} items i JOIN binding b ON b.published=i.generation
                WHERE i.directory=0 AND b.root=? {bounds} AND {match}
                ORDER BY named DESC,length(i.path),i.path LIMIT ?
            )
            SELECT c.path,f.size,f.modified FROM candidates c CROSS JOIN items f
            ON f.generation=c.generation AND f.path=c.path
            ORDER BY c.named DESC,length(c.path),c.path""",
            (*params, "broker:" + self.source, query, _RESULT_LIMIT),
        )
        return {path: (f"{size:,} B", int(modified)) for path, size, modified in rows}

    def _question_leads(self, db, question, terms, paths, bodies, metadata) -> dict:
        # The name of a text hit can be outside the top 25 shortest paths.
        # Check the actual filename and fetch metadata for just those hits.
        groups = []
        missing = set()
        for term, texts in zip(terms, bodies, strict=True):
            folded = term.casefold()
            both = [p for p in texts if folded in p.rsplit('/', 1)[-1].casefold()]
            missing.update(p for p in both if p not in metadata)
            groups.append(both)
        if missing:
            rows = db.execute(
                """SELECT i.path,i.size,i.modified FROM binding b CROSS JOIN json_each(?) h
                CROSS JOIN items i ON i.generation=b.published AND i.path=h.value
                WHERE b.root=? AND i.directory=0""",
                (json.dumps(sorted(missing)), "broker:" + self.source),
            )
            for path, size, modified in rows:
                metadata[path] = (f"{size:,} B", int(modified))

        recent = prefers_recent(question)
        leads = []
        for term, both, names, texts in zip(terms, groups, paths, bodies, strict=True):
            if recent:
                both.sort(key=lambda p: metadata[p][1], reverse=True)
            elif names and both:
                # Reserve one exact title per subject even when only other
                # files have an indexed body. Prefer a readable tie.
                title = norm(term)
                first = next(iter(names))
                if title_rank(first, title) == EXACT_TITLE:
                    exact = next((p for p in both if title_rank(p, title) == EXACT_TITLE), first)
                    both.insert(0, exact)
            # Reserve the first round for every requested subject, even when
            # one phrase has only a path or only a body match.
            if not both and (names or texts):
                both = [next(iter(names or texts))]
            leads.append(dict.fromkeys(both))
        return _interleave(leads)

    def _search_terms(
        self, db, terms: tuple[str, ...], scopes: tuple[str, ...] = (), *, question: str = "",
        page_title: str | None = None, scoped: bool = False,
    ) -> list[dict]:
        # Compile only matching names, before LIMIT. Literal lookup keeps its
        # historical path order, including exact paths and folder fragments.
        notice = terms[0] if question and len(terms) == 1 and page_title is None else ""
        rank_replies = notice.endswith(("通知", "通知书"))
        if question:
            def rank(path, term):
                return -1 if notice_reply(path, term) else title_rank(path, term)

            db.create_function("path_title_rank", 2, rank if rank_replies else title_rank, deterministic=True)
        paths = [self._path_metadata(db, term, scopes, rank_titles=bool(question), scoped=scoped) for term in terms]
        metadata = _interleave(paths)
        selected = list(metadata)[:_RESULT_LIMIT]
        locations = {}
        if self.bodies:
            bodies = [
                self.bodies.match_ids(db, term, scoped=bool(scopes or scoped), prefer_title=page_title)
                for term in terms
            ]
            matches = _interleave(bodies)
            if page_title is not None:
                order = dict.fromkeys([*matches, *selected])
            else:
                leads = self._question_leads(db, question, terms, paths, bodies, metadata) if question else {}
                order = dict.fromkeys([*leads, *selected[:_PATH_PREFIX], *matches, *selected])
            # A body match can reintroduce a reply ahead of the notice.
            if rank_replies:
                selected = sorted(order, key=lambda path: notice_reply(path, notice))[:_RESULT_LIMIT]
            else:
                selected = list(order)[:_RESULT_LIMIT]
            visible = {path: matches[path] for path in selected if path in matches}
            locations = self.bodies.locations(db, terms, visible, page_first=page_title is not None)
            if page_title is not None:
                selected = list(dict.fromkeys([*locations, *selected]))

        sizes = {path: size for path, (size, _) in metadata.items()}
        return self._hits(selected, sizes, locations)

    @staticmethod
    def _hits(selected: list[str], sizes: dict[str, str], locations: dict[str, str]) -> list[dict]:
        hits = []
        for path in selected:
            hints = [source[path] for source in (sizes, locations) if path in source]
            hits.append(dict(id=path, path=path, excerpt=" · ".join(hints)))
        return hits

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
