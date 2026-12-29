"""Pinned upstream module loader, private child guard and PDF reader."""

import hashlib
import json
import os
import sys
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from types import ModuleType

# WeKnora v0.9.3, offline subset only. Refresh both worker manifests together.
WEKNORA_COMMIT = "4818e29f8a7dd6d33402181e4eb7441a6691270f"
MAX_PDF_BYTES = 16 * 1024 * 1024
MAX_PDF_PAGES = 200
# Git blob IDs at WEKNORA_COMMIT. This workspace can be a source archive, not a clone.
# In order of imports. Do not execute the upstream eager parser package initializer.
_BLOBS = {
    "docreader.config": "22294c21bf5f58f3523b69d6daad3f01a04befdb",
    "docreader.models.document": "a165e1c77373cce253c5e8cb2bd95fb2eb17ff00",
    "docreader.parser.base_parser": "b868c1e747ca03034db6dc1bfa616c61ff649b63",
    "docreader.parser.concurrency": "fc66ca67a2fd883a601232aab5c252ed28f2d3a9",
    "docreader.parser.source_locator": "5b341099ee0c79185251eb35bc25e740ae9615f6",
    "docreader.parser.stream": "7524d6bd3469e3ef74ef420ed7e8d8c61c52514e",
    "docreader.parser.pdf_parser": "b89e830886f1f647904f37da9da2188361051e89",
}


@contextmanager
def private_scratch_policy():
    # v0.9.3 uses gettempdir() to build a prefix on import. Point it at a
    # regular file in the single-use child: it cannot be a writable directory.
    import tempfile

    previous = tempfile.tempdir
    try:
        tempfile.tempdir = str(Path(__file__).resolve())
        yield
    finally:
        tempfile.tempdir = previous


def _private_only(event, args):
    # The upload workflow may use scratch files. A share reader may not.
    if event.startswith("socket.") or event in {
        "subprocess.Popen", "os.system", "os.fork", "os.posix_spawn",
        "os.mkdir", "os.remove", "os.rename", "os.rmdir",
    }:
        raise PermissionError("Private reader is offline")
    if event == "open" and args[2] & (
        os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    ):
        raise PermissionError("Private reader cannot write files")


class DocReaderSourceError(ValueError):
    """The installed reader is not the pinned runtime; do not charge this to a file."""


def verified_source(checkout: Path, name: str, expected: str) -> bytes:
    path = checkout.joinpath(*name.split(".")).with_suffix(".py")
    try:
        data = path.read_bytes().replace(b"\r\n", b"\n")
    except OSError as exc:
        raise DocReaderSourceError("pinned docreader source unavailable") from exc
    header = f"blob {len(data)}\0".encode("ascii")
    if hashlib.sha1(header + data, usedforsecurity=False).hexdigest() != expected:
        raise DocReaderSourceError(f"docreader source does not match pinned commit: {name}")
    return data


def _load_modules(checkout: Path, blobs):
    for name in ("docreader", "docreader.models", "docreader.parser", "docreader.utils"):
        package = ModuleType(name)
        package.__path__ = []  # Only the verified child modules are importable.
        sys.modules[name] = package
    for name, expected in blobs.items():
        path = checkout.joinpath(*name.split(".")).with_suffix(".py")
        data = verified_source(checkout, name, expected)
        module = ModuleType(name)
        module.__file__ = str(path)
        module.__package__ = name.rpartition(".")[0]
        sys.modules[name] = module
        exec(compile(data, str(path), "exec"), module.__dict__)


def _load_builtin(checkout: Path):
    _load_modules(checkout, _BLOBS)
    return sys.modules["docreader.parser.pdf_parser"].PDFParser


class PdfPageLimit(ValueError):
    """A long original requires a separately authorized sharding policy."""


def read_pdf(checkout: Path, original: bytes, *, page_limit: int = MAX_PDF_PAGES,
             text_only: bool = False) -> dict:
    """Run inside the isolated parser process, never the API interpreter."""
    import pypdfium2 as pdfium

    if not original or len(original) > MAX_PDF_BYTES:
        raise ValueError("PDF exceeds local revision slice size limit")
    # Treat any nonblank native layer as reason not to send the whole page. W's
    # image-area heuristic may classify an image-heavy page with text as a scan.
    with pdfium.PdfDocument(original) as pdf:
        if len(pdf) > page_limit:
            raise PdfPageLimit("PDF exceeds local revision slice page limit")
        if not len(pdf):
            raise ValueError("PDF contains no pages")
        has_native_text = []
        for page in pdf:
            try:
                text_page = page.get_textpage()
                try:
                    has_native_text.append(bool(text_page.get_text_bounded().strip()))
                finally:
                    text_page.close()
            finally:
                page.close()
    parser = _load_builtin(checkout)(file_name="source.pdf", pdf_force_scanned=False)
    if text_only:
        # Same metadata pass as WeKnora's parse_stream, without creating its
        # temporary PDF or rendering JPEGs that a private index cannot store.
        engine = sys.modules["docreader.parser.pdf_parser"]
        with engine._PDFIUM_LOCK:
            document, _ = parser._route_locked(original, include_scanned_images=False)
    else:
        document = parser.parse(original)
    return {
        "source_sha256": hashlib.sha256(original).hexdigest(),
        "parser_commit": WEKNORA_COMMIT,
        "runtime_versions": {name: version(name) for name in ("pypdfium2", "Pillow", "pydantic")},
        "has_native_text": has_native_text,
        "document": document.model_dump(exclude={"chunks"}),
    }


if __name__ == "__main__":
    result = read_pdf(Path(sys.argv[1]), sys.stdin.buffer.read(MAX_PDF_BYTES + 1))
    sys.stdout.buffer.write(json.dumps(result).encode("ascii"))
