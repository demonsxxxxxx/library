"""Opt-in, deterministic project form selection for auto chat."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select

from library.agent.form_evidence import KINDS, form_kind, locate_label, verify_original
from library.db.models import Conversation, File, TaskOutcome
from library.db.session import session_scope
from library.repositories.form_catalog import (
    Candidate, IncompleteCatalog, Scope, compact, inventory,
)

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
    r"(?:那|请问)?(?:(研制|生产)(?:情况信息表|表)(?:中|里)?的?)?"
    r"([\u4e00-\u9fff]{2,16}?)(?:应该|要)?(?:填)?(?:在|从)哪(?:一?格|里|儿|一?列|一?行)"
    r"(?:填|填写|核对|查|查看)?(?:呢|啊)?"
)
_UNCONFIRMED = "未核实到与原件对应的递交凭证，无法确认已递交版本。"


@dataclass(frozen=True)
class Reply:
    answer: str
    scope: dict | None = None


def _version(name: str):
    matches = _VERSION.findall(compact(name))
    if len(matches) != 1:
        return None
    parts = [int(p) for p in (matches[0][0] or matches[0][1]).split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def _dated(name: str):
    dates = _DATE.findall(compact(name))
    if len(dates) == 1:
        try:
            return date(*map(int, dates[0]))
        except ValueError:
            return None
    return None


def _latest(entries: list[Candidate], kind: str):
    candidates = [(_version(e.name), e) for e in entries if form_kind(e.name) == kind]
    if not candidates:
        return None, "当前目录没有可核实的底稿。"
    if any(version is None for version, _ in candidates):
        return None, "存在版本号不明的文件，无法确认最新底稿。"
    version = max(v for v, _ in candidates)
    newest = [e for v, e in candidates if v == version]
    if len(newest) > 1:
        dates = [_dated(e.name) for e in newest]
        if None not in dates:
            latest = max(dates)
            newest = [e for e, d in zip(newest, dates) if d == latest]
    if len(newest) != 1:
        return None, "同一版本存在冲突，需核对原件。"
    label = ".".join(str(part) for part in version)
    return newest[0], "V" + re.sub(r"(?:\.0)+$", "", label)


async def _previous(db, session_id: str, turn_index: int) -> dict | None:
    if not turn_index:
        return None
    detail = await db.scalar(
        select(TaskOutcome.detail).join(Conversation, Conversation.id == TaskOutcome.object_id)
        .where(Conversation.session_id == session_id, Conversation.turn_index == turn_index - 1,
               Conversation.ended_at.is_not(None), TaskOutcome.task_kind == "run_turn",
               TaskOutcome.object_kind == "conversation", TaskOutcome.outcome == "applied")
        .order_by(TaskOutcome.completed_at.desc()).limit(1)
    )
    return detail.get("project_forms") if isinstance(detail, dict) else None


async def answer_project_forms(message: str, session_id: str, turn_index: int) -> Reply | None:
    question = compact(message).rstrip("?。!")
    field = _FIELD.fullmatch(question)
    if field and re.search(r"项目|工程|阶段|其他|别的", field[2]):
        return None
    if field and not field[2].endswith((
        "单位", "名称", "地址", "编号", "日期", "电话", "联系人", "签字", "签章", "型号", "代码", "范围",
    )):
        return None
    form_names = re.findall(r"(研制|生产)(?=(?:[和、与及/](?:研制|生产))?情况信息表)", question)
    explicit = bool(form_names)
    if not field and not (explicit and _ASK_VERSION.search(question)) and not (
        turn_index and _SHORT_VERSION.fullmatch(question)
    ):
        return None
    previous = None
    async with session_scope() as db:
        if field or not explicit:
            previous = await _previous(db, session_id, turn_index)
            if not previous:
                return None
        if not field and _SUBMITTED.search(question):
            # No trusted receipt source is configured for this pilot.
            return Reply(_UNCONFIRMED, previous)
        if previous:
            kinds = list(previous["pins"])
            requested = field[1] if field else next((k for k in KINDS if k + "表" in question), None)
            if not kinds or (requested and requested not in kinds):
                return Reply("上一轮未核实这张表，请先指定项目和阶段重新选版。", previous)
            if requested:
                kinds = [requested]
        else:
            kinds = [k for k in KINDS if k in form_names]
        prior = Scope(previous["project"], previous["stage"]) if previous else None
        try:
            scope, entries = await inventory(db, question, prior)
        except IncompleteCatalog:
            return Reply("目录超出试点核验范围，无法确认当前版本。")
        if not scope:
            return Reply("无法唯一确定项目和申报阶段，请提供完整的项目名和阶段名。")
        # Load description JSON and storage keys for the winners only. Release
        # the database connection before reading originals from the share.
        choices = {kind: _latest(entries, kind) for kind in kinds}
        file_ids = {entry.file_id for entry, _ in choices.values() if entry}
        files = {f.id: f for f in await db.scalars(
            select(File).where(File.id.in_(file_ids), File.deleted_at.is_(None))
        )}

    lines, citations = [], []
    pins = {}
    for kind in kinds:
        title = kind + "情况信息表"
        entry, version = choices[kind]
        if not entry:
            lines.append(title + "，" + version)
            continue
        file = files.get(entry.file_id)
        if previous and previous["pins"][kind]["entry_id"] != entry.entry_id:
            lines.append(f"{title}的当前版本已变化，请重新选版。")
            continue
        revision = await verify_original(entry.entry_id, file, kind) if file else None
        if not revision:
            lines.append(f"{title} {version} 的原件或归档尚无法核实，不能推荐旧版。")
            continue
        rid = str(revision.manifest.ref.revision_id)
        pin = {"entry_id": entry.entry_id, "revision_id": rid,
               "sha256": file.sha256, "version": version}
        if previous and previous["pins"].get(kind) != pin:
            lines.append(f"{title}的当前版本已变化，请重新选版。")
            continue
        pins[kind] = pin
        map_id = None
        if field:
            location = locate_label(revision, field[2])
            if not location:
                continue
            message_text = f"{title}中「{field[2]}」{location.description}"
            map_id = location.map_id
        else:
            message_text = f"{title}建议使用内部撰写版 {version}。"
        marker = chr(ord("a") + len(citations))
        lines.append(f"{message_text}[^{marker}]")
        source = f"[^{marker}]: entry_id={entry.entry_id}, draft_revision={rid}"
        if map_id:
            source += f", revision_id={rid}, source_map_id={map_id}"
        citations.append(source)

    if field and not citations and pins:
        lines.append(f"在当前已核实的底稿中未找到「{field[2]}」的位置证据。")
    if not field and citations:
        lines.append("以上仅供内部撰写，递交版本需另核对递交凭证。")
    answer = "\n\n".join(lines + citations)
    # Never silently switch the set of pinned forms halfway through a conversation.
    state = previous or {"project": scope.project, "stage": scope.stage, "pins": pins}
    return Reply(answer, state)
