"""Local phrase, page and directory hints for private catalogue searches."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from library.share_index.connector import valid_path

# Use form_catalog's identifier boundaries without importing the upload repository.
_CODE = re.compile(r"(?<![A-Z0-9])[A-Z]+[0-9]+[A-Z]*(?![A-Z0-9])", re.I | re.ASCII)
_VERSION = re.compile(r"V[0-9]+", re.I | re.ASCII)
_REGION = re.compile(r"中国|美国|中美[澳欧]?|欧洲|澳洲|日本")
_STAGE = re.compile(r"(?<![A-Z0-9])(?:IND|BLA|NDA)(?![A-Z0-9])", re.I | re.ASCII)


_QUOTED = re.compile(r"""“([^”]+)”|「([^」]+)」|《([^》]+)》|"([^"]+)"|'([^']+)'|‘([^’]+)’""")
_WIDE = re.compile(r"[０-９Ａ-Ｚａ-ｚ]")
_VERSION_REQUEST = re.compile(r"哪(?:一|个)?版本?|最新版")


def prefers_recent(query: str) -> bool:
    return bool(_VERSION_REQUEST.search(_QUOTED.sub("", query)))


def _codes(text: str) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(code for code in _CODE.findall(text) if not _VERSION.fullmatch(code))
    )


@dataclass(frozen=True)
class QuestionScope:
    codes: tuple[str, ...]
    regions: frozenset[str]
    stages: frozenset[str]

    @classmethod
    def parse(cls, query: str) -> QuestionScope:
        # Identifiers inside a title belong to the search phrase.
        text = unicodedata.normalize("NFKC", _QUOTED.sub(" ", query)).upper()
        return cls(_codes(text), frozenset(_REGION.findall(text)), frozenset(_STAGE.findall(text)))

    def matches(self, directory: str) -> bool:
        path = unicodedata.normalize("NFKC", directory).upper()
        if self.codes:
            # Ignore market/stage names above the project itself.
            project = next((m for m in _CODE.finditer(path) if m[0] == self.codes[0]), None)
            if project is None:
                return False
            path = path[path.rfind("/", 0, project.start()) + 1 :]
            if _codes(path) != self.codes:
                return False
        return (not self.regions or set(_REGION.findall(path)) == self.regions) and (
            not self.stages or set(_STAGE.findall(path)) == self.stages
        )

    def directories(self, directories: Iterable[str]) -> list[str]:
        """Choose the first confirmed directory on each authorized branch."""
        if (
            not (self.codes or self.stages or self.regions)
            or max(len(self.codes), len(self.regions), len(self.stages)) > 1
        ):
            return []
        matches: dict[str, None] = {}
        for directory in directories:
            # Avoid NFKC on unrelated paths. Preserve full-width identifiers.
            if (
                self.codes
                and self.codes[0] not in directory.upper()
                and not _WIDE.search(directory)
            ):
                continue
            if self.matches(directory) and valid_path(directory):
                matches[directory] = None
        return [
            path
            for path in matches
            if not any(path[: slash.start()] in matches for slash in re.finditer("/", path))
        ]


_FIND = re.compile(
    r"^(?:能否|可以|能不能|能)?(?:帮我|帮忙|给我|我想|我要)?"
    r"(?:查找|搜索|找找|找出|找(?!不到|到)|[查搜]一?下|有没有|哪里(?:有|能找到|可以找到))"
    r"(?:一下|下|一份)?"
)
_ASK = re.compile(
    r"(?:(?:放|存|保存)?在哪(?:里|儿|个目录|个文件夹)?(?:能找到|可以找到)?"
    r"|(?:应该|需要|该|要)?(?:使用|用|是|选|参考)?哪(?:一|个)?版本?"
    r"|(?:请|能|可以)?(?:帮我|帮忙|给我)(?:找一份|找找|找(?:到|出来)|翻出来|一份)"
    r"|能找到|找得到|哪(?:里)?找|怎么(?:找|查)|有哪些|是什么|有吗)(?:呢|啊|吗)?$"
)
_PAGE_BEFORE = re.compile(
    r"(?:哪一?页|第几页|哪里)(?:能|可以)?(?:提到|写|看到|查到|找到|出现)(?:了)?(.+)$"
)
_PAGE_AFTER = re.compile(
    r"(.+)在([^，,。？！?]*?)(?:哪一?页|第几页|哪里)(?:(?:能|可以)?(?:看到|查到|找到))?$"
)
_GENERIC = re.compile(
    r"(?:这[个份些]?|那[个份些]?|相关|最新|所有|的|项目|阶段|文件|资料|材料|文档|版本|"
    r"信息|内容|目录|路径|原件|附件|什么|哪个|哪些|东西|一下|一份)+"
)
_PARALLEL = re.compile(
    r"((?:[一-鿿]{2}[和与及、]){1,2}[一-鿿]{2})([一-鿿]*(?:表|单|办法|制度|报告|记录|协议))"
)


