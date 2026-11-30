"""Local Office evidence; no network, API keys, or optional worker needed for unit tests."""
import io
import os

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from openpyxl import Workbook

from library.document_revisions.anydoc import parse_anydoc
from library.document_revisions.archive import RevisionArchive, sha256
from library.document_revisions.models import DocumentRef


def saved(doc):
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def parse(data, fmt, md, *, version="0.2.5"):
    d = DocumentRef(file_id="f", entry_id="e", sha256=sha256(data))
    return parse_anydoc(data, document=d, filename="f."+fmt, format=fmt, python="", worker=lambda *_: {
        "sha256": d.sha256, "fmt": fmt, "version": version, "markdown": md, "grids": []})


def test_anydoc_display_row_and_duplicate(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Actual"
    for r, label in [(12,"A"), (19,"B"), (20,"B")]:
        ws.cell(r, 3, label)
        ws.cell(r, 4, 0.9444).number_format = "0.0%"
    md = "|  |  |\n| --- | --- |\n| A | 94.4% |\n| B | 94.4% |\n| B | 94.4% |\n"
    result = parse(saved(wb), "xlsx", md)
    archive = RevisionArchive(tmp_path)
    ref = result.publish(archive)
    rev = archive.read(ref, allowed={ref})
    assert rev.content == md
    assert [h.locator.cell for h in rev.find_literal("94.4%").hits] == ["D12", None, None]
    assert rev.manifest.status == "partial" and rev.manifest.parser.name == "anydoc"


def test_word_checked_symbol_supplement_and_repeat(tmp_path):
    doc = Document()
    for _ in range(2):
        doc.add_paragraph("Repeat")
    cell = doc.add_table(1, 1).cell(0, 0)
    p = cell.paragraphs[0]
    p.add_run("Pass ")
    sym = OxmlElement("w:sym")
    sym.set(qn("w:font"), "Wingdings 2")
    sym.set(qn("w:char"), "F052")
    p.add_run()._r.append(sym)
    result = parse(saved(doc), "docx", "Repeat\n\nRepeat\n\n| Pass |\n| --- |\n")
    archive = RevisionArchive(tmp_path)
    ref = result.publish(archive)
    rev = archive.read(ref, allowed={ref})
    checked, = rev.find_literal("Pass ☑").hits
    assert (checked.locator.table, checked.locator.row, checked.locator.column) == (1,1,1)
    assert all(h.locator.paragraph is None for h in rev.find_literal("Repeat").hits)
    assert "source_symbol_evidence_attached" in rev.manifest.coverage.warnings


def test_xlsx_repeated_label_keeps_verified_header(tmp_path):
    python = os.environ.get("LIBRARY_TEST_ANYDOC_PYTHON")
    if not python:
        pytest.skip("supply pinned AnyDoc Python for live XLSX test")
    wb = Workbook()
    for row in [("city", "region", "pop"), ("Paris", "north", 100), ("Lyon", "region", 200)]:
        wb.active.append(row)
    data = saved(wb)
    doc = DocumentRef(file_id="f", entry_id="e", sha256=sha256(data))
    archive = RevisionArchive(tmp_path)
    ref = parse_anydoc(data, document=doc, filename="city.xlsx", format="xlsx", python=python).publish(archive)
    rev = archive.read(ref, allowed={ref})
    assert rev.manifest.parser.version == "0.2.5"
    assert rev.content.splitlines()[:2] == ["| city | region | pop |", "| --- | --- | --- |"]
    table, = rev.tables
    assert [cell.text for cell in table.grid.cells if cell.header] == ["city", "region", "pop"]
    assert [h.locator.cell for h in rev.find_literal("region").hits] == ["B1", "B3"]


def test_anydoc_invalid_export_does_not_publish():
    with pytest.raises(ValueError, match="export identity"):
        parse(saved(Document()), "docx", "untrusted", version="0.2.4")
