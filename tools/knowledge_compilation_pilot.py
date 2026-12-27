"""Replay of DeepSeek rows for synthetic, single-fragment documents.

The caller owns the complete current inventory and binds each returned row to
its original ticket. Only the approved synthetic fragment is eligible for the
pilot. See docs/SEARCH_PHASE_07.zh-CN.md for the limits of these search hints.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from library.share_index.knowledge_clues import (
    DOCUMENT_NUMBER,
    Clues,
    Fragment,
    Ticket,
    bind_fragment,
    verify_clues,
)


class CompilationPilot:
    """Single writer. Supply a private checkpoint path to resume an isolated replay."""

    def __init__(self, *, checkpoint: Path | None = None):
        self._checkpoint = checkpoint
        self._loaded = False
        self._current: dict[str, Ticket] = {}
        self._fragments: dict[str, Fragment] = {}
        self._clues: dict[Ticket, Clues] = {}
        self._titles: dict[tuple[str, str], list[Ticket]] = {}
        self._terms: dict[tuple[str, str, str], list[tuple[str, Clues]]] = {}
        self._formal: set[tuple[str, str, str]] = set()

    def refresh(self, inventory: Iterable[Fragment], *, rules: str) -> list[Ticket]:
        """Reconcile a full authorized snapshot and return outstanding work.

        Callers must distinguish a confirmed withdrawal from an unvisited path
        before supplying this inventory. A partial scan is insufficient.
        """
        # Fence the previous inventory first. A failed refresh must not leave
        # previously authorized work readable, even if the failure is unrelated.
        previous, compiled = self._current, self._clues
        loaded = self._loaded
        self._loaded = False
        self._current = {}
        self._fragments = {}
        self._clues = {}
        self._titles = {}
        self._terms = {}
        self._formal.clear()
        current = {}
        fragments = {}
        titles: dict[tuple[str, str], list[Ticket]] = {}
        seen = set()
        for doc in inventory:
            if doc.id in seen:
                raise ValueError("Duplicate source identity")
            seen.add(doc.id)
            candidate = bind_fragment(doc, rules)
            if candidate is None:
                continue
            ticket = previous.get(doc.id)
            if ticket is None or ticket.fingerprint != candidate.fingerprint:
                ticket = candidate
            current[doc.id] = ticket
            fragments[doc.id] = doc
            for number in set(DOCUMENT_NUMBER.findall(doc.title)):
                titles.setdefault((doc.scope, number), []).append(ticket)
        # A new process must validate the checkpoint against a fresh inventory.
        # Restored clues bind to new tickets. Old workers cannot publish again.
        if self._checkpoint is not None and not loaded:
            retained = self._restore(self._checkpoint, current, fragments)
        else:
            retained = {t: compiled[t] for t in current.values() if t in compiled}
            if self._checkpoint is not None and len(retained) != len(compiled):
                self._write(retained.values())
        self._current = current
        self._fragments = fragments
        self._titles = titles
        for ticket, clues in retained.items():
            self._index(fragments[ticket.id], clues)
        self._loaded = True
        return [t for t in current.values() if t not in self._clues]

    def _restore(
        self, path: Path, current: dict[str, Ticket], fragments: dict[str, Fragment]
    ) -> dict[Ticket, Clues]:
        try:
            records = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(records, list):
            raise ValueError("Invalid compilation checkpoint")
        compiled = {}
        seen = set()
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("source"), dict):
                raise ValueError("Invalid checkpoint record")
            key = record["source"].get("id")
            if not isinstance(key, str) or key in seen:
                raise ValueError("Invalid or duplicate checkpoint identity")
            seen.add(key)
            ticket = current.get(key)
            if ticket is None or record["source"] != asdict(ticket):
                continue
            # Only approved term entries can contribute persisted aliases.
            # Recheck those pairs and the references against today's source.
            checked = verify_clues(
                fragments[key],
                ticket,
                {
                    "id": key,
                    "role": "术语" if record.get("aliases") else "导航",
                    "quote": record.get("quote"),
                    "aliases": record.get("aliases"),
                    "refs": record.get("refs"),
                },
            )
            rejected = record.get("rejected")
            if (
                checked.rejected
                or type(record.get("start")) is not int
                or checked.start != record.get("start")
                or record["aliases"] != [list(pair) for pair in checked.aliases]
                or record["refs"] != list(checked.refs)
                or not isinstance(rejected, list)
                or any(reason not in ("alias", "reference") for reason in rejected)
            ):
                raise ValueError("Invalid checkpoint evidence")
            compiled[ticket] = replace(checked, rejected=tuple(rejected))
        if len(compiled) != len(records):
            self._write(compiled.values())
        return compiled

    def _write(self, clues: Iterable[Clues]) -> None:
        path = self._checkpoint
        if path is None:
            raise ValueError("Configure a checkpoint path first")
        handle = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
        temp = Path(handle.name)
        try:
            with handle as f:
                json.dump([asdict(item) for item in clues], f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)

    def checkpoint(self) -> None:
        """Save the current batch's verified clues, excluding drafts and raw model rows."""
        if not self._loaded:
            raise ValueError("Refresh the inventory before saving")
        self._write(self._clues.values())

    def ticket(self, source_id: str) -> Ticket:
        ticket = self._current.get(source_id)
        if ticket is None:
            raise ValueError("Stale or unauthorized fragment")
        return ticket

    def _check(self, ticket: Ticket) -> Fragment:
        if self._current.get(ticket.id) is not ticket:
            raise ValueError("Stale or unauthorized fragment")
        return self._fragments[ticket.id]

    def publish(self, ticket: Ticket, row: dict) -> Clues:
        doc = self._check(ticket)
        if ticket in self._clues:
            raise ValueError("Duplicate compilation result")
        clues = verify_clues(doc, ticket, row)
        self._index(doc, clues)
        return clues

    def _index(self, doc: Fragment, clues: Clues) -> None:
        self._clues[clues.source] = clues
        for spoken, formal in clues.aliases:
            key = (doc.scope, doc.subject, spoken)
            self._terms.setdefault(key, []).append((formal, clues))
            self._formal.add((doc.scope, doc.subject, formal))

    def alternatives(self, scope: str, subject: str, term: str) -> dict[str, list[Clues]]:
        """Exact, caller-selected term. Keep conflicting expansions with their sources."""
        choices: dict[str, list[Clues]] = {}
        for formal, clues in self._terms.get((scope, subject, term), ()):
            self._check(clues.source)
            choices.setdefault(formal, []).append(clues)
        return choices

    def targets(self, ticket: Ticket, number: str) -> tuple[Ticket, ...]:
        """Resolve at use time. Multiple current matches require clarification."""
        doc = self._check(ticket)
        clues = self._clues.get(ticket)
        if clues is None or number not in clues.refs:
            return ()
        return tuple(self._titles.get((doc.scope, number), ()))

    def read_order(self, scope: str, ranked: list[Ticket], *, term: str = "") -> list[Ticket]:
        """Try one unique reference from the first five within a three-read budget."""
        seeds = list(dict.fromkeys(ranked[:5]))
        for ticket in seeds:
            if self._check(ticket).scope != scope:
                raise ValueError("Out-of-scope candidate")
        if not seeds:
            return []
        subject = self._fragments[seeds[0].id].subject
        choices = set(self.alternatives(scope, subject, term)) if term else set()
        if (scope, subject, term) in self._formal:
            choices.add(term)
        expansion = next(iter(choices)) if len(choices) == 1 else None
        for rank, ticket in enumerate(seeds):
            clues = self._clues.get(ticket)
            if not clues or len(clues.refs) != 1:
                continue
            doc = self._fragments[ticket.id]
            # Later matches can displace both supporting documents. Require
            # a unique, scoped term in the actual quote that carries the link.
            if rank >= 2:
                if doc.subject != subject or not expansion:
                    continue
                if not any(
                    expansion in sentence and clues.refs[0] in sentence
                    for sentence in re.split(r"[。！？；\n]", clues.quote)
                ):
                    continue
            external = set(DOCUMENT_NUMBER.findall(doc.text)).difference(
                DOCUMENT_NUMBER.findall(doc.title)
            )
            if external != set(clues.refs):
                continue
            targets = self.targets(ticket, clues.refs[0])
            if len(targets) == 1:
                return list(dict.fromkeys([seeds[0], ticket, targets[0], *seeds]))[:3]
        return seeds[:3]
