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
from dataclasses import asdict, astuple, dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from library.document_revisions.archive import sha256


# The pilot corpus uses letter-number identifiers. Match whole identifiers,
# including at Chinese word boundaries, so AB-123 cannot match AB-123-4.
_NUMBER = re.compile(r"(?<![A-Za-z0-9_-])[A-Z]{2,6}-[0-9]{3,8}(?![A-Za-z0-9_-])")
_QUALIFIED = re.compile(
    r"可能|不再|不是|并非|不得|不等于|不代表|旧称|曾用|停用|失效|废止|撤销|撤回|已取消|尚未生效"
)
_CONDITIONAL = re.compile(
    r"只有|如果|仅在|改指|改称|改为|改用|原指|曾指|过去|此前|去年|旧版|旧时|旧规"
    r"|临时|代号|提议|拟定|拟将|未获|未通过|建议|待批"
)


@dataclass(frozen=True)
class Fragment:
    """Trusted inventory fields. The ID identifies one source location across edits."""

    id: str
    scope: str
    subject: str
    title: str
    revision: str
    locator: str
    text: str
    origin: str
    allowed: bool


@dataclass(frozen=True, eq=False)
class Ticket:
    """Object identity fences delayed work, even after removal and identical re-add."""

    id: str
    revision: str
    locator: str
    fingerprint: str


@dataclass(frozen=True)
class Clues:
    source: Ticket
    quote: str
    start: int
    aliases: tuple[tuple[str, str], ...]
    refs: tuple[str, ...]
    rejected: tuple[str, ...]


def _directed_pair(quote: str, pair: object, *, following: str) -> bool:
    if not isinstance(pair, list) or len(pair) != 2:
        return False
    if not all(isinstance(term, str) and term.strip() and quote.count(term) == 1 for term in pair):
        return False
    spoken, formal = pair
    left, right = quote.index(spoken), quote.index(formal)
    if left == right or spoken in formal or formal in spoken:
        return False
    lines = quote.splitlines()
    if len(lines) == 2 and "｜" in lines[0]:
        columns = lines[0].split("｜")
        return (
            len(columns) >= 2
            and columns[0].endswith(("用语", "俗称", "简称"))
            and columns[1].endswith(("名称", "术语"))
            and lines[1].split("｜")[:2] == pair
        )
    if left < right:
        middle = quote[left + len(spoken) : right]
        if re.fullmatch(r"[”’]?[，,]?说的是[“‘]?", middle):
            # The quote may stop before the second option of a question.
            tail = quote[right + len(formal) :] + following
            return not re.search(r"还是|或|[?？]", re.split(r"[。！；\n]", tail, maxsplit=1)[0])
        if re.fullmatch(r"[”’]?是[“‘]?", middle):
            return bool(re.match(r"[”’]?的(?:简称|俗称|别称)", quote[right + len(formal) :]))
        cue = r"(?<!就)叫(?!作|做)|对应|登记为|指|用语为|写作|就是|表示|即(?!将)|(?<![简俗])称为|正式名称是"
    else:
        middle = quote[right + len(formal) : left]
        cue = r"叫作|叫做|简称为|俗称|就叫"
    # Keep the relation in one clause. A cue introducing another object before
    # a comma cannot connect the candidate on the far side of that comma.
    if re.search(r"[。！？；\n]|才|之后|然后|完成后", middle):
        return False
    return bool(re.search(cue, re.split(r"[，,]", middle)[-1]))


def _verify(source: Fragment, ticket: Ticket, row: dict) -> Clues:
    if not isinstance(row, dict) or row.get("id") != source.id:
        raise ValueError("Mismatched document")
    quote = row.get("quote")
    if not isinstance(quote, str) or not quote.strip() or len(quote) > 70 or "\ufffd" in quote:
        raise ValueError("Invalid quote")
    start = source.text.find(quote)
    if start < 0 or source.text.find(quote, start + 1) >= 0:
        raise ValueError("Expected one literal quote in the assigned fragment")
    if not isinstance(row.get("aliases"), list) or not isinstance(row.get("refs"), list):
        raise ValueError("Expected alias and reference lists")
    aliases = []
    refs = []
    rejected = []
    # A model may quote just the affirmative part of a qualified statement.
    qualified = _QUALIFIED.search(source.text)
    term_entry = (
        row.get("role") == "术语" and not qualified and not _CONDITIONAL.search(source.text)
    )
    for pair in row["aliases"]:
        if term_entry and _directed_pair(quote, pair, following=source.text[start + len(quote) :]):
            aliases.append((pair[0], pair[1]))
        else:
            rejected.append("alias")
    # Check boundaries in the full fragment. A clipped quote may end halfway
    # through the number. Own-title identifiers cannot serve as outgoing links.
    numbers = {
        m.group()
        for m in _NUMBER.finditer(source.text)
        if start <= m.start() and m.end() <= start + len(quote)
    }
    numbers.difference_update(_NUMBER.findall(source.title))
    for ref in row["refs"]:
        if not qualified and isinstance(ref, str) and ref in numbers:
            refs.append(ref)
        else:
            rejected.append("reference")
    return Clues(
        ticket,
        quote,
        start,
        tuple(dict.fromkeys(aliases)),
        tuple(dict.fromkeys(refs)),
        tuple(rejected),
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
            if doc.origin != "synthetic" or doc.allowed is not True:
                continue
            if not all(
                s.strip()
                for s in (doc.id, doc.scope, doc.subject, doc.revision, doc.locator, rules)
            ):
                raise ValueError("Missing source binding")
            fingerprint = sha256(json.dumps([rules, astuple(doc)], ensure_ascii=False).encode())
            ticket = previous.get(doc.id)
            if ticket is None or ticket.fingerprint != fingerprint:
                ticket = Ticket(doc.id, doc.revision, doc.locator, fingerprint)
            current[doc.id] = ticket
            fragments[doc.id] = doc
            for number in set(_NUMBER.findall(doc.title)):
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
            checked = _verify(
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
        clues = _verify(doc, ticket, row)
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
            external = set(_NUMBER.findall(doc.text)).difference(_NUMBER.findall(doc.title))
            if external != set(clues.refs):
                continue
            targets = self.targets(ticket, clues.refs[0])
            if len(targets) == 1:
                return list(dict.fromkeys([seeds[0], ticket, targets[0], *seeds]))[:3]
        return seeds[:3]
