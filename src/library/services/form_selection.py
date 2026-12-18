"""Shared deterministic intent and draft ranking. No model or storage calls."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from library.repositories.form_catalog import FINAL_MARKER, Candidate, compact, draft_role
from library.services.form_labels import KINDS, form_kind

_VERSION = re.compile(r"v(\d+(?:\.\d+){0,3})(?!\d|\.\d)|第(\d+)版")
_DATE = re.compile(r"(?<!\d)(20\d\d)[./_-]?(\d\d)[./_-]?(\d\d)(?!\d)")
_ASK_VERSION = re.compile(r"哪(?:个|一)?版|版本|最新(?:版|稿)|用哪(?:个|份)|哪份|底稿")
_SUBMITTED = re.compile(r"递交|提交|报送|上报")
_SHORT_VERSION = re.compile(
    r"(?:那|那么|请问)?(?:这两张表|这两份|它们|研制表|生产表)?"
    r"(?:已经|已|实际|最终|当前|现在|最新|内部)?(?:递交|提交|报送|上报|撰写|使用|用)?"
    r"(?:的)?(?:是|用|应该用)?哪(?:个|一)?(?:版本?|份)(?:呢|啊)?"
)
_FIELD = re.compile(
    r"(?:那|请问)?(?:这次)?(?:写|填写)?(?:(研制|生产)(?:情况信息表|表)(?:中|里)?的?,?)?"
    r"(?:拟填写的|要填的)?([^,?。!]+)"
)
_WHERE = re.compile(r"(?:应该|要)?(?:填)?(?:在|从)(?:正文)?哪(?:一?格|里|儿|一?列|一?行)")
_LABELS = {
    "哪家单位负责生产": "生产单位", "负责生产的单位": "生产单位", "生产单位": "生产单位",
    "报材料的单位": "申报单位", "申报单位": "申报单位", "注册地址": "注册地址",
    "生产地址": "生产地址", "研制单位": "研制单位", "委托单位": "委托单位",
    "单位名称": "单位名称", "受托单位": "受托单位",
}
UNCONFIRMED = "未核实到与原件对应的递交凭证，无法确认已递交版本。"


@dataclass(frozen=True)
class Request:
    kinds: tuple[str, ...]
    followup: bool = False
    field: str | None = None
    submitted: bool = False


def parse_question(message: str) -> Request | None:
    question = compact(message).rstrip("?。!")
    names = re.findall(r"(研制|生产)(?=(?:[和、与及/](?:研制|生产))?情况信息表)", question)
    if names and _ASK_VERSION.search(question):
        return Request(tuple(k for k in KINDS if k in names), submitted=bool(_SUBMITTED.search(question)))
    if _SHORT_VERSION.fullmatch(question):
        return Request(tuple(k for k in KINDS if k + "表" in question), followup=True,
                       submitted=bool(_SUBMITTED.search(question)))
    field = _FIELD.fullmatch(question)
    if not field or not _WHERE.search(field[2]):
        return None
    # Match a location on either side of a known label, without transferring
    # the previous scope to a question about another project or document.
    before, after = _WHERE.split(field[2], maxsplit=1)
    if before and re.fullmatch(r"(?:填写|填|核对|查看|查)?(?:呢|啊)?", after):
        label = before
    elif not before:
        label = re.sub(r"^(?:查|看|核对)(?:到)?(?:是)?", "", after)
    else:
        return None
    # Preserve the existing short-form administrative label grammar in chat.
    if label not in _LABELS and (
        not re.fullmatch(r"[一-鿿]{2,16}", label)
        or re.search(r"项目|工程|阶段|其他|别的", label)
        or not label.endswith(("单位", "名称", "地址", "编号", "日期", "电话", "联系人",
                               "签字", "签章", "型号", "代码", "范围"))
    ):
        return None
    return Request((field[1],) if field[1] else (), followup=True, field=_LABELS.get(label, label))


def version_number(name: str) -> tuple[int, ...] | None:
    matches = _VERSION.findall(compact(name))
    if len(matches) != 1:
        return None
    parts = [int(p) for p in (matches[0][0] or matches[0][1]).split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def dated(name: str) -> date | None:
    dates = _DATE.findall(compact(name))
    if len(dates) == 1:
        try:
            return date(*map(int, dates[0]))
        except ValueError:
            return None
    return None


def version_folder(name: str) -> bool:
    return bool(_VERSION.fullmatch(compact(name)))


def delivery_phase(folders: tuple[str, ...]) -> str | None:
    """Only a standalone phase folder is a reliable delivery boundary."""
    labels = [d for d in folders if re.fullmatch(r"(?:\d+[-_.、]?)?第[一二三四五六七八九十百0-9]+阶段", d)]
    return labels[0] if len(labels) == 1 else None


def family_title(stem: str) -> str:
    """Keep document numbers and qualifiers; strip only version and file date tokens."""
    stem = compact(stem)
    return _VERSION.sub("", _DATE.sub("", FINAL_MARKER.sub("", stem))).strip("-_.、()")


def latest(entries: list[Candidate], kind: str) -> tuple[Candidate | None, str]:
    eligible = [e for e in entries if form_kind(e.name) == kind]
    drafts = [e for e in eligible if draft_role(e) == "internal"]
    return rank_versions(drafts or eligible)


def rank_versions(entries: list[Candidate]) -> tuple[Candidate | None, str]:
    """Rank one document family after project, branch and purpose have been resolved."""
    if len({delivery_phase(e.folders) for e in entries}) > 1:
        return None, "底稿分属不同交付阶段，无法确认适用版本。"
    candidates = [(version_number(e.name), e) for e in entries]
    if not candidates:
        return None, "当前目录没有可核实的底稿。"
    if any(version is None or FINAL_MARKER.search(compact(e.name)) for version, e in candidates):
        return None, "存在版本号不明的文件，无法确认最新底稿。"
    for version, entry in candidates:
        if any(version_folder(folder) and version_number(folder) != version for folder in entry.folders):
            return None, "目录版本号与文件名冲突，需核对原件。"
        if _DATE.search(entry.name) and not dated(entry.name):
            return None, "文件名日期无法核实，需核对原件。"
    version = max(v for v, _ in candidates)
    newest = [e for v, e in candidates if v == version]
    if len(newest) > 1:
        dates = [dated(e.name) for e in newest]
        if None not in dates:
            last_date = max(dates)
            newest = [e for e, d in zip(newest, dates) if d == last_date]
    if len(newest) != 1:
        return None, "同一版本存在冲突，需核对原件。"
    stamp = dated(newest[0].name)
    if stamp and any(v < version and (d := dated(e.name)) and d > stamp for v, e in candidates):
        return None, "版本顺序与日期冲突，需核对原件。"
    return newest[0], version_label(version)


def version_label(version: tuple[int, ...]) -> str:
    label = ".".join(str(part) for part in version)
    return "V" + re.sub(r"(?:\.0)+$", "", label)
