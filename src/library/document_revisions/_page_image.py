"""Render a physical page in its own PDFium process (PDFium is not thread-safe)."""
import io
import sys
from pathlib import Path

import pypdfium2 as pdfium


def main():
    source = Path(sys.argv[2]) if len(sys.argv) > 2 else sys.stdin.buffer.read()
    with pdfium.PdfDocument(source) as doc:
        n = int(sys.argv[1])
        if not 1 <= n <= len(doc):
            raise ValueError("no such physical page")
        page = doc[n - 1]
        try:
            bitmap = page.render(scale=1400 / max(page.get_size()))
            try:
                image = bitmap.to_pil().convert("RGB")
                out = io.BytesIO()
                image.save(out, "JPEG", quality=88)
                sys.stdout.buffer.write(out.getvalue())
            finally:
                bitmap.close()
        finally:
            page.close()


if __name__ == "__main__":
    main()
