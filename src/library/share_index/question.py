"""Local phrase and directory hints for a missed literal share search."""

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
            not (self.codes or self.stages)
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
    r"|怎么(?:找|查)|有哪些|是什么|有吗)(?:呢|啊|吗)?$"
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


def question_terms(query: str) -> tuple[str, ...]:
    """Keep literal titles or strip a recognized lookup request down to its subject."""
    normalized = unicodedata.normalize("NFKC", query)
    if any(marker in normalized for marker in ("/", "\\", "::")):
        return ()
    quoted = ["".join(groups).strip() for groups in _QUOTED.findall(query)]
    if quoted:
        return _specific(quoted)

    scope = QuestionScope.parse(query)
    text = (normalized if scope.codes or scope.stages else query).strip().rstrip("?？。!！")
    if scope.codes or scope.stages:
        text = _CODE.sub(lambda m: " " if m[0].upper() in scope.codes else m[0], text)
        if scope.stages:
            text = re.sub(_STAGE.pattern + r"\s*(?:阶段)?", "", text, flags=_STAGE.flags)
        text = _REGION.sub("", text)
        text = re.sub(r"\(\s*\)", "", text)
        text = re.sub(r"项目(?:的)?(?=\s|的|,|$)", "", text)
    text = re.sub(r"^(?:请问|请|麻烦)?(?:我要写|我想写)?[ ,，]*", "", text.strip())
    text, find = _FIND.subn("", text)
    text, ask = _ASK.subn("", text)
    if not (find or ask):
        return ()
    subject = text.strip(" ,，").removeprefix("的").strip()
    if find:
        subject = re.sub(r"(?:的(?:文件|资料|原件|文档))?(?:吗|呢)?$", "", subject)
    if shared := _PARALLEL.fullmatch(subject):
        return _specific(name + shared[2] for name in re.split("[和与及、]", shared[1]))
    return _specific(part.strip() for part in subject.split("、"))
