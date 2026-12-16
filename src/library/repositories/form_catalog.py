"""Resolve one live folder pair and enumerate current entries without relevance ranking."""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from library.db.models import File, FileEntry, Folder
from library.repositories.entries import ACTIVE_LIFECYCLES


def compact(text: str) -> str:
    return re.sub(r"[\s【】\[\]《》]", "", unicodedata.normalize("NFKC", text)).casefold()


_EXCLUDED = re.compile(
    r"模板|样表|空表|样例|示例|待更新|备份|旧版|旧稿|历史|作废|废弃|回执|已递交|已提交|已报送"
    r"|backup|template|^\~\$|\.bak$"
)
# Do not take a partial inventory and call the maximum 'latest'.
_MAX_FOLDERS = 20_000
_MAX_SUBTREE = 500
_MAX_ENTRIES = 1_000


@dataclass(frozen=True)
class Scope:
    project: str
    stage: str


@dataclass(frozen=True)
class Candidate:
    entry_id: str
    name: str
    file_id: str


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


def _match(folders: dict[str, FolderNode], question: str) -> Scope | None:
    # A partial project code (A inside AB) cannot establish a scope.
    labels = {
        row.name for row in folders.values()
        if len(row.name) > 1 and row.name in question
        and row.name not in {"研制", "生产", "情况信息表", "信息表", "项目", "阶段", "申报"}
        and "情况信息表" not in row.name
        and not (row.name[-1].isascii() and row.name[-1].isalnum()
                 and not re.search(re.escape(row.name) + r"(?![a-z0-9])", question))
    }
    labels = {label for label in labels if not any(label != other and label in other for other in labels)}
    if len(labels) != 2:
        return None
    hits = {row.id for row in folders.values() if row.name in labels}
    pairs = {
        Scope(project, stage) for stage in hits
        for project in _ancestors(folders, stage) if project in hits and project != stage
        and folders[project].name != folders[stage].name
    }
    return next(iter(pairs)) if len(pairs) == 1 else None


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
    scope = prior or _match(folders, question)
    if not scope or scope.project not in _ancestors(folders, scope.stage):
        return None, []

    children = defaultdict(list)
    for row in folders.values():
        if not _EXCLUDED.search(row.name):
            children[row.parent_id].append(row.id)
    subtree = [scope.stage]
    pending = [scope.stage]
    while pending:
        descendants = children[pending.pop()]
        pending.extend(descendants)
        subtree.extend(descendants)
        if len(subtree) > _MAX_SUBTREE:
            raise IncompleteCatalog

    # Include pending and failed files. Their presence must block an older draft.
    entries = (await db.execute(
        select(FileEntry.id, FileEntry.display_name, FileEntry.file_id)
        .join(File, File.id == FileEntry.file_id)
        .where(FileEntry.folder_id.in_(subtree), FileEntry.lifecycle.in_(ACTIVE_LIFECYCLES),
               FileEntry.deleted_at.is_(None), File.deleted_at.is_(None))
        .limit(_MAX_ENTRIES + 1)
    )).all()
    if len(entries) > _MAX_ENTRIES:
        raise IncompleteCatalog
    return scope, [
        Candidate(entry_id, name, file_id) for entry_id, name, file_id in entries
        if not _EXCLUDED.search(compact(name))
    ]
