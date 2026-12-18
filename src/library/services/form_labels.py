"""Read titles and label locations from verified Word body evidence only."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from library.document_revisions.models import DocxLocator, TableData
from library.repositories.form_catalog import compact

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


def verify_title(content: str, kind: str, version: str) -> bool:
    # A filename or a mention in an appendix alone is insufficient.
    # Restrict the check to a title-shaped line. Prose mentioning another form
    # (for example a reference in a quality report) cannot confirm a title.
    for line in content[:2048].splitlines()[:12]:
        title = compact(line).strip("#*|")
        match = re.fullmatch(
            r"(?:附[件表]\d*[:、.]?)?(?:产品|药品)?(?:研制|生产)情况信息表"
            r"(?:\(?(v\d+(?:\.\d+)*)\)?)?", title,
        )
        if match:
            stated = re.sub(r"(?:\.0)+$", "", match[1] or "")
            return form_kind(title) == kind and (not stated or stated == version.casefold())
    return False


@dataclass(frozen=True)
class Location:
    description: str
    map_id: str | None = None


def locate_in_body(field: str, grids: Iterable[TableData], texts: Iterable[str]) -> Location | None:
    """Caller has already checked source ordinals, either native or from a verified archive."""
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
            if field == "生产单位" and any(
                other.row == cell.row + 1 and other.col == cell.col
                and compact(other.text).rstrip(":") == "生产地址" for other in cells
            ):
                desc += "（下一行同列为「生产地址」）"
            pin = None if isinstance(table.locator, DocxLocator) else (
                f"cell-{table.locator.table}-{row}-{column}"
            )
            origins.append((desc, pin))
            if len(origins) > 8:
                return Location("有多处同名标签，请补充所在小节。")
    if origins:
        positions = "、".join(item[0] for item in origins)
        return Location(f"标签位置为{positions}。", origins[0][1] if len(origins) == 1 else None)
    if document_hit or any(field in compact(text) for text in texts):
        return Location("原件中有相关文字，无法核实具体单元格。")
    return None
