"""Verify Word originals and locate field labels without exposing field values."""
from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from library.config import get_settings
from library.db.models import File
from library.document_revisions.archive import Revision, RevisionArchive
from library.document_revisions.models import DocxInput, DocxLocator
from library.document_revisions.passages import active_ref
from library.document_revisions.word_evidence import is_native_word_table, verified_word_tables
from library.repositories.form_catalog import compact
from library.storage import get_storage

KINDS = ("研制", "生产")
# Only known label text may be echoed as context, never arbitrary adjacent values.
_LABELS = frozenset({
    "申报单位", "研制单位", "生产单位", "单位名称", "注册地址", "生产地址",
    "受托单位", "委托单位", "境内", "境外", "自行生产", "委托生产",
})


def form_kind(text: str) -> str | None:
    normalized = compact(text)
    matches = [kind for kind in KINDS if kind + "情况信息表" in normalized]
    if re.search(r"(?:研制[、及与和/]生产|生产[、及与和/]研制)情况信息表", normalized):
        return None
    return matches[0] if len(matches) == 1 else None


async def verify_original(entry_id: str, file: File, kind: str) -> Revision | None:
    ref = active_ref(entry_id, file)
    if (not ref or file.ingest_status != "done"
            or (file.original_ext or "").lower().lstrip(".") != "docx"):
        return None
    try:
        digest = hashlib.sha256()
        size = 0
        async for chunk in get_storage().get(file.storage_key):
            size += len(chunk)
            if size > file.size_bytes:
                return None
            digest.update(chunk)
        if size != file.size_bytes or digest.hexdigest() != file.sha256:
            return None
        archive = RevisionArchive(Path(get_settings().library_home))
        rev = await asyncio.to_thread(archive.read, ref, allowed={ref})
    except (OSError, ValueError, ClientError, BotoCoreError):
        return None
    if not isinstance(rev.manifest.input, DocxInput):
        return None
    # A filename or a mention in an appendix alone is insufficient.
    # Restrict the check to a title-shaped line. Prose mentioning another form
    # (for example a reference in a quality report) cannot confirm a title.
    for line in rev.content[:2048].splitlines()[:12]:
        title = compact(line).strip("#*|")
        if re.fullmatch(
            r"(?:附[件表]\d*[:、.]?)?(?:产品)?(?:研制|生产)情况信息表"
            r"(?:\(?v\d+(?:\.\d+)*\)?)?", title,
        ):
            return rev if form_kind(title) == kind else None
    return None


@dataclass(frozen=True)
class Location:
    description: str
    map_id: str | None = None


def locate_label(rev: Revision, field: str) -> Location | None:
    """Use only verified source ordinals. No grid, no invented row or column."""
    native = {row.table_id for row in rev.source_map if is_native_word_table(rev, row)}
    grids = list(verified_word_tables(rev))
    grids.extend(t for t in rev.tables if isinstance(t.locator, DocxLocator)
                 and t.table_id in native and t.table_id == f"table-{t.locator.table}")
    origins = []
    document_hit = False
    for table in grids:
        cells = table.grid.cells
        for cell in cells:
            label = compact(cell.text).rstrip(":")
            if field not in label:
                continue
            document_hit = True
            if label != field:
                continue
            # This is the label's own origin, never an inferred input cell.
            row, column = cell.row + 1, cell.col + 1
            desc = f"第{table.locator.table}张表第{row}行第{column}列"
            for other in cells:
                if (other.row == cell.row and other.col + other.colspan == cell.col
                        and (adjacent := compact(other.text).rstrip(":")) in _LABELS
                        and adjacent != field):
                    desc += f"（左侧为「{adjacent}」）"
                    break
            pin = None if isinstance(table.locator, DocxLocator) else (
                f"cell-{table.locator.table}-{row}-{column}"
            )
            origins.append((desc, pin))
            if len(origins) > 8:
                return Location("有多处同名标签，请补充所在小节。")
    if origins:
        positions = "、".join(item[0] for item in origins)
        return Location(f"标签位置为{positions}。", origins[0][1] if len(origins) == 1 else None)
    if document_hit or any(
        row.kind in {"native", "table", "ocr"} and not getattr(row.locator, "word_part", None)
        and field in compact(rev.content[row.content_start:row.content_end])
        for row in rev.source_map
    ):
        return Location("原件中有相关文字，无法核实具体单元格。")
    return None
