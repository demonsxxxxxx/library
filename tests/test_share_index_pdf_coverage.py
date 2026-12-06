from __future__ import annotations

import io

import pytest
from docx import Document
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from library.share_index.extract import PARSER_REVISION, ExtractError, extract


def _add_text_page(writer: PdfWriter, text: str) -> None:
    page = writer.add_blank_page(200, 200)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    content = DecodedStreamObject()
    content.set_data(f"BT /F1 12 Tf 10 10 Td ({text}) Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)


def _add_broken_page(writer: PdfWriter) -> None:
    page = writer.add_blank_page(200, 200)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    # BI requires no operands. This malformed content stream makes pypdf's
    # page-level extractor raise while leaving the generated PDF readable.
    content = DecodedStreamObject()
    content.set_data(b"1 BI")
    page[NameObject("/Contents")] = writer._add_object(content)


def _pdf_bytes(writer: PdfWriter) -> bytes:
    target = io.BytesIO()
    writer.write(target)
    return target.getvalue()


async def test_mixed_pdf_keeps_text_and_reports_each_page_gap():
    writer = PdfWriter()
    _add_text_page(writer, "first page searchable text")
    _add_broken_page(writer)
    writer.add_blank_page(200, 200)
    _add_text_page(writer, "last page searchable text")

    text = await extract("mixed.pdf", _pdf_bytes(writer))

    assert isinstance(text, str)
    assert PARSER_REVISION == 2
    assert "[Page 1]\nfirst page searchable text" in text
    assert "[Page 2]\n[Warning: text extraction failed]" in text
    assert "[Page 3]\n[Warning: no extractable text]" in text
    assert "[Page 4]\nlast page searchable text" in text
    assert text.index("[Page 2]") < text.index("[Page 3]") < text.index("[Page 4]")


async def test_pdf_with_no_extractable_text_still_returns_empty_string():
    writer = PdfWriter()
    writer.add_blank_page(200, 200)
    writer.add_blank_page(200, 200)

    assert await extract("blank.pdf", _pdf_bytes(writer)) == ""


async def test_pdf_with_only_page_extraction_failures_keeps_parse_error():
    writer = PdfWriter()
    _add_broken_page(writer)

    with pytest.raises(ExtractError, match="parse"):
        await extract("broken-page.pdf", _pdf_bytes(writer))


async def test_legacy_docx_extraction_is_unchanged():
    document = Document()
    document.add_paragraph("Legacy DOCX text")
    target = io.BytesIO()
    document.save(target)

    assert await extract("legacy.docx", target.getvalue()) == "[Paragraph 1]\nLegacy DOCX text"
