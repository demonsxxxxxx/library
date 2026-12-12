"""Stable evidence addresses for verified Word grid origins, independent of Markdown."""
import re
from dataclasses import dataclass

from .archive import Revision
from .evidence_ids import CELL_ID_PATTERN
from .models import DocxInput, DocxLocator, OfficeLocator, PdfLocator, SourceMapRow
_CELL_ID = re.compile(CELL_ID_PATTERN)


@dataclass(frozen=True)
class WordEvidence:
    evidence_id: str
    locator: OfficeLocator | DocxLocator | PdfLocator
    text: str
    offset: int = 0
    row: SourceMapRow | None = None

    @property
    def kind(self):
        return self.row.kind if self.row else "native"


def is_native_word_table(rev: Revision, row: SourceMapRow) -> bool:
    # The verified native archive contains readable Markdown at this table pin.
    # Other adapters may emit a placeholder and supply original cells separately.
    return (
        isinstance(rev.manifest.input, DocxInput)
        and rev.manifest.parser.name == "library-native"
        and row.kind == "table"
        and isinstance(row.locator, DocxLocator)
        and row.locator.table is not None
        and row.table_id == f"table-{row.locator.table}"
    )


def verified_word_tables(rev: Revision):
    # Only this adapter asserts original Word table ordinals. E.g. AnyDoc tables
    # contain component geometry, not verified source ordinals.
    if isinstance(rev.manifest.input, DocxInput) and rev.manifest.parser.name == "weknora-office-builtin":
        for table in rev.tables:
            loc = table.locator
            if (table.source == "native" and isinstance(loc, OfficeLocator) and loc.table is not None
                    and table.table_id == f"table-{loc.table}"):
                yield table


def grid_cell(table, cell):
    if not cell.text.strip():
        return None
    loc = table.locator.model_copy(update={"row": cell.row + 1, "column": cell.col + 1})
    return WordEvidence(f"cell-{loc.table}-{loc.row}-{loc.column}", loc, cell.text)


def resolve_word_evidence(rev: Revision, evidence_id: str) -> WordEvidence | None:
    if not isinstance(rev.manifest.input, DocxInput):
        return None
    if _CELL_ID.fullmatch(evidence_id):
        number, row, col = map(int, evidence_id.split("-")[1:])
        for table in verified_word_tables(rev):
            if table.locator.table == number:
                cell = next((c for c in table.grid.cells if (c.row, c.col) == (row - 1, col - 1)), None)
                return grid_cell(table, cell) if cell is not None else None
        return None
    row = next((r for r in rev.source_map if r.source_map_id == evidence_id), None)
    if row is None or (row.kind not in {"native", "ocr"} and not is_native_word_table(rev, row)):
        return None
    return WordEvidence(evidence_id, row.locator, rev.content[row.content_start:row.content_end], row.content_start, row)
