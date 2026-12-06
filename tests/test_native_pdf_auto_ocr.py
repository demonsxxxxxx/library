"""Automatic local OCR fallback for native PDF revisions."""

import io

from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    EncodedStreamObject,
    NameObject,
    NumberObject,
)

from library.document_revisions.archive import RevisionArchive, sha256
from library.document_revisions.local_pdf_ocr import PageOcrError
from library.document_revisions.models import DocumentRef
from library.document_revisions.native import parse_native


def _jpeg() -> bytes:
    image = io.BytesIO()
    Image.new("RGB", (12, 8), "navy").save(image, "JPEG")
    return image.getvalue()


def _pdf(*, start_text: str | None = "FIRST-NATIVE-114", end_text: str | None = "LAST-NATIVE-992",
         scan_pages: int = 2, blank: bool = True) -> tuple[bytes, bytes]:
    writer = PdfWriter()
    name = NameObject
    font = writer._add_object(DictionaryObject({
        name("/Type"): name("/Font"),
        name("/Subtype"): name("/Type1"),
        name("/BaseFont"): name("/Helvetica"),
    }))
    jpeg = _jpeg()

    def add_page(*, text: str | None = None, image: bool = False):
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
        if commands:
            stream = DecodedStreamObject()
            stream.set_data("\n".join(commands).encode("ascii"))
            page[name("/Contents")] = writer._add_object(stream)
            page[name("/Resources")] = resources
        return page

    first = add_page(text=start_text, image=bool(start_text)) if start_text else None
    for _ in range(scan_pages):
        add_page(image=True)
    if blank:
        empty = writer.add_blank_page(width=612, height=792)
        if first is not None:
            empty[name("/Resources")] = first[name("/Resources")]
    if end_text:
        add_page(text=end_text)

    output = io.BytesIO()
    writer.write(output)
    return output.getvalue(), jpeg


def _document(data: bytes) -> DocumentRef:
    return DocumentRef(file_id="file", entry_id="entry", sha256=sha256(data))


def test_native_pdf_auto_ocr_mixed_pages_archive_and_reread(tmp_path, monkeypatch):
    data, jpeg = _pdf()
    from library.document_revisions import local_pdf_ocr, native

    extract = native._extract_page_text
    page_number = 0

    def hide_last_native_page(page):
        nonlocal page_number
        page_number += 1
        # Exercise the fallback's second check returning a native text layer.
        return "" if page_number == 5 else extract(page)

    calls = []

    def read_page(_data, page):
        calls.append(page)
        if page == 2:
            return "ocr", "SCANNED-KEY-234"
        if page == 3:
            raise PageOcrError("backend_unavailable")
        if page == 5:
            return "native", "LAST-NATIVE-992"
        raise AssertionError(f"unexpected OCR request for page {page}")

    monkeypatch.setattr(native, "_extract_page_text", hide_last_native_page)
    monkeypatch.setattr(local_pdf_ocr, "read_page", read_page)
    monkeypatch.setattr(local_pdf_ocr, "backend_version", lambda: "test-v1")
    parsed = parse_native(data, document=_document(data), filename="mixed.pdf", format="pdf", pdf_ocr=True)

    assert calls == [2, 3, 5]
    coverage = parsed.coverage
    assert coverage is not None
    assert coverage.total == 5
    assert coverage.processed == 3
    assert coverage.failed == (3, 4)
    assert coverage.partial == (1, 2, 5)
    assert [page.engine for page in coverage.pages] == [
        "text_layer", "apple_vision", "none", "none", "text_layer",
    ]
    assert "apple_vision_ocr_needs_review" in coverage.pages[1].warnings
    assert "apple_vision_ocr_failed_backend_unavailable" in coverage.pages[2].warnings
    assert "blank_page_verified" in coverage.pages[3].warnings

    archive = RevisionArchive(tmp_path)
    ref = parsed.publish(archive)
    revision = archive.read(ref, allowed={ref})
    assert revision.content.count("FIRST-NATIVE-114") == 1
    assert revision.content.count("SCANNED-KEY-234") == 1
    assert revision.content.count("LAST-NATIVE-992") == 1
    assert "local PDF page OCR failed" not in revision.content
    ocr_rows = [row for row in revision.source_map if row.kind == "ocr"]
    assert len(ocr_rows) == 1 and ocr_rows[0].locator.page == 2
    image_rows = [row for row in revision.source_map if row.kind == "image"]
    assert [row.locator.page for row in image_rows] == [1, 2, 3]
    asset, = revision.manifest.assets
    assert archive.read_asset(ref, asset.asset_id, allowed={ref}) == jpeg
    assert revision.manifest.coverage == coverage
    assert revision.manifest.parser.route == "mixed"
    assert revision.manifest.parser.ocr_backend == "apple-vision"
    assert revision.manifest.parser.version.endswith("/test-v1")

    native_only = parse_native(data, document=_document(data), filename="mixed.pdf", format="pdf")
    native_ref = native_only.publish(RevisionArchive(tmp_path / "native-only"))
    native_stamp = RevisionArchive(tmp_path / "native-only").read_manifest(native_ref, allowed={native_ref}).parser
    assert native_stamp.route == "text"
    assert native_stamp.ocr_backend is None
    assert native_stamp.config_digest != revision.manifest.parser.config_digest

    calls.clear()
    born_digital, _ = _pdf(start_text="BORN-DIGITAL-441", end_text="BORN-DIGITAL-442", scan_pages=0, blank=False)
    enabled_native = parse_native(
        born_digital, document=_document(born_digital), filename="digital.pdf", format="pdf", pdf_ocr=True,
    )
    assert calls == []
    assert enabled_native.parser_stamp is not None
    assert enabled_native.parser_stamp.route == "text"
    assert enabled_native.parser_stamp.ocr_backend == "apple-vision"


