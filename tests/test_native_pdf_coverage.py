"""Regression coverage for native PDF page classification and preservation."""

import io
import json

import pytest
from PIL import Image
from pypdf import PdfWriter
from pypdf.errors import PdfReadError
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    EncodedStreamObject,
    NameObject,
    NumberObject,
)

from library.document_revisions.archive import RevisionArchive, sha256
from library.document_revisions.models import DocumentRef
from library.document_revisions.native import parse_native


def _jpeg() -> bytes:
    image = io.BytesIO()
    Image.new("RGB", (12, 8), "navy").save(image, "JPEG")
    return image.getvalue()


def _mixed_pdf() -> tuple[bytes, bytes]:
    writer = PdfWriter()
    name = NameObject
    font = writer._add_object(DictionaryObject({
        name("/Type"): name("/Font"),
        name("/Subtype"): name("/Type1"),
        name("/BaseFont"): name("/Helvetica"),
    }))
    jpeg = _jpeg()

    def add_page(*, text: str | None = None, image: bool = False, vector: bool = False):
        page = writer.add_blank_page(width=612, height=792)
        resources = DictionaryObject({name("/Font"): DictionaryObject({name("/F1"): font})})
        commands = []
        if text:
            commands.append(f"BT /F1 12 Tf 36 720 Td ({text}) Tj ET")
        if image:
            xobj = EncodedStreamObject()
            xobj._data = jpeg
            xobj.update({
                name("/Type"): name("/XObject"),
                name("/Subtype"): name("/Image"),
                name("/Width"): NumberObject(12),
                name("/Height"): NumberObject(8),
                name("/BitsPerComponent"): NumberObject(8),
                name("/ColorSpace"): name("/DeviceRGB"),
                name("/Filter"): name("/DCTDecode"),
            })
            resources[name("/XObject")] = DictionaryObject({name("/Im"): writer._add_object(xobj)})
            commands.append("q 120 0 0 80 36 600 cm /Im Do Q")
        if vector:
            commands.append("q 0 0 m 80 80 l S Q")
        if commands:
            stream = DecodedStreamObject()
            stream.set_data("\n".join(commands).encode("ascii"))
            page[name("/Contents")] = writer._add_object(stream)
            page[name("/Resources")] = resources

    add_page(text="FIRST-NATIVE-114", image=True)  # Mixed text and image.
    add_page(image=True)  # No text, with an embedded image that needs OCR.
    add_page(image=True)  # The text extractor will fail for this page in the test.
    blank = writer.add_blank_page(width=612, height=792)
    blank[name("/Resources")] = writer.pages[0]["/Resources"]  # Unpainted shared image.
    add_page(vector=True)  # Non-text content: blankness cannot be verified.
    add_page(text="LAST-NATIVE-992")

    output = io.BytesIO()
    writer.write(output)
    return output.getvalue(), jpeg


def test_native_pdf_coverage_distinguishes_text_images_blankness_and_failures(tmp_path, monkeypatch):
    data, jpeg = _mixed_pdf()
    document = DocumentRef(file_id="file", entry_id="entry", sha256=sha256(data))
    from library.document_revisions import native

    extract = native._extract_page_text
    call_count = 0

    def extract_with_page_failure(page):
        nonlocal call_count
        call_count += 1
        if call_count == 3:
            raise RuntimeError("synthetic page extraction failure")
        return extract(page)

    monkeypatch.setattr(native, "_extract_page_text", extract_with_page_failure)
    parsed = parse_native(data, document=document, filename="mixed.pdf", format="pdf")
    coverage = parsed.coverage
    assert coverage is not None
    assert coverage.total == 6
    assert [page.page for page in coverage.pages] == [1, 2, 3, 4, 5, 6]
    assert coverage.processed == 2
    assert coverage.failed == (2, 3, 4, 5)
    assert coverage.partial == (1, 6)
    assert coverage.image_count == 1

    page1, page2, page3, page4, page5, page6 = coverage.pages
    assert page1.engine == "text_layer" and page1.status == "partial"
    assert "native_layout_not_verified" in page1.warnings
    assert "image_preserved_not_transcribed" in page1.warnings
    assert "scan_evidence_requires_ocr" not in page1.warnings

    assert page2.engine == "none" and page2.status == "failed"
    assert "scan_evidence_requires_ocr" in page2.warnings
    assert "image_preserved_not_transcribed" in page2.warnings
    assert "blankness_unverified" not in page2.warnings

    assert page3.status == "failed"
    assert "native_text_extraction_failed" in page3.warnings
    assert "no_reliable_native_text" in page3.warnings
    assert "scan_evidence_requires_ocr" in page3.warnings

    assert page4.status == "failed" and "blank_page_verified" in page4.warnings
    assert "scan_evidence_requires_ocr" not in page4.warnings
    assert page5.status == "failed" and "blankness_unverified" in page5.warnings
    assert page6.status == "partial" and "native_layout_not_verified" in page6.warnings

    archive = RevisionArchive(tmp_path)
    ref = parsed.publish(archive)
    revision = archive.read(ref, allowed={ref})
    assert revision.content.count("FIRST-NATIVE-114") == 1
    assert revision.content.count("LAST-NATIVE-992") == 1
    image_rows = [row for row in revision.source_map if row.kind == "image"]
    assert [row.locator.page for row in image_rows] == [1, 2, 3]
    asset, = revision.manifest.assets
    assert archive.read_asset(ref, asset.asset_id, allowed={ref}) == jpeg
    assert revision.manifest.coverage.pages == coverage.pages
    expected_digest = sha256(json.dumps(["pdf", "native-archive-v3", "no-ocr"]).encode())
    assert revision.manifest.parser.config_digest == expected_digest


def test_native_pdf_rejects_a_completely_broken_container_at_file_scope():
    data = b"not a PDF container"
    document = DocumentRef(file_id="file", entry_id="entry", sha256=sha256(data))
    with pytest.raises(PdfReadError):
        parse_native(data, document=document, filename="broken.pdf", format="pdf")
