"""Offline integration coverage for the local one-page PDF OCR backend."""

from __future__ import annotations

import io
import sys

import pytest
import pypdfium2 as pdfium
from PIL import Image
from pypdf import PdfWriter

from library.document_revisions import local_pdf_ocr
from library.document_revisions._local_pdf_ocr_worker import MAX_RENDER_EDGE, _render_jpeg

from test_pdf_document_revision import mixed_pdf


def test_backend_version_identifies_configuration():
    assert local_pdf_ocr.BACKEND == "apple-vision"
    version = local_pdf_ocr.backend_version()
    assert version.startswith("apple-vision/v1;")
    assert "languages=zh-Hans,zh-Hant,en-US" in version


def test_invalid_page_uses_fixed_error_code():
    with pytest.raises(local_pdf_ocr.PageOcrError) as raised:
        local_pdf_ocr.read_page(b"private sentinel bytes", 0)
    assert raised.value.code == "invalid_page"
    assert "private sentinel bytes" not in str(raised.value)


def test_fractional_page_height_stays_inside_pdfium_render_limit():
    writer = PdfWriter()
    writer.add_blank_page(width=400, height=514.85)
    original = io.BytesIO()
    writer.write(original)
    with pdfium.PdfDocument(original.getvalue()) as pdf:
        page = pdf[0]
        try:
            with Image.open(io.BytesIO(_render_jpeg(page))) as image:
                assert MAX_RENDER_EDGE - 2 <= image.height <= MAX_RENDER_EDGE
        finally:
            page.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="Apple Vision is available only on macOS")
def test_reads_only_physical_scan_page_in_mixed_pdf():
    pdf = mixed_pdf()
    kind, text = local_pdf_ocr.read_page(pdf, 2)
    assert kind == "ocr"
    assert "8127" in text and "13" in text
    with pytest.raises(local_pdf_ocr.PageOcrError) as raised:
        local_pdf_ocr.read_page(pdf, 4)
    assert raised.value.code == "page_out_of_range"

    native_kind, native_text = local_pdf_ocr.read_page(pdf, 1)
    assert native_kind == "native"
    assert "LEFT-ORDER-7419" in native_text