def test_native_pdf_auto_ocr_empty_result_keeps_failure_and_continues(monkeypatch):
    data, _ = _pdf(start_text=None, end_text=None, scan_pages=3, blank=False)
    from library.document_revisions import local_pdf_ocr

    calls = []

    def read_page(_data, page):
        calls.append(page)
        if page == 1:
            return "ocr", "  "
        if page == 2:
            return "ocr", "kb-asset://untrusted"
        return "ocr", "SECOND-SCAN-667"

    monkeypatch.setattr(local_pdf_ocr, "read_page", read_page)
    parsed = parse_native(data, document=_document(data), filename="scans.pdf", format="pdf", pdf_ocr=True)

    assert calls == [1, 2, 3]
    coverage = parsed.coverage
    assert coverage is not None
    assert coverage.failed == (1, 2)
    assert coverage.partial == (3,)
    assert coverage.pages[0].engine == "none"
    assert "apple_vision_ocr_empty_result" in coverage.pages[0].warnings
    assert coverage.pages[1].engine == "none"
    assert "apple_vision_ocr_invalid_output" in coverage.pages[1].warnings
    assert "SECOND-SCAN-667" in "\n".join(parsed.fragments)
    assert "kb-asset://untrusted" not in "\n".join(parsed.fragments)
    assert parsed.parser_stamp is not None and parsed.parser_stamp.route == "ocr"


def test_native_extraction_exception_gets_independent_text_check(monkeypatch):
    data, _ = _pdf(start_text=None, end_text=None, scan_pages=2, blank=False)
    from library.document_revisions import local_pdf_ocr, native

    extract = native._extract_page_text
    page_number = 0
    calls = []

    def fail_first_page(page):
        nonlocal page_number
        page_number += 1
        if page_number == 1:
            raise RuntimeError("native extraction failure must not be archived")
        return extract(page)

    def read_page(_data, page):
        calls.append(page)
        if page == 1:
            return "native", "RECOVERED-LAYER"
        return "ocr", f"SCAN-{page}-TEXT"

    monkeypatch.setattr(native, "_extract_page_text", fail_first_page)
    monkeypatch.setattr(local_pdf_ocr, "read_page", read_page)
    parsed = parse_native(data, document=_document(data), filename="scans.pdf", format="pdf", pdf_ocr=True)

    coverage = parsed.coverage
    assert coverage is not None
    assert coverage.pages[0].engine == "text_layer"
    assert "native_text_extraction_failed" in coverage.pages[0].warnings
    assert "apple_vision_ocr_failed" not in " ".join(coverage.pages[0].warnings)
    assert calls == [1, 2]
    content = "\n".join(parsed.fragments)
    assert "SCAN-2-TEXT" in content
    assert "RECOVERED-LAYER" in content
    assert "native extraction failure" not in content