def _specific(phrases: Iterable[str]) -> tuple[str, ...]:
    terms = dict.fromkeys(
        term
        for term in phrases
        if len(term) >= 2
        and any(c.isalpha() for c in term)
        and not _GENERIC.fullmatch(term)
        and not _CODE.fullmatch(term)
    )
    return tuple(terms)[:3]


def _phrase(value: str) -> str:
    return value.strip(" ,，").removeprefix("的").strip()


def _unquote(text: str) -> str:
    match = _QUOTED.fullmatch(text)
    return "".join(match.groups(default="")).strip() if match else text


@dataclass(frozen=True)
class Question:
    scope: QuestionScope
    terms: tuple[str, ...]
    page: bool = False
    title: str = ""
    fallback: tuple[str, ...] = ()


def _page_terms(text: str) -> tuple[str, str] | None:
    # A locator phrase and a document title play different roles. Only the
    # locator phrase can establish that a physical page contains the answer.
    if match := _PAGE_BEFORE.search(text):
        title = _phrase(text[: match.start()]).removeprefix("在").removeprefix("哪份")
        title = re.sub(r"(?:里面|里|中|的|在|第)$", "", title).strip()
        topic = match[1]
    elif not text.endswith("在哪里") and (match := _PAGE_AFTER.fullmatch(text)):
        topic, title = match.groups()
        title = title.removeprefix("哪份").removesuffix("的").strip()
    else:
        return None
    return _unquote(_phrase(topic)), _unquote(title.strip())


def _without_scope(query: str, normalized: str, scope: QuestionScope) -> str:
    text = (normalized if scope.codes or scope.stages or scope.regions else query).strip().rstrip("?？。!！")
    if scope.codes or scope.stages or scope.regions:
        text = _CODE.sub(lambda m: " " if m[0].upper() in scope.codes else m[0], text)
        if scope.stages:
            text = re.sub(_STAGE.pattern + r"\s*(?:阶段)?", "", text, flags=_STAGE.flags)
        text = _REGION.sub("", text)
        text = re.sub(r"\(\s*\)", "", text)
        text = re.sub(r"项目(?:的)?(?=\s|的|,|$)", "", text)
    return re.sub(r"^(?:请问|请|麻烦)?(?:我要写|我想写)?[ ,，]*", "", text.strip())


_FACT_END = re.compile(
    r"(?:分别|各自|各)?(?:是|为|有)?(?:多少(?:钱|人|件|份)?|什么时候|哪一天|哪天|几号|谁)(?:呢|啊)?$"
)
_COUNT = r"(?:[这那每]?[一二两三四五六七八九十百几\d]+|每)(?:批|份|笔|次|组|项)"
_CHECK_FIELD = re.compile(r"^(?:帮我|帮忙|给我)?(?:查查|核对|核实|确认|列出)\s*")
_DATE_QUESTION = re.compile(
    rf"(?:{_COUNT})?(?:是)?在?(?:哪些日期|哪天|什么时间|什么时候)([\u4e00-\u9fff]{{2,8}})的"
)
_FIELD = re.compile(
    r"(?:日期|时间|期限|金额|单价|数量|总额|费用|负责人|联系人|人数|编号|成本|产量)$"
)
_PROJECT_FOLDER = re.compile(
    r"(?:找)?(?:项目)?(?:资料|文件|材料)?(?:应该|该)?(?:放|存在|保存|进)?"
    r"(?:在哪(?:个)?(?:目录|文件夹|路径)|哪里|哪儿|的目录在哪(?:里|儿)?)"
)


def project_folder_query(query: str, scope: QuestionScope) -> bool:
    """Accept only navigation requests with a single explicit project."""
    if len(scope.codes) != 1 or _QUOTED.search(query):
        return False
    text = _without_scope(query, unicodedata.normalize("NFKC", query), scope)
    return bool(_PROJECT_FOLDER.fullmatch(_phrase(_FIND.sub("", text))))


