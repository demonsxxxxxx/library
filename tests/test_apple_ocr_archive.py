"""Apple Vision OCR archive identity, locator, and read projections."""
from pathlib import Path
from uuid import uuid4

import pytest

from library.document_revisions.archive import RevisionArchive, sha256
from library.document_revisions.layout import Layout, LayoutPage
from library.document_revisions.models import (
    Coverage, DocumentCoverage, DocumentRef, DocxInput, Manifest, PageCoverage, ParserStamp, PdfInput,
    PdfLocator, SourceMapRow, SourceVersion,
)
from library.pipelines.pdf import PdfPipeline


TEXT = "Apple OCR page text"
SOURCE = b"synthetic PDF source"


def _publish_pdf(tmp_path, *, backend="apple-vision", engine="apple_vision", kind="ocr",
                status="partial", bbox=None, layout=None, parser="library-native"):
    document = DocumentRef(file_id="file", entry_id="entry", sha256=sha256(SOURCE))
    revision_id = uuid4()
    locator = PdfLocator(page=1, bbox=bbox)
    row = SourceMapRow(
        source_map_id="map-1", revision_id=revision_id, kind=kind,
        content_start=0, content_end=len(TEXT), locator=locator,
    )
    content = TEXT.encode()
    source_map = (row.archive_json() + "\n").encode()
    is_partial = status == "partial"
    page = PageCoverage(
        page=1, engine=engine, status=status,
        warnings=("apple_vision_needs_review",) if is_partial else (),
    )
    coverage = Coverage(
        total=1, processed=1, failed=(), partial=(1,) if is_partial else (), image_count=0, pages=(page,),
    )
    layout_bytes = layout.model_dump_json().encode() if layout is not None else None
    manifest = Manifest(
        revision_id=revision_id, file_id=document.file_id, entry_id=document.entry_id,
        source_version=SourceVersion(sha256=document.sha256, size_bytes=len(SOURCE)),
        input=PdfInput(filename="synthetic.pdf"),
        parser=ParserStamp(
            name=parser, route="ocr", version="fixture", config_digest="0" * 64, ocr_backend=backend,
        ),
        coverage=coverage, status="partial" if is_partial else "parsed", assets=(),
        content_sha256=sha256(content), source_map_sha256=sha256(source_map),
        layout_sha256=sha256(layout_bytes) if layout_bytes is not None else None,
    )
    archive = RevisionArchive(tmp_path)
    archive._publish(manifest, content, source_map, {}, layout_bytes)
    return archive, manifest.ref


def test_apple_ocr_archives_page_level_evidence(tmp_path):
    archive, ref = _publish_pdf(tmp_path)
    revision = archive.read(ref, allowed={ref})

    assert revision.manifest.parser.ocr_backend == "apple-vision"
    assert revision.manifest.coverage.pages[0].engine == "apple_vision"
    hit, = revision.find_literal("Apple OCR").hits
    assert hit.locator == PdfLocator(page=1)
    assert hit.quote == "Apple OCR"

    preview = archive.read_pdf_page(ref, 1, allowed={ref})
    assert preview["coverage"]["engine"] == "apple_vision"
    assert preview["segments"] == [{"page": 1, "kind": "ocr", "asset_ids": [], "text": TEXT}]

    pipeline = object.__new__(PdfPipeline)
    read = pipeline._slice_revision_text(None, revision, {"page_start": 1}, [], None)
    assert read.extras["ocr_pages"] == [1]
    assert read.extras["ocr_backend"] == "apple-vision"
    assert TEXT in read.text

@pytest.mark.parametrize(
    "overrides",
    [
        {"backend": "paddle-layout-v1"},
        {"engine": "paddle_ocr"},
        {"parser": "weknora-docreader-builtin"},
        {"kind": "native"},
        {"status": "parsed"},
        {"bbox": (0.1, 0.1, 0.9, 0.9)},
    ],
    ids=["wrong-backend", "wrong-engine", "wrong-parser", "wrong-row-kind", "not-review-partial", "paddle-style-bbox"],
)
def test_apple_ocr_rejects_backend_engine_row_and_layout_mismatches(tmp_path, overrides):
    with pytest.raises(ValueError):
        _publish_pdf(tmp_path, **overrides)


def test_apple_ocr_rejects_paddle_layout_provenance(tmp_path):
    layout = Layout(
        source_sha256=sha256(SOURCE), versions={"ocr_backend": "paddle-layout-v1"},
        complete=False, warning="paddle_ocr_selected_pages_only", pages=[LayoutPage(page=1, regions=[])],
    )
    with pytest.raises(ValueError, match="layout provenance"):
        _publish_pdf(tmp_path, layout=layout)


def test_apple_vision_backend_is_not_valid_for_office_archives(tmp_path):
    document_sha = sha256(b"office source")
    revision_id = uuid4()
    manifest = Manifest(
        revision_id=revision_id, file_id="file", entry_id="entry",
        source_version=SourceVersion(sha256=document_sha, size_bytes=13),
        input=DocxInput(filename="synthetic.docx"),
        parser=ParserStamp(
            name="weknora-office-builtin", route="text", version="fixture",
            config_digest="0" * 64, ocr_backend="apple-vision",
        ),
        coverage=DocumentCoverage(
            processed=0, failed=(1,), warnings=("no_mapped_body_content",), image_count=0,
        ),
        status="failed", assets=(), content_sha256=sha256(b""),
        source_map_sha256=sha256(b""),
    )
    archive = RevisionArchive(Path(tmp_path))
    with pytest.raises(ValueError, match="only supported for PDF"):
        archive._publish(manifest, b"", b"", {})
