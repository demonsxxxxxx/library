"""Source bindings and evidence checks shared by synthetic compilation replays."""

from __future__ import annotations

import json
import re
from dataclasses import astuple, dataclass

from library.document_revisions.archive import sha256


# The pilot corpus uses letter-number identifiers. Match whole identifiers,
# including at Chinese word boundaries, so AB-123 cannot match AB-123-4.
DOCUMENT_NUMBER = re.compile(r"(?<![A-Za-z0-9_-])[A-Z]{2,6}-[0-9]{3,8}(?![A-Za-z0-9_-])")
_QUALIFIED = re.compile(
    r"可能|不再|不是|并非|不得|不等于|不代表|旧称|曾用|停用|失效|废止|撤销|撤回|已取消|尚未生效"
)
_NONCURRENT = re.compile(r"旧版|旧规|拟定|拟将|未获|未通过|待批")
_CONDITIONAL = re.compile(
    r"只有|如果|仅在|改指|改称|改为|改用|原指|曾指|过去|此前|去年|旧时|临时|代号|提议|建议"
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

    @property
    def eligible(self) -> bool:
        return self.origin == "synthetic" and self.allowed is True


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


def bind_fragment(doc: Fragment, rules: str) -> Ticket | None:
    """Accept only an explicitly allowed fragment from a trusted synthetic inventory."""
    if not doc.eligible:
        return None
    if not all(
        s.strip() for s in (doc.id, doc.scope, doc.subject, doc.revision, doc.locator, rules)
    ):
        raise ValueError("Missing source binding")
    fingerprint = sha256(json.dumps([rules, astuple(doc)], ensure_ascii=False).encode())
    return Ticket(doc.id, doc.revision, doc.locator, fingerprint)


def term_boundary(text: str, start: int, term: str) -> bool:
    """Check an already matched term against the original identifier edges."""

    def identifier(char: str) -> bool:
        return char.isascii() and (char.isalnum() or char in "_-")

    end = start + len(term)
    return not (
        (start > 0 and identifier(term[0]) and identifier(text[start - 1]))
        or (end < len(text) and identifier(term[-1]) and identifier(text[end]))
    )


def _directed_pair(quote: str, pair: object, *, text: str, start: int) -> bool:
    if not isinstance(pair, list) or len(pair) != 2:
        return False
    if not all(isinstance(term, str) and term.strip() and quote.count(term) == 1 for term in pair):
        return False
    spoken, formal = pair
    left, right = quote.index(spoken), quote.index(formal)
    for term, offset in ((spoken, left), (formal, right)):
        if not term_boundary(text, start + offset, term):
            return False
        # Quotation edges can cut through a longer Chinese name on either side.
        if offset == 0 and start and text[start - 1].isalnum():
            return False
        end = start + len(quote)
        if offset + len(term) == len(quote) and end < len(text) and text[end].isalnum():
            return False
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
            tail = text[start + right + len(formal) :]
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


def verify_clues(source: Fragment, ticket: Ticket, row: dict) -> Clues:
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
    qualified = _QUALIFIED.search(source.text) or _NONCURRENT.search(source.text)
    term_entry = (
        row.get("role") == "术语" and not qualified and not _CONDITIONAL.search(source.text)
    )
    for pair in row["aliases"]:
        if term_entry and _directed_pair(quote, pair, text=source.text, start=start):
            aliases.append((pair[0], pair[1]))
        else:
            rejected.append("alias")
    # Check boundaries in the full fragment. A clipped quote may end halfway
    # through the number. Own-title identifiers cannot serve as outgoing links.
    # A repeated identifier can be complete once and clipped elsewhere in the
    # same quote. Every occurrence used by sentence matching must be whole.
    numbers = set()
    clipped = set()
    for match in DOCUMENT_NUMBER.finditer(quote):
        original = DOCUMENT_NUMBER.match(source.text, start + match.start())
        if original and original.end() == start + match.end():
            numbers.add(match.group())
        else:
            clipped.add(match.group())
    numbers.difference_update(clipped)
    numbers.difference_update(DOCUMENT_NUMBER.findall(source.title))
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