def fact_terms(query: str) -> tuple[str, ...]:
    """Extract bounded evidence anchors. Never infer field equivalence."""
    normalized = unicodedata.normalize("NFKC", query)
    if _QUOTED.search(query) or any(x in normalized for x in ("/", "\\", "::")):
        return ()
    scope = QuestionScope.parse(query)
    if max(len(scope.codes), len(scope.stages), len(scope.regions)) > 1:
        return ()
    text, check = _CHECK_FIELD.subn("", _without_scope(query, normalized, scope))
    text = _FIND.sub("", text)
    if prefers_recent(query) or _page_terms(text):
        return ()
    # A question can place the action after the time expression.
    if match := _DATE_QUESTION.fullmatch(_phrase(text)):
        return (match[1] + "日期",)
    stem, count = _FACT_END.subn("", text)
    if not count and not (check and _FIELD.search(stem)):
        return ()
    stem = _phrase(stem)
    # Keep ordinals such as 第三批. A count like 三批 constrains the answer,
    # but is rarely part of a heading in the original document.
    parts = []
    for part in re.split(r"(?:里|中|内)?(?:[，,]|的)", stem):
        part = re.sub(rf"^{_COUNT}", "", part.strip())
        if not part:
            continue
        # Keep numbered qualifiers such as 第三批 intact.
        if match := re.fullmatch(rf"(?:做|进行)?(.{{3,}}?)时?{_COUNT}(?:各自)?", part):
            if not match[1].endswith("第"):
                part = match[1]
        parts.append(part.removesuffix("各自"))
    if not parts or len(parts) > 2:
        return ()
    field = parts[-1]
    if len(parts) == 1 and not _FIELD.search(field):
        return ()
    if field.endswith(("日期", "时间", "期限")):
        parts.reverse()
    return tuple(term for term in _specific(parts) if 3 <= len(term) <= 80)


def parse_question(query: str) -> Question | None:
    """Return None for literal input, empty terms for a recognized vague request."""
    normalized = unicodedata.normalize("NFKC", query)
    if any(marker in normalized for marker in ("/", "\\", "::")):
        return None
    scope = QuestionScope.parse(query)
    text = _without_scope(query, normalized, scope)
    text, find = _FIND.subn("", text)
    if page := _page_terms(text):
        topic, title = page
        return Question(scope, _specific([topic]), page=True, title=title)
    quoted = ["".join(groups).strip() for groups in _QUOTED.findall(query)]
    if quoted:
        return Question(scope, _specific(quoted))
    text, ask = _ASK.subn("", text)
    if not (find or ask):
        return None
    subject = _phrase(text)
    subject = re.sub(r"(?:的(?:文件|资料|原件|文档))?(?:吗|呢)?$", "", subject)
    if shared := _PARALLEL.fullmatch(subject):
        terms = _specific(name + shared[2] for name in re.split("[和与及、]", shared[1]))
    else:
        terms = _specific(part.strip() for part in subject.split("、"))
    # Preserve the more specific name first. Within a confirmed scope only,
    # allow one retry for an unquoted, single subject with a generic suffix.
    fallback = ()
    if (scope.codes or scope.stages) and len(terms) == 1:
        if match := re.fullmatch(r"(.{3,}?)(?:材料|资料)", terms[0]):
            fallback = _specific([match[1]])
    return Question(scope, terms, fallback=fallback)


def question_terms(query: str) -> tuple[str, ...]:
    question = parse_question(query)
    return question.terms if question else ()


RELATED_HINT = "相关词命中"


def related_terms(query: str, scope: QuestionScope) -> tuple[str, ...]:
    """Bound the final fallback to overlapping terms in a natural question."""
    normalized = unicodedata.normalize("NFKC", query)
    if (
        _QUOTED.search(normalized)
        or any(marker in normalized for marker in ("/", "\\", "::"))
        or max(len(scope.codes), len(scope.regions), len(scope.stages)) > 1
        or _page_terms(normalized.rstrip("?!。"))
        or not re.search(
            r"[?？]|^(?:请问|请查|查找|查询|找一下)|哪|什么|多少|几|谁|能否|有没有|怎么|[吗呢]$"
            r"|帮我|给我|麻烦|核对|确认",
            normalized,
        )
    ):
        return ()
    # Keep identifiers in the scope predicate. Matching a project code alone
    # would promote every document in that project to a fact candidate.
    text = _REGION.sub(" ", _STAGE.sub(" ", _CODE.sub(" ", normalized)))
    text = re.sub(
        r"麻烦|请问|帮我|给我|一下|怎么|哪里|哪个|什么|多少|分别|有没有|能不能|的|了吗", " ", text
    )
    terms = {}
    for word in re.findall(r"[一-鿿]{3,}", text):
        for start in range(len(word) - 2):
            token = word[start : start + 3]
            if not _GENERIC.fullmatch(token):
                terms[token] = None
    return tuple(terms)[:24]


def allows_semantic_rewrite(query: str) -> bool:
    """Only expand natural questions; literal and navigation semantics are exact."""
    text = unicodedata.normalize("NFKC", query).strip()
    scope = QuestionScope.parse(query)
    request = parse_question(query)
    if (
        _QUOTED.search(text)
        or any(marker in text for marker in ("/", "\\", "::"))
        or re.search(r"\.(?:pdf|docx?|xlsx?|pptx?|txt)\b", text, re.I)
        or _page_terms(text.rstrip("?!？。！"))
        or project_folder_query(query, scope)
    ):
        return False
    return bool(
        (request and request.terms)
        or re.search(r"[?？]|哪|什么|多少|几|谁|能否|怎么|[吗呢]$|帮我|请问|核对|确认", text)
    )
