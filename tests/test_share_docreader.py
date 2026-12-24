"""Verify the same pinned DocReader dispatch at both ingestion boundaries."""

from io import BytesIO
from types import SimpleNamespace

import pytest
from docx import Document
from pypdf import PdfWriter

from library.config import get_settings
from library.document_revisions import _weknora_office_worker, _weknora_worker
from library.document_revisions.weknora import WeKnoraBuiltin, project_pages
from library.document_revisions.weknora_office import run_worker
from library.document_revisions.word_body import word_without_headers_and_footers
from library.share_index import docreader
from library.share_index.extract import ExtractError, extract, require_runtime
from test_pdf_document_revision import mixed_pdf


def test_requires_the_pinned_reader(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="WeKnora"):
        require_runtime(
            SimpleNamespace(pdf_revision_weknora_python="", pdf_revision_weknora_source="")
        )

    def fail(checkout, body, *, page_limit, text_only):
        assert text_only
        raise _weknora_worker.DocReaderSourceError("not the pinned reader")

    monkeypatch.setattr(_weknora_worker, "read_pdf", fail)
    with pytest.raises(_weknora_worker.DocReaderSourceError):
        docreader._project(tmp_path, ".pdf", mixed_pdf())
    with pytest.raises(ExtractError, match="parse"):
        docreader._project(tmp_path, ".xlsx", b"not authorized")


def test_preflight_requires_readable_modules_not_just_directories(tmp_path):
    import sys

    (tmp_path / "docreader" / "parser").mkdir(parents=True)
    cfg = SimpleNamespace(
        pdf_revision_weknora_python=sys.executable, pdf_revision_weknora_source=tmp_path
    )
    with pytest.raises(_weknora_worker.DocReaderSourceError):
        require_runtime(cfg)
    (tmp_path / "docreader" / "config.py").write_text("# another release")
    with pytest.raises(_weknora_worker.DocReaderSourceError):
        require_runtime(cfg)


@pytest.mark.parametrize(
    "failure, expected",
    [
        (ImportError("_imaging.so: failed to map segment from shared object"), 3),
        (ModuleNotFoundError("No module named 'PIL'"), 7),
        (_weknora_worker.DocReaderSourceError("unreadable source"), 7),
    ],
)
def test_child_distinguishes_file_memory_pressure_from_missing_runtime(
    monkeypatch, failure, expected
):
    import sys

    monkeypatch.setattr(docreader, "_limits", lambda: None)
    monkeypatch.setattr(sys, "addaudithook", lambda hook: None)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "argv", ["reader", ".docx", "checkout"])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(b"input")))

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(docreader, "_project", fail)
    assert docreader._main() == expected


def test_wrapped_extension_failure_does_not_block_unrelated_documents():
    import errno

    outer = ImportError("Importing the numpy C-extensions failed")
    inner = ImportError("libgfortran.so: failed to map segment from shared object")
    outer.__cause__ = inner
    assert docreader._import_exhausted_memory(outer)
    outer.__cause__ = OSError(errno.ENOMEM, "Cannot allocate memory")
    assert docreader._import_exhausted_memory(outer)
    outer.__cause__ = ModuleNotFoundError("No module named 'numpy'")
    assert not docreader._import_exhausted_memory(outer)
    outer.__cause__ = outer
    assert not docreader._import_exhausted_memory(outer)


def test_private_child_disallows_writes_network_and_helpers():
    import os

    for event, args in [
        ("open", ("data", "w", os.O_WRONLY)),
        ("socket.connect", ()),
        ("subprocess.Popen", ()),
        ("os.fork", ()),
    ]:
        with pytest.raises(PermissionError):
            docreader._private_only(event, args)


def test_private_docx_only_indexes_body(tmp_path, monkeypatch):
    doc = Document()
    doc.add_paragraph("before")
    doc.sections[0].header.paragraphs[0].text = "private header"
    raw = BytesIO()
    doc.save(raw)

    def read(checkout, fmt, data):
        assert checkout == tmp_path and fmt == "docx"
        assert "private header" not in Document(BytesIO(data)).sections[0].header.paragraphs[0].text
        result = SimpleNamespace(content="before ![figure](images/test.jpg) after")
        return result, "Docx2Parser", ()

    monkeypatch.setattr(_weknora_office_worker, "read_office", read)
    text = docreader._project(tmp_path, ".docx", raw.getvalue()).decode()
    assert text.split() == ["before", "after"]


