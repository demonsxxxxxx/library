"""Tests for the bounded, local native parser pilot."""
import io
import json
import sys

import pytest
from docx import Document
from pypdf import PdfWriter

from library.document_revisions.archive import RevisionArchive, sha256
from library.document_revisions.models import RevisionRef
from library.document_revisions.parse_sample import main, run_sample


def _word_bytes() -> bytes:
    document = Document()
    document.add_paragraph("pilot paragraph")
    document.add_table(rows=1, cols=1).cell(0, 0).text = "pilot table"
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def _blank_pdf_bytes() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def test_sample_records_corrupt_docx_and_reads_back_good_revision(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    good_bytes = _word_bytes()
    (source / "good.docx").write_bytes(good_bytes)
    (source / "broken.docx").write_bytes(b"not a docx archive")
    try:
        (source / "link.docx").symlink_to(source / "good.docx")
    except OSError:
        pytest.skip("symbolic links are unavailable")

    output = tmp_path / "derived"
    report = run_sample(source, output, per_format=3, seed=20261206)
    saved = json.loads((output / "report.json").read_text(encoding="utf-8"))

    assert report == saved
    assert report["sampling"]["seed"] == 20261206
    assert report["sampling"]["formats"]["docx"]["candidate_count"] == 2
    assert report["sampling"]["formats"]["docx"]["selected_count"] == 2
    assert [item["relative_path"] for item in report["results"]] == ["broken.docx", "good.docx"]
    broken, good = report["results"]
    assert (broken["result"], broken["reason"], broken["read_back"]) == (
        "failed", "native_parse_error", False,
    )
    assert good["result"] == "parsed"
    assert good["source_sha256"] == sha256(good_bytes)
    assert good["read_back"] is True
    assert good["coverage"]["units"] == "document"
    assert good["mapped_locations"] == {
        "units": "paragraph_or_table",
        "paragraph_ordinals": [1],
        "table_ordinals": [1],
    }
    assert str(source) not in (output / "report.json").read_text(encoding="utf-8")

    ref = RevisionRef.model_validate_json(json.dumps(good["revision_ref"]))
    revision = RevisionArchive(output).read(ref, allowed={ref})
    assert revision.content.find("pilot paragraph") >= 0
    assert revision.content.find("pilot table") >= 0
    assert good["archive_relative_path"] == f"document-revisions/{ref.revision_id}"


def test_pdf_coverage_uses_archived_page_numbers_and_sampling_is_repeatable(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    pdf = _blank_pdf_bytes()
    for name in ("page10.pdf", "page2.pdf", "page1.pdf", "page3.pdf", "page4.pdf"):
        (source / name).write_bytes(pdf)

    first = run_sample(source, tmp_path / "derived-one", per_format=2, seed=17)
    second = run_sample(source, tmp_path / "derived-two", per_format=2, seed=17)
    assert first["pdf_ocr_backend"] == ("apple-vision" if sys.platform == "darwin" else None)

    assert first["sampling"]["formats"]["pdf"]["candidate_count"] == 5
    assert first["sampling"]["formats"]["pdf"]["seed"] == second["sampling"]["formats"]["pdf"]["seed"]
    assert [item["relative_path"] for item in first["results"]] == [
        item["relative_path"] for item in second["results"]
    ]
    assert len(first["results"]) == 2
    for item in first["results"]:
        assert item["coverage"]["units"] == "page"
        assert item["coverage"]["total"] == 1
        assert item["coverage"]["pages"][0]["page"] == 1
        assert item["mapped_locations"] == {"units": "page", "pages": [{"page": 1, "source_map_rows": 0}]}
        assert item["read_back"] is True


def test_cli_can_disable_pdf_ocr(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "sample.pdf").write_bytes(_blank_pdf_bytes())
    output = tmp_path / "result"
    assert main([str(source), "--output", str(output), "--no-pdf-ocr"]) == 0
    report = json.loads((output / "report.json").read_text())
    assert report["pdf_ocr_backend"] is None
    assert report["results"][0]["coverage"]["pages"][0]["engine"] == "none"


@pytest.mark.parametrize("output_kind", ["inside", "existing"])
def test_output_must_be_separate_and_new(tmp_path, output_kind):
    source = tmp_path / "source"
    source.mkdir()
    if output_kind == "inside":
        output = source / "derived"
    else:
        output = tmp_path / "existing"
        output.mkdir()

    with pytest.raises((ValueError, FileExistsError)):
        run_sample(source, output)
