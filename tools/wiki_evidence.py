"""Literal, source-local document number evidence for the isolated Wiki pilot."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
import re
from typing import Literal


Kind = Literal["reference", "revoke", "review"]


@dataclass(frozen=True, slots=True)
class Citation:
    number: str
    start: int
    end: int
    kind: Kind


# Anchor the scan at an ASCII capital or a distinctive Chinese number suffix.
# Avoid trying a variable-length run of Han characters at every position.
_CODE = re.compile(r"[A-Z]{2,8}-[0-9]{3,8}(?:-[0-9]{1,8})*")
_SUFFIX = re.compile(
    r"(?:〔[0-9]{4}〕|【[0-9]{4}】|\[[0-9]{4}\]|（[0-9]{4}）|\([0-9]{4}\))第?[0-9]{1,8}号"
    r"|字第[0-9]{1,8}号"
)
_PREFIX = re.compile(r"[\u3400-\u9fffA-Z]+$")
_LABEL = r"(?:本(?:文件|件|文|通知))?(?:发文字号|文件编号|编号|文号)"
_OBJECT_CODE = re.compile(r"(?:设备|仪器|产品|机器|零件|样品)(?:型号|编号|序号|编码)\s*[:：]?\s*$")
_REFER = r"依据|根据|按照|参照|参考|详见|适用|遵照|执行|依照|援引|引用|遵循|按|见|依"
_REVOKE = r"废止|废除|撤销|作废|停止执行|停止施行"
_CUT = re.compile(
    rf"{_LABEL}|{_REVOKE}|{_REFER}|替代|取代|旧版|新版|关于|原有的?|(?<=号)(?:以及|及|和|与)"
)
_MARKER = re.compile(rf"(?:{_REFER})(?!细则|办法)|{_REVOKE}|替代|取代|转发|解读|回复")
_HEADER = re.compile(rf"(?:{_LABEL}\s*[:：]?\s*)?[(（【[]?")
_SENTENCE = re.compile(r"[^。；;！？!?\r\n]+")
_CLAUSE = re.compile(r"[^，,]+")
_LIST = re.compile(r"\s*(?:、|和|与|以及|及)\s*")
_CONDITION = re.compile(
    r"如果|若|仅在|只有|除非|一旦|如经|如需|如未|如有|如获|假如|倘|条件下|待.{0,16}后"
    r"|(?:审批|批准|批复|核准|审议|通过|生效|签发)(?:通过)?[之以]?前|经批准后|审批通过后"
    r"|尚待|待批|待审|未获|未通过|未生效|草案|征求意见|拟|建议|可能|能否|是否|计划废止"
)
_UNCERTAIN = re.compile(
    r"历史|曾经|曾按|原按|原依|原执行|原来|此前|过去|过期|失效|停用|撤回|取消"
    r"|不|未|无效|禁止|并非|暂缓|暂按|暂依|酌情|或者|如按|如依|待定|仅供|部分废止"
)
_REFERENCE = re.compile(rf"(?:{_REFER})[^，。；]{{0,24}}$")
_WITHDRAWAL = re.compile(
    r"(?:已|被|予以)?(?:失效|撤回|撤销决定|不再执行|部分废止|暂停执行|取消执行)"
)
_BEFORE = re.compile(rf"(?:{_REVOKE})\s*(?:《[^》]+》\s*)?[(（]?\s*$")
_AFTER = re.compile(
    rf"\s*[）)]?\s*(?:同时|一并|即日|即刻|予以|现已|已|正式|自行|被)*(?:{_REVOKE})\s*$"
)


def _joined(c: str) -> bool:
    return c.isascii() and (c.isalnum() or c in "_-")


def _numbers(text: str) -> Iterator[tuple[int, int]]:
    if "-" in text:
        for match in _CODE.finditer(text):
            start, end = match.span()
            if start and _joined(text[start - 1]) or end < len(text) and _joined(text[end]):
                continue
            if end + 1 < len(text) and text[end] in "/／" and text[end + 1].isdigit():
                continue
            yield start, end
    if "号" in text:
        for tail in _SUFFIX.finditer(text):
            end = tail.end()
            if end < len(text) and _joined(text[end]):
                continue
            head = _PREFIX.search(text, max(0, tail.start() - 32), tail.start())
            if not head:
                continue
            start = head.start()
            for cut in _CUT.finditer(text, start, tail.start()):
                start = cut.end()
            if 1 <= tail.start() - start <= 16 and not (start and _joined(text[start - 1])):
                yield start, end


def discover(text: str) -> set[str]:
    """Candidate inventory only. Retain spelling, brackets and leading zeroes."""
    return {text[a:b] for a, b in _numbers(text)}


def declarations(title: str, body: str) -> set[str]:
    """Accept an unambiguous title identifier or a standalone first header."""
    result = set()
    spans = list(_numbers(title))
    if len(spans) == 1:
        a, b = spans[0]
        before = title[:a].strip()
        after = title[b:].strip()
        if (
            not _OBJECT_CODE.search(before)
            and not _MARKER.search(before + after)
            and (not before or not after.strip("）)]】") or _HEADER.fullmatch(before))
        ):
            result.add(title[a:b])
    # Ignore only an archive page-one marker. Citation offsets use the untouched body.
    head = body.lstrip("\ufeff \t\r\n\u3000").removeprefix("[Page 1]\n").lstrip()
    first = re.split(r"[。；;\r\n]", head, maxsplit=1)[0].strip()
    for a, b in _numbers(first):
        if _HEADER.fullmatch(first[:a]) and not first[b:].strip("）)]】 "):
            result.add(first[a:b])
    return result


def _kind(before: str, after: str) -> Kind:
    context = before + after
    if _OBJECT_CODE.search(before) or _UNCERTAIN.search(context):
        return "review"
    if _BEFORE.search(before):
        # A repeal limited to one provision cannot invalidate the entire document.
        return "review" if after.strip(" ）)]】》") else "revoke"
    if _AFTER.fullmatch(after):
        return "revoke"
    if not re.search(rf"旧版|旧规|{_REVOKE}", context) and _REFERENCE.search(before):
        return "reference"
    return "review"


def citations(text: str, numbers: Iterable[str]) -> list[Citation]:
    """Check model candidates against whole numbers, returning source clause offsets."""
    wanted = set(numbers)
    if not wanted or ("-" not in text and "号" not in text):
        return []
    result = []
    for sentence in _SENTENCE.finditer(text):
        source = sentence.group()
        if "-" not in source and "号" not in source:
            continue
        question = sentence.end() < len(text) and text[sentence.end()] in "?？"
        qualified = question or _CONDITION.search(source) or _WITHDRAWAL.search(source)
        for match in _CLAUSE.finditer(source):
            clause = match.group()
            spans = sorted(_numbers(clause))
            repeated = len({clause[a:b] for a, b in spans}) != len(spans)
            i = 0
            while i < len(spans):
                j = i + 1
                while j < len(spans) and _LIST.fullmatch(clause[spans[j - 1][1] : spans[j][0]]):
                    j += 1
                left = spans[i - 1][1] if i else 0
                right = spans[j][0] if j < len(spans) else len(clause)
                before = clause[left : spans[i][0]]
                after = clause[spans[j - 1][1] : right]
                # In “依据 A 废止 B” the verb governs B even if only A was proposed.
                if j < len(spans) and (verb := _BEFORE.search(after)):
                    after = after[: verb.start()]
                kind = "review" if qualified or repeated else _kind(before, after)
                start = sentence.start() + match.start()
                for a, b in spans[i:j]:
                    number = clause[a:b]
                    if number in wanted:
                        result.append(Citation(number, start, start + len(clause), kind))
                i = j
    return result
