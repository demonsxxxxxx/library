"""Private, text-only projection of the upload pipeline's pinned WeKnora readers."""

from __future__ import annotations

import errno
import io
import json
import sys
from hashlib import sha256
from itertools import groupby
from pathlib import Path
from zipfile import ZipFile

if __name__ == "__main__":
    # -I excludes the application package. Add the trusted package root only.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from library.document_revisions._weknora_worker import (
    MAX_PDF_PAGES,
    DocReaderSourceError,
    PdfPageLimit,
    _private_only,
    private_scratch_policy,
)
from library.document_revisions.encrypted_input import EncryptedDocument, reject_encrypted_input
from library.share_index.connector import MAX_FILE_BYTES, SUPPORTED_SUFFIXES
from library.share_index.extract import LIMIT_EXITS, MAX_BODY_BYTES, MAX_TEXT_BYTES, ExtractError


def _limits(*, recovery=False) -> None:
    if sys.platform.startswith("linux"):
        import resource

        for kind, upper in (
            (resource.RLIMIT_CORE, 0),
            (resource.RLIMIT_AS, (1024 if recovery else 512) * 1024 * 1024),
            (resource.RLIMIT_CPU, 40 if recovery else 18),
            (resource.RLIMIT_FSIZE, 0),
        ):
            _, hard = resource.getrlimit(kind)
            limit = upper if hard == resource.RLIM_INFINITY else min(upper, hard)
            resource.setrlimit(kind, (limit, limit))


def _missing_page_kind(original):
    """Inspect drawing operations only for pages without a DocReader transcript."""
    from pypdf.generic import ContentStream

    from library.document_revisions.pdf_blank import _blank_structure

    try:
        # Inspect drawing operators before testing blankness. Decoding strings
        # in a hidden scan overlay as Unicode can raise inside pypdf 5.0.1.
        content = (ContentStream(original.raw_get("/Contents"), original.pdf, forced_encoding="bytes")
                   if "/Contents" in original else None)
        resources = original.get("/Resources", {})
        if hasattr(resources, "get_object"):
            resources = resources.get_object()
        objects = resources.get("/XObject", {})
        if hasattr(objects, "get_object"):
            objects = objects.get_object()
        if content is not None and any(
            op == b"INLINE IMAGE"
            or (
                op == b"Do"
                and args
                and args[0] in objects
                and objects[args[0]].get_object().get("/Subtype") == "/Image"
            )
            for args, op in content.operations
        ):
            return "image"
        blank, needs_render = _blank_structure(original)
        if blank and not needs_render:
            return "blank"
        return "review"
    except MemoryError:
        raise
    except Exception:
        return "error"


def _scan_transcripts(data, pages):
    """Use the pinned glyph filter on scans with an otherwise discarded native layer."""
    from contextlib import closing
    from statistics import median

    import pypdfium2 as pdfium
    import pypdfium2.raw as raw
    from library.document_revisions.weknora import WImage, usable_page_text

    selected = [p.number for p in pages if p.has_native_text
                and any(isinstance(part, WImage) and part.scanned for part in p.parts)
                and not any(isinstance(part, str) and usable_page_text(part) for part in p.parts)]
    if not selected:
        return {}
    engine = sys.modules["docreader.parser.pdf_parser"]
    recovered = {}
    with engine._PDFIUM_LOCK, pdfium.PdfDocument(data) as pdf:
        for number in selected:
            with closing(pdf[number - 1]) as page, closing(page.get_textpage()) as layer:
                # _extract_layout_text can fall back to unfiltered plain text.
                # Call the verified primitives directly so an error fails closed.
                chars, width, filtered = engine._page_chars(layer, page, raw, return_filter_info=True)
                # On full scans an invisible OCR overlay can leave isolated
                # punctuation and a handful of glyphs. Do not promote that
                # residue to a transcript or block a subsequent OCR request.
                if not chars or filtered:
                    continue
                heights = [c['y1'] - c['y0'] for c in chars if c['y1'] > c['y0']]
                layout = engine._chars_to_layout_markdown(chars, median(heights) if heights else 1.0, width)
                text = engine._postprocess_pdf_text(layout).strip()
                if usable_page_text(text) and text != str(number):
                    recovered[number] = text
    return recovered


