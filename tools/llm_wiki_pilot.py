"""Single-writer, in-memory replay of synthetic DeepSeek topic and quote rows."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import re

from library.share_index.knowledge_clues import Fragment, Ticket, bind_fragment
from tools.wiki_evidence import Citation, citations, declarations, discover


@dataclass(frozen=True)
class _Entry:
    topic: str
    start: int
    end: int
    links: tuple[Citation, ...]


@dataclass
class _Source:
    fragment: Fragment
    document: str
    ticket: Ticket
    links: tuple[Citation, ...]
    entries: tuple[_Entry, ...] | None = None


def _entry(item: dict, source: _Source) -> _Entry:
    if not isinstance(item, dict):
        raise ValueError("Expected a topic and a quote")
    topic, quote = item.get("topic"), item.get("quote")
    if not isinstance(topic, str) or not topic.strip() or not topic.isprintable():
        raise ValueError("Invalid topic")
    if not isinstance(quote, str) or not quote.strip() or "\ufffd" in quote:
        raise ValueError("Invalid quote")
    text = source.fragment.text
    start = text.find(quote)
    if start < 0 or text.find(quote, start + 1) >= 0:
        raise ValueError("Expected one literal quote in the assigned fragment")
    end = start + len(quote)
    # Use the full sentence for conditions. Only a fully quoted clause can link.
    bounded = tuple(c for c in source.links if start <= c.start and c.end <= end)
    return _Entry(topic.strip(), start, end, bounded)


def _sentence_span(text: str, entry: _Entry) -> tuple[int, int]:
    # Keep conditions across commas, semicolons and wrapped lines. Include every
    # sentence touched by the quote, but stop at the fragment boundary.
    stops = "。！？!?"
    start = entry.start
    while start and text[start - 1] not in stops:
        start -= 1
    end = entry.end
    while end < len(text) and text[end - 1] not in stops:
        end += 1
    return start, end


def _md(value: str) -> str:
    return re.sub(r"([\\*_\[\]<>~|&\x60])", r"\\\1", value).replace("\n", " ").replace("\r", " ")


class _Page:
    """Resolve document numbers within one authorized scope and subject."""

    def __init__(self):
        self.sources: dict[str, _Source] = {}
        self.fragments: dict[str, list[str]] = defaultdict(list)
        self.declared: dict[str, set[str]] = defaultdict(set)
        self.revisions: dict[str, set[str]] = defaultdict(set)
        self.numbers: dict[str, set[str]] = defaultdict(set)
        self.revoked: set[str] = set()

    def add(self, source: _Source) -> None:
        doc = source.fragment
        self.sources[doc.id] = source
        self.fragments[source.document].append(doc.id)
        header = doc.text if doc.locator == "p1" else ""
        numbers = declarations(doc.title, header)
        self.revisions[source.document].add(doc.revision)
        self.numbers[source.document].update(numbers)
        for number in numbers:
            self.declared[number].add(source.document)
        # A model can omit the revocation. Check the complete visible text.
        self.revoked.update(link.number for link in source.links if link.kind == "revoke")

    def conflicts(self, document: str) -> list[str]:
        reasons = []
        for label, values in (("修订", self.revisions[document]), ("文号", self.numbers[document])):
            if len(values) > 1:
                reasons.append(f"{label}冲突（{'、'.join(_md(v) for v in sorted(values))}）")
        return reasons

    def resolve(self, source: _Source, link: Citation) -> tuple[str, str | None]:
        if link.kind == "review":
            return "待复核", None
        if self.conflicts(source.document):
            return "来源原件冲突，暂停跳转", None
        candidates = self.declared.get(link.number)
        if not candidates:
            return "未定位原件", None
        if len(candidates) != 1:
            return "同号原件有歧义", None
        target = next(iter(candidates))
        if self.conflicts(target):
            return f"目标原件冲突（{_md(target)}），暂停跳转", None
        if target == source.document:
            return "本件", None
        label = f"原件 {_md(target)}"
        if link.kind == "revoke":
            return label, None
        if link.number in self.revoked:
            return f"{label}（存在废止证据）", None
        return label, target


class WikiPilot:
    def __init__(self):
        self._sources: dict[str, _Source] = {}
        self._pages: dict[tuple[str, str], _Page] = {}

    def refresh(
        self,
        inventory: Iterable[Fragment],
        *,
        rules: str,
        documents: Mapping[str, str] | None = None,
    ) -> list[Ticket]:
        """Replace the full snapshot. Map fragment IDs to original document IDs."""
        previous, self._sources = self._sources, {}
        self._pages = {}
        current = {}
        pages = defaultdict(_Page)
        seen = set()
        for doc in inventory:
            if doc.id in seen:
                raise ValueError("Duplicate source identity")
            seen.add(doc.id)
            candidate = bind_fragment(doc, rules)
            if candidate is None:
                continue
            document = documents.get(doc.id, doc.id) if documents is not None else doc.id
            if not isinstance(document, str) or not document.strip():
                raise ValueError("Invalid document identity")
            old = previous.get(doc.id)
            if old and old.document == document and old.ticket.fingerprint == candidate.fingerprint:
                current[doc.id] = old
            else:
                links = tuple(citations(doc.text, discover(doc.text)))
                current[doc.id] = _Source(doc, document, candidate, links)
            pages[doc.scope, doc.subject].add(current[doc.id])
        self._sources = current
        self._pages = pages
        return [s.ticket for s in current.values() if s.entries is None]

    def publish(self, ticket: Ticket, row: dict) -> None:
        source = self._sources.get(ticket.id)
        if source is None or source.ticket is not ticket:
            raise ValueError("Stale ticket")
        if source.entries is not None:
            raise ValueError("Duplicate compilation result")
        if not isinstance(row, dict) or row.get("id") != ticket.id:
            raise ValueError("Mismatched source identity")
        items = row.get("entries")
        if not isinstance(items, list) or not items:
            raise ValueError("Expected topic entries")
        source.entries = tuple(_entry(item, source) for item in items)

    def evidence_targets(self, scope: str, subject: str, source_id: str) -> tuple[str, ...]:
        """From one fragment, return unique eligible original IDs in quote order."""
        page = self._pages.get((scope, subject))
        if not page:
            return ()
        source = page.sources.get(source_id)
        if not source:
            return ()
        targets = []
        for entry in source.entries or ():
            for link in entry.links:
                _, target = page.resolve(source, link)
                if target is not None:
                    targets.append(target)
        return tuple(dict.fromkeys(targets))

    def select_originals(self, scope: str, subject: str, ranked: Iterable[str]) -> list[str]:
        """Choose up to three original IDs from five seeds and their verified references."""
        page = self._pages.get((scope, subject))
        seeds = list(dict.fromkeys(ranked))[:5]
        if not seeds:
            return []
        if not page or any(doc not in page.fragments for doc in seeds):
            raise ValueError("Candidate outside current scope or subject")

        def targets(doc: str) -> list[str]:
            return list(
                dict.fromkeys(
                    target
                    for key in page.fragments[doc]
                    for target in self.evidence_targets(scope, subject, key)
                )
            )

        chains = set()
        for start in seeds[:2]:
            candidates = targets(start)
            # A source may govern multiple operations. Keep the branch that
            # ranked first for this question, even if another chain is longer.
            middle = next((doc for doc in seeds if doc in candidates), None)
            if middle is None:
                continue
            last = targets(middle)
            if len(last) == 1 and last[0] != start:
                chains.add((start, middle, last[0]))
        if len(chains) == 1:
            return list(chains.pop())
        if not chains:
            for start in seeds[:2]:
                direct = targets(start)
                if len(direct) == 1:
                    return list(dict.fromkeys([seeds[0], start, direct[0], *seeds]))[:3]
        return seeds[:3]

    def render(self, scope: str, subject: str) -> str:
        page = self._pages.get((scope, subject), _Page())
        topics = defaultdict(list)
        pending = []
        kinds = {"reference": "引用", "revoke": "废止", "review": "待复核"}
        for source in page.sources.values():
            doc = source.fragment
            if source.entries is None:
                pending.append(_md(doc.id))
                continue
            for entry in source.entries:
                lines = topics[entry.topic]
                start, end = _sentence_span(doc.text, entry)
                lines.append(f"- 原句：{_md(doc.text[start:end])}")
                lines.append(
                    f"  - 来源 {_md(doc.id)} · 原件 {_md(source.document)} · 修订 {_md(doc.revision)}"
                    f" · {_md(doc.locator)} · 摘录字符 [{entry.start}, {entry.end})"
                )
                if (start, end) != (entry.start, entry.end):
                    lines.append(f"  - 原句字符 [{start}, {end})，已补全摘录上下文。")
                for link in entry.links:
                    label, _ = page.resolve(source, link)
                    lines.append(f"  - {kinds[link.kind]} {link.number} → {label}")
        total = len(page.sources)
        result = [
            f"# {_md(subject)} · {_md(scope)}",
            "",
            f"片段编译覆盖 {total - len(pending)}/{total}。模型主题仅供导航，字符区间从 0 起、右端除外。",
        ]
        if pending:
            result.extend(["", "待编译：" + "、".join(pending)])
        for document in sorted(page.revisions):
            if reasons := page.conflicts(document):
                result.extend(["", f"原件 {_md(document)} {'、'.join(reasons)}，暂停跳转。"])
        for topic, lines in sorted(topics.items()):
            result.extend(["", f"## {_md(topic)}", "", *lines])
        return "\n".join(result) + "\n"
