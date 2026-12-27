"""Read-only secondary lookup over one complete, owner-authorized snapshot.

Keep the source identifiers in process. The caller discards this object with
its read transaction. Titles and heading terms are navigation, never evidence.
"""

from collections import defaultdict
from collections.abc import Hashable, Mapping, Sequence
from math import log
import re
import unicodedata

from library.share_index.question import QuestionScope, parse_question


_WORDS = re.compile(r"[\u3400-\u9fff]{2,}")
_NAVIGATION = re.compile(
    r"文件夹|目录|路径|哪一?页|第几页|几页|哪儿存|哪个位置|版本|最新|哪版|[《“「]"
)
_GENERIC_TERMS = frozenset(
    "项目 文件 资料 相关 材料 信息 文档 目录 正文 版本 原件 哪些 有没有 需要 使用 给我 帮我 "
    "在哪 找到 一份 怎么 可以 那份 三个 不同 里面 如何 哪里 应该 想要 举例".split()
)


def _terms(text: str) -> set[str]:
    return {
        run[start : start + width]
        for run in _WORDS.findall(text)
        for width in (2, 3, 4)
        for start in range(len(run) - width + 1)
    } - _GENERIC_TERMS


def _topic(text: str, terms: set[str], topics: Mapping[str, Sequence[str]]) -> str:
    """Choose one title hint only. A generated synonym is not a business fact."""
    options = set()
    pairs = {word for word in terms if len(word) == 2}
    for name, aliases in topics.items():
        if len(name) < 3 or not _WORDS.fullmatch(name):
            continue
        if name in text:
            options.add(name)
            continue
        vocabulary = {a for a in aliases if len(a) >= 3 and _WORDS.fullmatch(a)}
        cues = pairs & _terms(" ".join([name, *vocabulary]))
        if any(a in text for a in vocabulary) or any(
            len(set(a + b)) == 4 for a in cues for b in cues
        ):
            options.add(name)
    return options.pop() if len(options) == 1 else ""


class Navigation:
    """Candidate-only title and opening-text lookup on a fixed visible set."""

    def __init__(
        self, documents: Mapping[str, Hashable], headings: Mapping[Hashable, str] | None = None
    ):
        self.documents = dict(documents)
        self._directories = {}
        self._titles = {}
        opening_terms = {}
        self._postings = defaultdict(list)
        for path, key in self.documents.items():
            directory, _, name = path.rpartition("/")
            self._directories.setdefault(directory, None)
            self._titles[path] = unicodedata.normalize("NFKC", name.rpartition(".")[0])
            tokens = _terms(self._titles[path])
            if headings and key in headings:
                if key not in opening_terms:
                    opening_terms[key] = _terms(unicodedata.normalize("NFKC", headings[key][:180]))
                tokens.update(opening_terms[key])
            for token in tokens:
                self._postings[token].append(path)

    def suggest(
        self, query: str, *, topics: Mapping[str, Sequence[str]] | None = None
    ) -> list[str]:
        """Rank only empty searches. Require the original project and stage before LIMIT."""
        text = unicodedata.normalize("NFKC", query)
        if any(marker in text for marker in ("/", "\\", "::")) or _NAVIGATION.search(text):
            return []
        request = parse_question(query)
        if request and (request.page or not request.terms):
            return []
        if not request and not re.search(r"[?？]|找|哪些|哪份|查一下|举例", text):
            return []
        scope = QuestionScope.parse(query)
        scoped = bool(scope.codes or scope.stages)
        if scope.regions and not scoped:
            return []
        roots = set(scope.directories(self._directories)) if scoped else set()
        if scoped and not roots:
            return []
        cross_project = bool(re.search(r"不同的?项目|跨项目", text))
        # Require meaningful matching terms; generic project labels must not admit a document.
        for name in scope.regions:
            text = text.replace(name, " ")
        terms = _terms(text)
        hint = _topic(text, terms, topics) if topics else ""
        candidates = defaultdict(list)
        for token in sorted(terms | _terms(hint)):
            for path in self._postings.get(token, ()):
                candidates[path].append(token)
        ranks = []
        for path, matches in candidates.items():
            directory = path.rpartition("/")[0]
            if scoped and (
                not scope.matches(directory)
                or not any(directory == root or directory.startswith(root + "/") for root in roots)
            ):
                continue
            title = self._titles[path]
            matches = [token for token in matches if token in terms]
            named = bool(hint and hint in title)
            if not named and len(matches) < 2 and not any(len(m) >= 3 for m in matches):
                continue
            score = sum(
                (2 if token in title else 1)
                * (len(token) - 1)
                * log(1 + len(self.documents) / len(self._postings[token]))
                for token in matches
            )
            ranks.append((not named, -score, len(title), path))
        chosen, projects, digests = [], set(), set()
        for _, _, _, path in sorted(ranks):
            key = self.documents[path]
            if key in digests:
                continue
            if cross_project:
                codes = QuestionScope.parse(path.rpartition("/")[0]).codes
                if len(codes) != 1 or codes[0] in projects:
                    continue
                projects.add(codes[0])
            chosen.append(path)
            digests.add(key)
            if len(chosen) == 5:
                break
        return chosen