def _pdf_chunks(checkout, data, *, preview, pdf_profile):
    """DocReader owns the transcript; inspect the original only for untranscribed pages."""
    from library.document_revisions._weknora_worker import read_pdf
    from library.document_revisions.weknora import WExport, project_pages
    from library.document_revisions.encrypted_input import read_unencrypted_pdf
    from pypdf.errors import PdfReadError

    try:
        original = read_unencrypted_pdf(data)
    except PdfReadError:
        original = None  # Allow DocReader to read PDFs with a damaged xref.
    # The manual text index has always allowed up to 500 physical pages.
    page_limit = 500 if preview else MAX_PDF_PAGES
    export = read_pdf(checkout, data, page_limit=page_limit, text_only=True)
    result = WExport.model_validate(export)
    pages = project_pages(result, source_sha256=sha256(data).hexdigest(), page_limit=page_limit)
    recovered = _scan_transcripts(data, pages)
    kinds = []
    pending = []
    for page in pages:
        text = recovered.get(page.number) or "\n".join(part for part in page.parts if isinstance(part, str)).strip()
        if text:
            kinds.append("text")
            if not pdf_profile:
                yield from pending
                pending.clear()
                yield f"[Page {page.number}]\n{text}"
            continue
        kind = "review"
        if original is not None:
            try:
                if len(original.pages) == len(pages):
                    kind = _missing_page_kind(original.pages[page.number - 1])
            except (IndexError, KeyError, PdfReadError):
                kind = "error"
        kinds.append(kind)
        if preview:
            message = "text extraction failed" if kind == "error" else "no extractable text"
            pending.append(f"[Page {page.number}]\n[Warning: {message}]")
    if pdf_profile:
        yield json.dumps(kinds)
    elif "text" in kinds:
        yield from pending
    elif "error" in kinds:
        raise ExtractError("parse")


def _word_preview(prepared, markdown):
    """Only label ranges for which the original OOXML verifies a location."""
    from library.document_revisions.anydoc import fields, map_md
    from library.document_revisions.anydoc_source import Original

    source = Original(
        "docx",
        prepared,
        locate_textboxes=True,
        word_image_locations=True,
        word_table_grids=True,
        word_stories=True,
    )

    class Preview:
        def __init__(self):
            self.rows = []
            self.offset = 0

        def add(self, text, loc):
            self.rows.append((self.offset, loc))
            self.offset += len(text)

    output = Preview()
    map_md(output, markdown, source)
    # The mapper emits cell-sized ranges. Insert a single anchor *before* a
    # contiguous table, including when its first verified cell is on a later row.
    blocks = []
    offset = cursor = 0
    for table, lines in groupby(markdown.splitlines(keepends=True), key=lambda s: bool(fields(s))):
        if table:
            block = "".join(lines)
            numbers = set()
            offset += len(block)
            while cursor < len(output.rows) and output.rows[cursor][0] < offset:
                loc = output.rows[cursor][1]
                if loc.table:
                    numbers.add(loc.table)
                cursor += 1
            if len(numbers) == 1:
                blocks.append(f"[Table {numbers.pop()}]\n")
            blocks.append(block)
        else:
            for line in lines:
                start, loc = output.rows[cursor]
                if start == offset and loc.paragraph:
                    blocks.append(f"[Paragraph {loc.paragraph}]\n")
                blocks.append(line)
                offset += len(line)
                cursor += 1
    return "".join(blocks)


def _has_word_body_text(prepared: bytes) -> bool:
    """Check for live text if DocReader returned nothing. Never index XML as a fallback."""
    from docx.oxml.ns import qn
    from lxml import etree

    text = qn("w:t")
    deleted = {qn("w:del"), qn("w:moveFrom")}
    with ZipFile(io.BytesIO(prepared)) as archive, archive.open("word/document.xml") as part:
        for _, node in etree.iterparse(
            part, events=("end",), resolve_entities=False, no_network=True
        ):
            if node.tag == text and node.text and any(c.isalnum() for c in node.text):
                if not any(parent.tag in deleted for parent in node.iterancestors()):
                    return True
            node.clear()
    return False


def _word_text(checkout, data, *, preview, repair_only):
    from library.document_revisions._weknora_office_worker import check_package, read_office
    from library.document_revisions.weknora_word_images import _image_links
    from library.document_revisions.word_body import word_without_headers_and_footers

    with ZipFile(io.BytesIO(data)) as archive:
        members = archive.infolist()
        if len(members) > 2048 or sum(m.file_size for m in members) > 48 * 1024**2:
            raise ExtractError("limit", reason="package")
    check_package(data, "docx")
    prepared, repaired = word_without_headers_and_footers(data, repair_only=repair_only)
    if repair_only and not repaired:
        raise ExtractError("not_applicable")
    if preview and repaired:
        # Manual text mode has never replaced a damaged source with a repair.
        raise ExtractError("parse")
    document, _, _ = read_office(checkout, "docx", prepared)
    text = document.content
    if "\x00" in text or "kb-asset://" in text.lower():
        raise ExtractError("parse")
    start = 0
    fragments = []
    for left, right, _ in _image_links(text):
        fragments.append(text[start:left])
        start = right
    fragments.append(text[start:])
    markdown = "".join(fragments).strip()
    # Upstream FirstParser can return an empty Document after all conversions
    # fail. Only a genuinely text-free original may seed a reusable no_text hit.
    if not markdown and _has_word_body_text(prepared):
        raise ExtractError("parse")
    return _word_preview(prepared, markdown) if preview and markdown else markdown


