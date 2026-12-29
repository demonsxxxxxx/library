"""Single-writer, in-memory replay of synthetic DeepSeek topic and quote rows."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import re

from library.share_index.knowledge_clues import Fragment, Ticket, bind_fragment
from tools.wiki_evidence import Citation, citations, declarations, discover


# P16 has no canonical slug. Collapse only a whole, generic heading facet.
# Distinct qualifiers (project, region, edition, stage) stay in the key.
_FACET = re.compile(
    r"([\u3400-\u9fff]{6,}?)(?:的?(?:办理|申请)?(?:方式|依据|清单|时限|内容|条件|状态|适用|范围|要求|规则|流程|说明|办法))"
)
_DRAFT = re.compile(r"草案|草稿|征求意见|待批|待审|审批前|审批完成前|未获批准|尚未生效|拟将|拟废止")
_TRANSITION = re.compile(r"存量|过渡|例外|仍按|仍执行|除外|另行")
_EFFECT = re.compile(r"即日起|之日起|起施行|起生效|正式执行|正式生效")
_REGISTRATION = re.compile(r"(?:登记为|统一选用)“([\u3400-\u9fff]{6,})”")
_UNCONFIRMED = re.compile(r"不|未|禁止|原来|曾经|能否|是否|[？?]|取消|撤销|拟|建议|假如|如果")


def _topic_key(title: str) -> str:
    normalized = " ".join(title.split())
    match = _FACET.fullmatch(normalized)
    return match[1] if match else normalized


@dataclass(frozen=True)
class _Entry:
    topic: str
    start: int
    end: int
    links: tuple[Citation, ...]


@dataclass(frozen=True)
class Evidence:
    source: str
    document: str
    revision: str
    locator: str
    topic: str
    quote: str
    start: int
    end: int
    sentence: str
    sentence_span: tuple[int, int]
    flags: tuple[str, ...]
    links: tuple[Citation, ...]


@dataclass(frozen=True)
class Topic:
    """Snapshot for planning a merge. Read the current inventory again before use."""

    key: str
    title: str
    evidence: tuple[Evidence, ...]
    review: bool


def _display_title(evidence: tuple[Evidence, ...]) -> str:
    # RAGFlow selectMergedWikiTopicPath: prefer independent originals, then
    # distinct fragments and contributions. Support only affects the heading.
    by_title = defaultdict(list)
    for item in evidence:
        by_title[item.topic].append(item)

    def support(title: str) -> tuple[int, int, int, str]:
        items = by_title[title]
        return (
            -len({e.document for e in items}),
            -len({e.source for e in items}),
            -len(items),
            title,
        )

    return min(by_title, key=support)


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
        self.drafts: set[str] = set()
        self.terms: set[str] = set()
        self.contributions: dict[str, list[tuple[str, _Entry]]] = defaultdict(list)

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
        if _DRAFT.search(doc.title) or _DRAFT.search(doc.text):
            self.drafts.add(source.document)

    def reconcile(self) -> None:
        # Inspect all visible fragments, including uncompiled ones. A draft
        # marker on a different page also qualifies a proposed repeal.
        for source in self.sources.values():
            if source.document not in self.drafts and not self.conflicts(source.document):
                self.revoked.update(link.number for link in source.links if link.kind == "revoke")
        for source in self.sources.values():
            self.terms.update(self.registrations(source))
        for source in self.sources.values():
            self.merge(source)

    def uncertain(self, document: str) -> bool:
        return document in self.drafts or bool(self.numbers[document] & self.revoked)

    def registrations(self, source: _Source) -> set[str]:
        if self.uncertain(source.document) or self.conflicts(source.document):
            return set()
        text = source.fragment.text
        terms = set()
        for entry in source.entries or ():
            start, end = _sentence_span(text, entry)
            for match in _REGISTRATION.finditer(text, entry.start, entry.end):
                term = match[1]
                # Negation in the registered name itself is part of the name.
                context = text[start : match.start(1)] + text[match.end(1) : end]
                if entry.topic.startswith(term) and not _UNCONFIRMED.search(context):
                    terms.add(term)
        return terms

    def publish(self, source: _Source) -> None:
        # A new registration may also explain a previously compiled title.
        # Revisit only the affected contributions, in either arrival order.
        added = self.registrations(source) - self.terms
        if added:
            self.terms.update(added)
            prefixes = tuple(added)
            for key, members in list(self.contributions.items()):
                # A heading suffix removed from the old key can be part of
                # the newly registered term. Match the original titles.
                if any(entry.topic.startswith(prefixes) for _, entry in members):
                    for source_id, entry in self.contributions.pop(key):
                        self.index(self.sources[source_id], entry)
        self.merge(source)

    def merge(self, source: _Source) -> None:
        for entry in source.entries or ():
            self.index(source, entry)

    def index(self, source: _Source, entry: _Entry) -> None:
        doc = source.fragment
        quote = doc.text[entry.start : entry.end]
        matches = [
            term
            for term in self.terms
            if entry.topic.startswith(term)
            and (f"“{term}”" in quote or quote.startswith(term + "的"))
        ]
        key = matches[0] if len(matches) == 1 else _topic_key(entry.topic)
        self.contributions[key].append((doc.id, entry))

    def evidence(self, source_id: str, entry: _Entry) -> Evidence:
        source = self.sources[source_id]
        doc = source.fragment
        start, end = _sentence_span(doc.text, entry)
        sentence = doc.text[start:end]
        flags = self.conflicts(source.document)
        if source.document in self.drafts:
            flags.append("草案或待批")
        if self.numbers[source.document] & self.revoked:
            flags.append("存在废止证据")
        if any(len(self.declared[n]) > 1 for n in self.numbers[source.document]):
            flags.append("同号原件有歧义")
        if _TRANSITION.search(sentence):
            flags.append("过渡或例外")
        if _EFFECT.search(sentence):
            flags.append("生效表述")
        return Evidence(
            doc.id,
            source.document,
            doc.revision,
            doc.locator,
            entry.topic,
            doc.text[entry.start : entry.end],
            entry.start,
            entry.end,
            sentence,
            (start, end),
            tuple(flags),
            entry.links,
        )

    def topic(self, key: str) -> Topic | None:
        members = self.contributions.get(key)
        if not members:
            return None
        ordered = sorted(members, key=lambda m: (m[0], m[1].start, m[1].end, m[1].topic))
        items = tuple(self.evidence(source, entry) for source, entry in ordered)
        review = any(e.flags for e in items) or len({e.sentence for e in items}) > 1
        return Topic(key, _display_title(items), items, review)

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
        if self.uncertain(source.document):
            return "来源效力待核", None
        candidates = self.declared.get(link.number)
        if not candidates:
            return "未定位原件", None
        if len(candidates) != 1:
            return "同号原件有歧义", None
        target = next(iter(candidates))
        if self.conflicts(target):
            return f"目标原件冲突（{_md(target)}），暂停跳转", None
        if target in self.drafts:
            return f"原件 {_md(target)}（草案或待批）", None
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
        for page in pages.values():
            page.reconcile()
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
        source.entries = tuple(dict.fromkeys(_entry(item, source) for item in items))
        doc = source.fragment
        self._pages[doc.scope, doc.subject].publish(source)

    def read_topic(self, scope: str, subject: str, key: str) -> Topic | None:
        """Resolve an existing key only within this snapshot's scope and subject."""
        page = self._pages.get((scope, subject))
        return page.topic(key) if page else None

    def topics(self, scope: str, subject: str) -> tuple[Topic, ...]:
        page = self._pages.get((scope, subject))
        if not page:
            return ()
        return tuple(topic for key in sorted(page.contributions) if (topic := page.topic(key)))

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
        pending = sorted(_md(s.fragment.id) for s in page.sources.values() if s.entries is None)
        kinds = {"reference": "引用", "revoke": "废止", "review": "待复核"}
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
        for topic in self.topics(scope, subject):
            result.extend(["", f"## {_md(topic.title)}", ""])
            if topic.review:
                result.append("效力待核，逐项核对原件、适用条件与时间。")
            for item in topic.evidence:
                result.append(f"- 原句：{_md(item.sentence)}")
                result.append(
                    f"  - 来源 {_md(item.source)} · 原件 {_md(item.document)} · 修订 {_md(item.revision)}"
                    f" · {_md(item.locator)} · 摘录字符 [{item.start}, {item.end})"
                )
                if item.topic != topic.title:
                    result.append(f"  - 原主题 {_md(item.topic)}")
                if item.flags:
                    result.append("  - " + "、".join(item.flags))
                if item.sentence_span != (item.start, item.end):
                    start, end = item.sentence_span
                    result.append(f"  - 原句字符 [{start}, {end})，已补全摘录上下文。")
                for link in item.links:
                    label, _ = page.resolve(page.sources[item.source], link)
                    kind = "待复核" if page.uncertain(item.document) else kinds[link.kind]
                    result.append(f"  - {kind} {link.number} → {label}")
        return "\n".join(result) + "\n"