@pytest.mark.parametrize("body", ["paragraph", "table", "empty", "deleted"])
def test_empty_docreader_output_is_not_proof_of_a_text_free_word(tmp_path, monkeypatch, body):
    from docx.oxml import OxmlElement

    doc = Document()
    doc.sections[0].header.paragraphs[0].text = "Header alone is not evidence"
    if body == "table":
        doc.add_table(rows=1, cols=1).cell(0, 0).text = "数据"
    elif body == "paragraph":
        doc.add_paragraph("2026")
    elif body == "deleted":
        p = doc.add_paragraph()
        old = OxmlElement("w:moveFrom")
        old.append(p.add_run("Moved text")._r)
        p._p.append(old)
    raw = BytesIO()
    doc.save(raw)
    monkeypatch.setattr(
        _weknora_office_worker,
        "read_office",
        lambda *_: (SimpleNamespace(content="![figure](images/test.jpg)"), "Docx2Parser", ()),
    )
    if body in {"table", "paragraph"}:
        with pytest.raises(ExtractError, match="parse"):
            docreader._project(tmp_path, ".docx", raw.getvalue())
    else:
        assert docreader._project(tmp_path, ".docx", raw.getvalue()) == b""


@pytest.fixture
def live_runtime():
    settings = get_settings()
    if not settings.pdf_revision_weknora_python and not settings.pdf_revision_weknora_source:
        pytest.skip("Requires local pinned DocReader source and interpreter")
    return require_runtime(settings)


async def test_private_pdf_same_as_upload_without_remote_ocr(live_runtime):
    original = mixed_pdf()
    export = WeKnoraBuiltin(*live_runtime)(original)
    pages = project_pages(export, source_sha256=export.source_sha256)
    text = await extract("mixed.pdf", original, source_sync=True)
    assert "[Page 1]" in text and "[Page 3]" in text
    assert "[Page 2]" not in text and "images/" not in text
    assert all(part in text for p in pages for part in p.parts if isinstance(part, str))
    assert "GRID-REF-5281" in text and "RETENTION-KEY-6304" in text


async def test_private_word_same_as_upload(live_runtime):
    doc = Document()
    doc.add_paragraph("First paragraph")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "Searchable middle"
    doc.add_paragraph("Last paragraph")
    doc.sections[0].header.paragraphs[0].text = "Header only"
    raw = BytesIO()
    doc.save(raw)
    original = raw.getvalue()
    prepared, _ = word_without_headers_and_footers(original)
    reference = run_worker(prepared, "docx", *live_runtime)
    text = await extract("draft.docx", original, source_sync=True)
    assert reference["parser"] == "Docx2Parser"
    assert reference["commit"] == _weknora_worker.WEKNORA_COMMIT
    assert text == reference["content"].strip()
    assert "Header only" not in text
    assert (
        text.index("First paragraph")
        < text.index("Searchable middle")
        < text.index("Last paragraph")
    )


async def test_word_preview_preserves_table_and_anchors_block_once(live_runtime):
    from tools.catalogue_discovery import front_words

    doc = Document()
    doc.add_paragraph("Opening")
    table = doc.add_table(rows=2, cols=2)
    for row, values in zip(table.rows, [("Category", "Title"), ("Alpha", "Ledger")], strict=True):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    doc.add_paragraph("Closing")
    raw = BytesIO()
    doc.save(raw)
    preview = await extract("example.docx", raw.getvalue())
    assert preview.count("[Table 1]") == 1
    assert "\n[Table 1]\n| Category | Title |\n| --- | --- |\n| Alpha | Ledger |" in preview
    assert front_words(preview, {"opening", "ledger", "closing"}) == {
        "opening": ("Paragraph", 1),
        "ledger": ("Table", 1),
        "closing": ("Paragraph", 2),
    }


async def test_private_docreader_page_cap(live_runtime):
    writer = PdfWriter()
    for _ in range(201):
        writer.add_blank_page(100, 100)
    raw = BytesIO()
    writer.write(raw)
    with pytest.raises(ExtractError, match="long"):
        await extract("long.pdf", raw.getvalue(), source_sync=True)