def _project(checkout, suffix, data, *, preview=False, repair_only=False, pdf_profile=False,
             protected_body=False):
    if suffix not in SUPPORTED_SUFFIXES:
        raise ExtractError("parse")
    if len(data) > MAX_FILE_BYTES:
        raise ExtractError("limit", reason="input")
    if suffix == ".pdf":
        chunks = _pdf_chunks(checkout, data, preview=preview, pdf_profile=pdf_profile)
    else:
        reject_encrypted_input(data, "docx")
        chunks = (_word_text(checkout, data, preview=preview, repair_only=repair_only),)
    segmented = protected_body and not (preview or repair_only or pdf_profile)
    cap = MAX_BODY_BYTES if segmented else MAX_TEXT_BYTES
    output = bytearray()
    for part in chunks:
        if part.strip():
            if output:
                output.extend(b"\n\n")
            if len(part) > cap - len(output):
                raise ExtractError("limit", reason="output")
            # A PDF part is a physical page. Keep Word paragraphs and table
            # rows intact and retain the exact Markdown (including newlines).
            pieces = io.StringIO(part, newline="") if segmented and suffix == ".docx" else (part,)
            for piece in pieces:
                encoded = piece.encode("utf-8")
                if len(encoded) > MAX_TEXT_BYTES or len(output) + len(encoded) > cap:
                    raise ExtractError("limit", reason="output")
                output.extend(encoded)
    return bytes(output).strip()


def _import_exhausted_memory(error: ImportError) -> bool:
    """NumPy can wrap a loader error in installation advice. Follow the cause,
    not that message: a missing package must still stop the batch.
    """
    current: BaseException | None = error
    seen = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, MemoryError):
            return True
        if isinstance(current, OSError) and current.errno == errno.ENOMEM:
            return True
        if isinstance(current, ImportError) and str(current).rstrip().endswith(
            ": failed to map segment from shared object"
        ):
            return True
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return False


def _main():
    try:
        if "--isolated-memory" in sys.argv[3:]:
            from library.share_index.memory import protect_process

            protect_process()
        if "--recovery" in sys.argv[3:]:
            if "--isolated-memory" not in sys.argv[3:] or "--preview" in sys.argv[3:]:
                return 7
            _limits(recovery=True)
        else:
            _limits()
        sys.addaudithook(_private_only)
    except (ImportError, OSError, ValueError):
        return 7
    try:
        data = sys.stdin.buffer.read(MAX_FILE_BYTES + 1)
        if "--raster" in sys.argv[3:]:
            from library.share_index.ocr_raster import render

            if sys.argv[1] != ".pdf" or len(data) > MAX_FILE_BYTES:
                return 2
            start, native = json.loads(sys.argv[sys.argv.index("--raster") + 1])
            sys.stdout.buffer.write(render(data, start, set(native)))
            return 0
        sys.stdout.buffer.write(
            _project(
                Path(sys.argv[2]),
                sys.argv[1],
                data,
                preview="--preview" in sys.argv[3:],
                repair_only="--repair-only" in sys.argv[3:],
                pdf_profile="--pdf-profile" in sys.argv[3:],
                protected_body="--isolated-memory" in sys.argv[3:],
            )
        )
    except ImportError as exc:
        # A large OOXML tree can exhaust RLIMIT_AS before the first image
        # extension loads. This is a per-file limit, not a missing installation.
        if sys.platform.startswith("linux") and _import_exhausted_memory(exc):
            return 3
        return 7
    except DocReaderSourceError:
        return 7
    except EncryptedDocument:
        return 4
    except PdfPageLimit:
        return 5
    except MemoryError:
        return 3
    except ExtractError as exc:
        if exc.code == "limit":
            return next((n for n, reason in LIMIT_EXITS.items() if reason == exc.reason), 9)
        return 6 if exc.code == "not_applicable" else 2
    except Exception:
        # Do not pass original names, content or exception messages to the parent.
        return 2
    return 0


if __name__ == "__main__":
    with private_scratch_policy():
        raise SystemExit(_main())
