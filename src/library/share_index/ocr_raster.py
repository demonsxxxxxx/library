"""Select visible regions inside the protected reader. Never export an original."""

from __future__ import annotations

import base64
from contextlib import closing
from io import BytesIO
import json
import math

from library.document_revisions._weknora_worker import MAX_PDF_PAGES, PdfPageLimit
from library.document_revisions.encrypted_input import reject_encrypted_input
from .extract import ExtractError
from .ocr_relay import MAX_RASTER


def _candidate(image):
    # Only skip a blank raster or continuous-tone image with no text-like rows.
    gray = image.convert("L")
    gray.thumbnail((640, 800))
    hist = gray.histogram()
    if sum(hist[:235]) == 0:
        return "blank" if min(gray.getextrema()) >= 250 else "review"
    if sum(hist[202:]) > gray.width * gray.height * 0.33:
        return "layout"
    data = gray.tobytes()
    width = gray.width
    for y in range(0, gray.height - 5, 3):
        row = data[y * width : (y + 1) * width]
        if sum(abs(a - b) > 65 for a, b in zip(row, row[1:])) >= 14:
            return "layout"
    return "photo"


def _select(page, has_text):
    import pypdfium2.raw as raw
    from PIL import Image

    width, height = page.get_size()
    if min(width, height) <= 0 or not math.isfinite(width + height):
        raise ExtractError("parse")
    boxes = [obj.get_bounds() for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE])]
    if has_text and not boxes:
        return "native", None
    scale = min(2.4, 2400 / max(width, height))
    with closing(page.render(scale=scale, grayscale=True, draw_annots=True)) as bitmap:
        image = bitmap.to_pil()
        if has_text:
            conv = bitmap.get_posconv(page)
            # Mask non-image regions, retaining relative positions on a mixed page.
            mask = Image.new("L", image.size, 255)
            selected = False
            for x, y, r, b in boxes:
                a, t = conv.to_bitmap(x, y)
                c, u = conv.to_bitmap(r, b)
                left, top, right, bottom = (
                    max(0, min(a, c)),
                    max(0, min(t, u)),
                    min(image.width, max(a, c)),
                    min(image.height, max(t, u)),
                )
                if right - left < 80 or bottom - top < 32:
                    continue
                rect = (left, top, right, bottom)
                part = image.crop(rect)
                if _candidate(part) == "layout":
                    mask.paste(part, rect)
                    selected = True
            if not selected:
                return "native", None
            image = mask
        else:
            kind = _candidate(image)
            if kind != "layout":
                return kind, None
        out = BytesIO()
        image.save(out, "JPEG", quality=90)
        if out.tell() > MAX_RASTER:
            raise ExtractError("limit", reason="raster")
        return "mixed" if has_text else "scan", base64.b64encode(out.getvalue()).decode("ascii")


def render(data, start, native):
    import pypdfium2 as pdfium

    reject_encrypted_input(data, "pdf")
    with pdfium.PdfDocument(data) as pdf:
        if len(pdf) > MAX_PDF_PAGES:
            raise PdfPageLimit("Page count")
        if not 1 <= start <= len(pdf) or any(not 1 <= n <= len(pdf) for n in native):
            raise ExtractError("parse")
        records = []
        sent = 0
        for n in range(start, len(pdf) + 1):
            with closing(pdf[n - 1]) as page:
                kind, jpeg = _select(page, n in native)
            records.append([n, kind, jpeg])
            sent += int(jpeg is not None)
            if sent == 4 or len(records) == 32:
                break
        return json.dumps([len(pdf), records]).encode("ascii")
