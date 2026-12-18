"""Opt-in, deterministic project form selection for auto chat."""
from __future__ import annotations

from dataclasses import dataclass

from library.agent.form_evidence import locate_label, verify_original
from library.db.session import session_scope
from library.repositories.form_catalog import (
    IncompleteCatalog, Scope, inventory, previous_selection, selected_files,
)
from library.services.form_selection import UNCONFIRMED, latest, parse_question


@dataclass(frozen=True)
class Reply:
    answer: str
    scope: dict | None = None


async def answer_project_forms(message: str, session_id: str, turn_index: int) -> Reply | None:
    request = parse_question(message)
    if not request:
        return None
    field = request.field
    previous = None
    async with session_scope() as db:
        if request.followup:
            previous = await previous_selection(db, session_id, turn_index)
            if not previous:
                return None
        if request.submitted:
            return Reply(UNCONFIRMED, previous)
        kinds = request.kinds or tuple(previous["pins"])
        if previous and (not kinds or not set(kinds).issubset(previous["pins"])):
            return Reply("上一轮未核实这张表，请先指定项目和阶段重新选版。", previous)
        prior = Scope(previous["project"], previous["stage"], tuple(previous.get("labels", ()))) if previous else None
        try:
            scope, entries = await inventory(db, message, prior)
        except IncompleteCatalog:
            return Reply("目录超出试点核验范围，无法确认当前版本。")
        if not scope:
            return Reply("无法唯一确定项目和申报阶段，请提供完整的项目名和阶段名。")
        # Load description JSON and storage keys for the winners only. Release
        # the database connection before reading originals from the share.
        choices = {kind: latest(entries, kind) for kind in kinds}
        file_ids = {entry.file_id for entry, _ in choices.values() if entry}
        files = await selected_files(db, file_ids)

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
        revision = await verify_original(entry.entry_id, file, kind, version) if file else None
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
            location = locate_label(revision, field)
            if not location:
                continue
            message_text = f"{title}中「{field}」{location.description}"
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
        lines.append(f"在当前已核实的底稿中未找到「{field}」的位置证据。")
    if not field and citations:
        lines.append("以上仅限当前已登记的内部撰写稿，公盘可能有更新；递交版本需另核对递交凭证。")
    answer = "\n\n".join(lines + citations)
    # Never silently switch the set of pinned forms halfway through a conversation.
    state = previous or {"project": scope.project, "stage": scope.stage, "pins": pins, "labels": scope.labels}
    return Reply(answer, state)
