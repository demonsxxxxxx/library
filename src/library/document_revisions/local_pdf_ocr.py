"""Run one offline Apple Vision OCR request for a physical PDF page.

PDFium is confined to a short-lived child process because its native library is
not safe to call from several application threads at once. The child receives
the original PDF over stdin and never writes it or its rendered page to disk.
"""

from __future__ import annotations

import importlib.metadata
import json
import platform
import subprocess
import sys
from pathlib import Path

BACKEND = "apple-vision"

MAX_PDF_BYTES = 16 * 1024 * 1024
MAX_OUTPUT_CHARS = 120_000
WORKER_TIMEOUT_SECONDS = 45

_ERROR_CODES = frozenset({
    "backend_unavailable",
    "backend_failed",
    "input_too_large",
    "invalid_page",
    "invalid_pdf",
    "output_too_large",
    "page_out_of_range",
    "page_too_large",
    "timeout",
    "too_many_pages",
})


class PageOcrError(RuntimeError):
    """A local PDF page could not be read by the configured backend."""

    def __init__(self, code: str):
        if code not in _ERROR_CODES:
            code = "backend_failed"
        self.code = code
        super().__init__(f"local PDF page OCR failed ({code})")


def backend_version() -> str:
    """Return a stable parser-stamp string for the runtime and OCR settings."""

    os_version = platform.mac_ver()[0] if sys.platform == "darwin" else "unavailable"
    packages = (
        "pyobjc-core",
        "pyobjc-framework-Cocoa",
        "pyobjc-framework-Vision",
        "pypdfium2",
        "Pillow",
    )
    versions = []
    for package in packages:
        try:
            value = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            value = "unavailable"
        versions.append(f"{package}={value}")
    runtime = ";".join(versions)
    return (
        f"{BACKEND}/v1;macOS={os_version};{runtime};"
        "languages=zh-Hans,zh-Hant,en-US;level=accurate;correction=off;"
        "render=max-3200px,max-12mp"
    )


def read_page(pdf: bytes, page: int) -> tuple[str, str]:
    """Read one one-based physical page, preferring its native text layer.

    Returns ``("native", text)`` when PDFium finds nonblank embedded text.
    Only raster-only pages reach Apple Vision, where the result is returned as
    ``("ocr", text)``. PDF and rendered image data remain in process memory.
    """

    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        raise PageOcrError("invalid_page")
    if not isinstance(pdf, bytes) or not pdf:
        raise PageOcrError("invalid_pdf")
    if len(pdf) > MAX_PDF_BYTES:
        raise PageOcrError("input_too_large")
    if sys.platform != "darwin":
        raise PageOcrError("backend_unavailable")

    try:
        worker = Path(__file__).with_name("_local_pdf_ocr_worker.py").resolve()
        process = subprocess.run(
            [sys.executable, "-I", "-B", str(worker), str(page)],
            input=pdf,
            capture_output=True,
            timeout=WORKER_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise PageOcrError("timeout") from exc
    except OSError as exc:
        raise PageOcrError("backend_failed") from exc
    except Exception as exc:
        raise PageOcrError("backend_failed") from exc

    if process.returncode != 0:
        raise PageOcrError("backend_failed")
    try:
        response = json.loads(process.stdout)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise PageOcrError("backend_failed") from exc
    if not isinstance(response, dict):
        raise PageOcrError("backend_failed")
    if "error" in response:
        code = response.get("error")
        raise PageOcrError(code if isinstance(code, str) else "backend_failed")

    kind = response.get("kind")
    text = response.get("text")
    if kind not in ("native", "ocr") or not isinstance(text, str):
        raise PageOcrError("backend_failed")
    if len(text) > MAX_OUTPUT_CHARS:
        raise PageOcrError("output_too_large")
    return kind, text
