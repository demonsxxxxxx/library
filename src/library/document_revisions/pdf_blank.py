"""Conservative blank-page proof from the original PDF, not an empty OCR result."""

from collections.abc import Sequence
from io import BytesIO
from typing import TYPE_CHECKING

from pypdf import PdfReader
from pypdf.generic import DictionaryObject, TextStringObject

if TYPE_CHECKING:
    from .weknora import WPage


BLANK_PAGE = "blank_page_verified"

# Text positioning and color changes do not draw anything on their own.
_NON_PAINTING = frozenset({
    b"BT", b"ET", b"Tm", b"Td", b"TD", b"T*", b"Tc", b"Tw", b"Tz", b"TL",
    b"Ts", b"q", b"Q", b"cm", b"g", b"G", b"rg", b"RG", b"k", b"K", b"gs",
})


def _blank_structure(page) -> tuple[bool, bool]:
    """Return (blank candidate, needs raster verification for space glyphs)."""
    if page.get("/Annots"):
        return False, False
    contents = page.get_contents()
    if contents is None or not contents.operations:
        return True, False

    resources = page.get("/Resources", DictionaryObject()).get_object()
    fonts = resources.get("/Font", DictionaryObject()).get_object()
    space_font = False
    has_glyphs = False
    for operands, operator in contents.operations:
        if operator in _NON_PAINTING:
            if operator == b"Q":
                space_font = False  # A restored font is unknown until the next Tf.
            continue
        if operator == b"Tf" and len(operands) == 2:
            font = fonts.get_object()[operands[0]]
            space_font = font.get("/Subtype") == "/Type1" and font.get("/Encoding") == "/WinAnsiEncoding"
            continue
        if operator == b"Tj" and len(operands) == 1 and space_font:
            operand = operands[0]
            if isinstance(operand, TextStringObject) and not operand.original_bytes.strip(b" "):
                has_glyphs |= bool(operand)
                continue
        # Images, filled paths, clipping text, unsupported fonts and unknown
        # instructions are not blank-page evidence, even when no text was read.
        return False, False
    return not page.extract_text().strip(), has_glyphs


def verified_blank_pages(pdf: bytes, pages: Sequence["WPage"]) -> frozenset[int]:
    candidates = [p.number for p in pages if not p.has_native_text and not any(
        not isinstance(part, str) or part.strip() for part in p.parts
    )]
    if not candidates:
        return frozenset()
    try:
        source = PdfReader(BytesIO(pdf))
        if len(source.pages) != len(pages):
            return frozenset()
    except Exception:  # Unreadable structures are not positive blank evidence.
        return frozenset()
    verified = set()
    whitespace = []
    for number in candidates:
        try:
            blank, needs_render = _blank_structure(source.pages[number - 1])
            if blank:
                if needs_render:
                    whitespace.append(number)
                else:
                    verified.add(number)
        except Exception:  # Keep the usual OCR/failure path for this page.
            continue
    if whitespace:
        # A custom embedded font can paint even a glyph mapped to a space.
        # Reuse the application's PDFium lock, and bound each render's size.
        from library.pipelines.pdf import _pdfium_document

        try:
            with _pdfium_document(pdf) as document:
                for number in whitespace:
                    page = document[number - 1]
                    try:
                        bitmap = page.render(scale=min(2.0, 1400 / max(page.get_size())), grayscale=True)
                        try:
                            with bitmap.to_pil() as image:
                                if image.getextrema() == (255, 255):
                                    verified.add(number)
                        finally:
                            bitmap.close()
                    finally:
                        page.close()
        except Exception:  # A renderer failure cannot prove the remaining pages blank.
            pass
    return frozenset(verified)
