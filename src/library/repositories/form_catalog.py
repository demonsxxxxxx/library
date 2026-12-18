"""Resolve one live folder pair and enumerate current entries without relevance ranking."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from library.db.models import Conversation, File, FileEntry, Folder, TaskOutcome
from library.repositories.entries import ACTIVE_LIFECYCLES


def compact(text: str) -> str:
    return re.sub(r"[\s【】\[\]《》]", "", unicodedata.normalize("NFKC", text)).casefold()


_EXCLUDED = re.compile(
    r"模板|样表|空表|样例|示例|待更新|备份|旧版|旧稿|历史|作废|废弃|回执|已递交|已提交|已报送"
    r"|backup|template|^\~\$|\.bak$"
)
# Do not take a partial inventory and call the maximum 'latest'.
_MAX_FOLDERS = 100_000
_BATCH = 400
_MAX_ENTRIES = 1_000


@dataclass(frozen=True)
class Scope:
    project: str
    stage: str
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class Candidate:
    entry_id: str
    name: str
    file_id: str
    folders: tuple[str, ...] = ()


@dataclass(frozen=True)
class FolderNode:
    id: str
    parent_id: str | None
    name: str


class IncompleteCatalog(ValueError):
    pass


def _ancestors(folders: dict[str, FolderNode], leaf: str | None) -> set[str]:
    visited = set()
    while leaf is not None:
        if leaf in visited or leaf not in folders or _EXCLUDED.search(folders[leaf].name):
            return set()
        visited.add(leaf)
        leaf = folders[leaf].parent_id
    return visited


def _split_scopes(folders: dict[str, FolderNode], question: str) -> set[Scope]:
    # A partial project code (A inside AB) cannot establish a scope.
    labels = {
        row.name for row in folders.values()
        if len(row.name) > 1 and row.name in question
        and row.name not in {"研制", "生产", "情况信息表", "信息表", "项目", "阶段", "申报"}
        and "情况信息表" not in row.name
        and not (row.name[0].isascii() and row.name[0].isalnum()
                 and not re.search(r"(?<![a-z0-9])" + re.escape(row.name), question))
        and not (row.name[-1].isascii() and row.name[-1].isalnum()
                 and not re.search(re.escape(row.name) + r"(?![a-z0-9])", question))
    }
    labels = {label for label in labels if not any(label != other and label in other for other in labels)}
    if len(labels) != 2:
        return set()
    hits = {row.id for row in folders.values() if row.name in labels}
    pairs = {
        Scope(project, stage) for stage in hits
        for project in _ancestors(folders, stage) if project in hits and project != stage
        and folders[project].name != folders[stage].name
    }
    return pairs


_COMBINED = re.compile(r"([a-z]+[0-9]+[a-z]*)\(([^()]+)\)")
_PROJECT_CODE = re.compile(r"(?<![a-z0-9])[a-z]+[0-9]+[a-z]*(?![a-z0-9])")
_NOT_DRAFT = re.compile(
    r"递交|正式版|最终版|交付版|申报资料交付|反馈|交付客户|客户交付|客户申报|已批准|已生效|归档|终版"
    r"|申报支持|项目数据|原始数据|客户提供|客供资料|存档|送审|发客户|外发|对外|申报版"
)
FINAL_MARKER = re.compile(r"定稿|终稿|(?<![a-z])final(?![a-z])")
_DRAFT = re.compile(r"内部撰写|内部撰稿|撰写稿|内部草稿")
_REGION_STAGE = re.compile(r"(?:中国|美国|欧洲|澳洲|中美欧?|中美澳)(?:bla|ind|nda)")


def project_labels(folder: str) -> tuple[str, str | None]:
    pair = _COMBINED.fullmatch(compact(folder))
    return (pair[1].upper(), pair[2].upper()) if pair else (folder, None)


def registered_stage(folder: str, sections: tuple[str, ...]) -> tuple[str, str | None]:
    """Narrow a multi-market project only on an explicit, compatible child folder."""
    code, stage = project_labels(folder)
    if not stage or not (joint := re.fullmatch(r"(中美[欧澳]?)(IND|BLA|NDA)", stage)):
        return code, stage
    markets = {"中": "中国", "美": "美国", "欧": "欧洲", "澳": "澳洲"}
    allowed = {markets[k] + joint[2] for k in joint[1]}
    labels = {re.sub(r"^\d+[-_.、]?", "", part).upper() for part in sections}
    children = labels & allowed
    return (code, next(iter(children))) if len(children) == 1 else (code, stage)


def match_scope(folders: dict[str, FolderNode], question: str) -> Scope | None:
    """Accept both a project / stage pair and one project(stage) folder."""
    question = compact(question)
    codes = {code for code in _PROJECT_CODE.findall(question) if not re.fullmatch(r"v[0-9]+", code)}
    if len(codes) > 1 or len(set(re.findall(r"bla|ind|nda", question))) > 1:
        return None
    regions = _REGION_STAGE.findall(question)
    if len(set(regions)) > 1:
        return None
    candidates = set()
    for folder in folders.values():
        pair = _COMBINED.fullmatch(folder.name)
        if not pair or codes != {pair[1]} or not _ancestors(folders, folder.id):
            continue
        code, stage = pair.groups()
        if re.search(r"(?<![a-z0-9])" + re.escape(code) + r"(?:\(" + re.escape(stage)
                     + r"\)|" + re.escape(stage) + r")(?![a-z0-9])", question):
            candidates.add(Scope(folder.id, folder.id))
    candidates.update(_split_scopes(folders, question))
    return next(iter(candidates)) if len(candidates) == 1 else None


def draft_role(entry: Candidate) -> str:
    """A path describes a branch, never proof of a submission or approval."""
    parts = (*entry.folders, compact(entry.name))
    if any(_EXCLUDED.search(part) for part in parts):
        return "excluded"
    if (any(_NOT_DRAFT.search(part) for part in parts)
            or any(FINAL_MARKER.search(part) for part in entry.folders)):
        return "other_branch"
    return "internal" if any(_DRAFT.search(part) for part in entry.folders) else "unclassified"


def draft_candidates(entries: Iterable[Candidate], *, require_internal: bool = False) -> list[Candidate]:
    """Rank drafts only. A customer, submission or historical branch is not a draft."""
    result: list[Candidate] = []
    for entry in entries:
        name = compact(entry.name)
        if not any(k + "情况信息表" in name for k in ("研制", "生产")):
            continue
        role = draft_role(entry)
        if role != "internal" and (role != "unclassified" or require_internal):
            continue
        result.append(entry)
        if len(result) > _MAX_ENTRIES:
            raise IncompleteCatalog
    return result


def matches_project(entry: Candidate, project: str) -> bool:
    """Reject explicit references to a sibling project inside a draft folder."""
    combined = _COMBINED.fullmatch(project)
    if combined:
        code, stage = combined.groups()
    elif _PROJECT_CODE.fullmatch(project):
        code, stage = project, ""
    else:
        return True
    prefix = re.match(r"[a-z]+", code)[0]
    for part in (*entry.folders, compact(entry.name)):
        for identifier in _PROJECT_CODE.findall(part):
            if identifier.startswith(prefix) and identifier != code:
                return False
        if stage and any(region != stage for region in _REGION_STAGE.findall(part)):
            return False
        if stage and any(phase not in stage for phase in re.findall(r"bla|ind|nda", part)):
            return False
    return True


def _relative(folders: dict[str, FolderNode], leaf: str, stage: str) -> tuple[str, ...] | None:
    if stage not in _ancestors(folders, leaf):
        return None
    path = []
    while leaf != stage:
        node = folders[leaf]
        path.append(node.name)
        leaf = node.parent_id
    return tuple(reversed(path))


async def inventory(
    db: AsyncSession, question: str, prior: Scope | None,
) -> tuple[Scope | None, list[Candidate]]:
    rows = (await db.execute(
        select(Folder.id, Folder.parent_id, Folder.name).where(Folder.deleted_at.is_(None))
        .limit(_MAX_FOLDERS + 1)
    )).all()
    if len(rows) > _MAX_FOLDERS:
        raise IncompleteCatalog
    folders = {row.id: FolderNode(row.id, row.parent_id, compact(row.name)) for row in rows}
    if prior:
        if not prior.labels:
            return None, []
        question = ",".join(prior.labels)
    scope = match_scope(folders, question)
    if prior and scope != Scope(prior.project, prior.stage):
        return None, []
    if not scope or scope.project not in _ancestors(folders, scope.stage):
        return None, []

    # Fixed-size IN batches bound statement parameters, not the number of
    # unrelated files a project can contain. Pending drafts must participate.
    paths = {key: parts for key in folders if (parts := _relative(folders, key, scope.stage)) is not None}
    folder_ids = list(paths)
    candidates = []
    for offset in range(0, len(folder_ids), _BATCH):
        rows = await db.stream(select(FileEntry.id, FileEntry.display_name, FileEntry.file_id, FileEntry.folder_id)
            .join(File, File.id == FileEntry.file_id)
            .where(FileEntry.folder_id.in_(folder_ids[offset:offset+_BATCH]),
                   FileEntry.lifecycle.in_(ACTIVE_LIFECYCLES), FileEntry.deleted_at.is_(None),
                   File.deleted_at.is_(None), FileEntry.display_name.contains("表")))
        try:
            async for batch in rows.partitions(_BATCH):
                candidates.extend(draft_candidates(Candidate(eid, name, fid, paths[parent])
                                                   for eid, name, fid, parent in batch))
                if len(candidates) > _MAX_ENTRIES:
                    raise IncompleteCatalog
        finally:
            await rows.close()
    labels = tuple(folders[key].name for key in dict.fromkeys((scope.project, scope.stage)))
    result = Scope(scope.project, scope.stage, labels)
    # Combined project folders have several parallel business branches. A bare
    # filename there does not establish that the file is an internal draft.
    if scope.project == scope.stage:
        candidates = [e for e in candidates if draft_role(e) == "internal"]
    return result, [e for e in candidates if matches_project(e, labels[0])]


async def previous_selection(db: AsyncSession, session_id: str, turn_index: int) -> dict | None:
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


async def selected_files(db: AsyncSession, file_ids: set[str]) -> dict[str, File]:
    return {f.id: f for f in await db.scalars(
        select(File).where(File.id.in_(file_ids), File.deleted_at.is_(None))
    )}
