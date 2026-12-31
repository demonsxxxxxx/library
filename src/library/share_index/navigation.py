"""Single document-kind fallback for private, empty catalogue searches."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .question import QuestionScope

# P16 reviewed DeepSeek suggestions plus local wording. Each alias points
# to one navigation target. Original text remains the evidence.
KINDS = {
    "营业执照": ("企业执照", "工商执照", "营业证照", "法人执照", "经营执照"),
    "质量协议": ("质量保证协议", "质量约定书", "质量条款协议", "质量责任协议"),
    "采购合同": ("采购协议", "订货合同"),
    "用印申请表": ("盖章申请", "印章使用申请", "申请用印", "用印申请单"),
    "出库单": ("出库凭证", "仓库出库单"),
    "付款凭证": ("付款单据", "付款证明", "支付凭证", "付款回单"),
    "岗位说明书": ("岗位职责说明", "职位说明书", "岗位职责书"),
    "保密协议": ("保密合同", "保密约定书", "保密协议书"),
    "会议纪要": ("会议记录", "会议备忘", "会议要点"),
    "补充资料通知书": ("补正通知", "补充材料通知", "补件通知", "补充资料通知", "补正通知书"),
    "补充资料回复": ("补正回复", "补充材料回复", "补件回复", "补充资料答复", "补正答复"),
    "培训记录": ("培训登记", "培训情况记录"),
    "维修记录": ("维修台账", "维修登记", "维修情况记录"),
    "签字页": ("签名页", "签署页"),
}
_PARAPHRASES = {
    "营业执照": re.compile(r"工商登记(?:的|那张|那份)?(?:证照|执照|证)"),
    "质量协议": re.compile(r"(?:双方)?(?:约定|明确|划分)(?:双方)?质量(?:责任|职责|分工)"),
}
_LOOKUP = re.compile(
    r"帮我找|给我找|查找|搜索|找一下|查一下|去哪|哪里|在哪|哪份|有吗|有哪些|哪些|举例|找得到|能帮忙找到|吗[?？]?$"
)
_EXAMPLES = re.compile(r"不同的?项目|跨项目|各项目")
_REVIEW = re.compile(r"^(?:做资料核对|核对资料|查验资料)\s*[,，]\s*")
_CHECK_SIGNATURE = re.compile(
    r"(?:想|要|需要)?(?:核对|核实|查验)(?:签名|签字)\s*[,，]?\s*"
    r"(?:该|应该)?(?:翻|看|查)哪份(?:资料|文件|材料)\??"
)
_HEADING = re.compile(r"#{1,6}\s+(.+)")
_FRAMING = re.compile(
    r"帮我找|给我找|查找|搜索|找一下|查一下|请问|麻烦|能帮忙找到|找得到|能找到|"
    r"去哪里看|去哪找|哪里找|在哪里|在哪|哪份|有哪些|哪些|文件|材料|资料|原件|"
    r"那份|一份|那张|一张|举例子|举例|例子|举|阶段|项目|有|的|吗|呢|[ ,。?]"
)
_NUMBERING = re.compile(r"^\d{1,3}[.、 _-]+")
_OTHER_ROLE = re.compile(
    r"回复|答复|回函|通知|申请表|审批表|模板|样本|范本|草稿|说明|清单|作废|旧版"
)
_REPLY = re.compile(r"回复|答复|回函")


def notice_reply(path: str, term: str) -> bool:
    """A response often repeats the title of the notice it answers."""
    if not term.endswith(("通知", "通知书")) or _REPLY.search(term):
        return False
    return bool(_REPLY.search(path.rpartition("/")[2]))


def directory_label(name: str) -> str:
    return _NUMBERING.sub("", unicodedata.normalize("NFKC", name).strip())


@dataclass(frozen=True)
class DirectoryHint:
    title: str
    examples: bool

    def compatible_name(self, name: str) -> bool:
        return not _OTHER_ROLE.search(name.replace(self.title, "")) and not any(
            label in name for label in KINDS if label != self.title
        )

    def opening_title(self, opening: str) -> bool:
        """Require an entire heading in the first 180 characters of page one."""
        if not opening.startswith("[Page 1]\n"):
            return False
        for line in opening[:180].splitlines(keepends=True):
            if line.startswith("[Page ") and line.strip() != "[Page 1]":
                break
            if not line.endswith("\n") and len(opening) > 180:
                break
            if heading := _HEADING.fullmatch(line.strip()):
                return heading[1] == self.title
        return False

    def match(self, path: str) -> tuple[bool, str] | None:
        """Return direct-title flag and project for a navigation candidate."""
        directory, _, name = path.rpartition("/")
        named = self.title in name
        if not named and directory_label(directory.rpartition("/")[2]) != self.title:
            return None
        if not self.compatible_name(name):
            return None
        if self.examples:
            codes = QuestionScope.parse(directory).codes
            if len(codes) != 1:
                return None
            return named, codes[0]
        return named, ""


def directory_hint(query: str, scope: QuestionScope) -> DirectoryHint | None:
    """Consume only recognized lookup framing. Unparsed qualifiers block expansion."""
    text = unicodedata.normalize("NFKC", query).upper().strip()
    if not _LOOKUP.search(text) or max(len(scope.codes), len(scope.stages), len(scope.regions)) > 1:
        return None
    if scope.regions and not (scope.codes or scope.stages):
        return None
    for label in (*scope.codes, *scope.stages, *scope.regions):
        text = text.replace(label, " ")
    if scope.codes:
        text = _REVIEW.sub("", text.strip())
        if _CHECK_SIGNATURE.fullmatch(text):
            return DirectoryHint("签字页", False)
        if text.startswith("公司的"):
            subject = text.removeprefix("公司的")
            if subject.startswith(("营业执照", *KINDS["营业执照"])):
                text = subject
    examples = bool(_EXAMPLES.search(text))
    if examples:
        if scope.codes:
            return None
        text = re.sub(r"[一二三四五六七八九十两几\d]+个", "", _EXAMPLES.sub("", text))
    options = set()
    for title, aliases in KINDS.items():
        expressions = (title, *aliases)
        if title in _PARAPHRASES:
            expressions += tuple(_PARAPHRASES[title].findall(text))
        for expression in expressions:
            if expression in text and not _FRAMING.sub("", text.replace(expression, "", 1)):
                options.add(title)
    if len(options) == 1:
        return DirectoryHint(options.pop(), examples)
    return None
