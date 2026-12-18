"""Offline, bounded text extraction. The worker accepts originals only via stdin."""
from __future__ import annotations

import asyncio
import io
import json
import os
import runpy
import sys
import zipfile
from pathlib import Path, PurePosixPath

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_TEXT_BYTES = 512 * 1024
PARSER_REVISION = 2
# Only source_sync DOCX recovery changed. Neither shared PDF nor Share Search
# fingerprints should invalidate successful text for a header-image repair.
SOURCE_WORD_REVISION = 3
SUPPORTED_SUFFIXES = frozenset({".docx", ".pdf"})


class ExtractError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _limits() -> None:
    if sys.platform.startswith("linux"):
        import resource

        for kind, upper in (
            (resource.RLIMIT_CORE, 0),
            (resource.RLIMIT_AS, 512 * 1024 * 1024),
            (resource.RLIMIT_CPU, 18),
            (resource.RLIMIT_FSIZE, 0),
        ):
            _, hard = resource.getrlimit(kind)
            limit = upper if hard == resource.RLIM_INFINITY else min(upper, hard)
            resource.setrlimit(kind, (limit, limit))


def _pdf_profile(reader) -> bytes:
    """Bounded page map; no original text, image pixels or OCR leave the child."""
    helper = Path(__file__).resolve().parents[1] / 'document_revisions' / 'pdf_blank.py'
    blank_structure = runpy.run_path(str(helper))['_blank_structure']
    pages = []
    for page in reader.pages:
        try:
            if (page.extract_text() or '').replace('\x00', '').strip():
                pages.append('text')
                continue
            blank, needs_render = blank_structure(page)
            if blank and not needs_render:
                pages.append('blank')
                continue
            # A resource alone does not prove that a page drew an image.
            content = page.get_contents()
            resources = page.get('/Resources', {})
            if hasattr(resources, 'get_object'):
                resources = resources.get_object()
            objects = resources.get('/XObject', {})
            if hasattr(objects, 'get_object'):
                objects = objects.get_object()
            image = content is not None and any(
                op == b'INLINE IMAGE' or (op == b'Do' and args and args[0] in objects
                and objects[args[0]].get_object().get('/Subtype') == '/Image')
                for args, op in content.operations
            )
            pages.append('image' if image else 'review')
        except MemoryError:
            raise
        except Exception:
            pages.append('error')
    if not pages:
        raise ExtractError('parse')
    return json.dumps(pages).encode('ascii')


def _extract(body: bytes, suffix: str, *, source_sync: bool = False, repair_only: bool = False,
             pdf_profile: bool = False) -> bytes:
    if pdf_profile and (not source_sync or suffix != '.pdf'):
        raise ExtractError('not_applicable')
    if repair_only and (not source_sync or suffix != ".docx"):
        raise ExtractError("not_applicable")
    if len(body) > MAX_FILE_BYTES:
        raise ExtractError("limit")
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(body))
        if reader.is_encrypted:
            raise ExtractError("encrypted" if source_sync else "parse")
        if source_sync and len(reader.pages) > 200:
            raise ExtractError("long")
        if len(reader.pages) > 500:
            raise ExtractError("limit")
        if pdf_profile:
            return _pdf_profile(reader)

        def pdf_chunks():
            pending_warnings: list[tuple[str, str]] = []
            has_text = False
            has_page_error = False
            for n, page in enumerate(reader.pages, 1):
                anchor = f"[Page {n}]"
                warning = "[Warning: no extractable text]"
                try:
                    text = (page.extract_text() or "").replace("\x00", "").strip()
                except (MemoryError, ExtractError):
                    raise
                except Exception:  # noqa: BLE001 — isolate a malformed page without logging its content.
                    has_page_error = True
                    warning = "[Warning: text extraction failed]"
                    text = ""
                if text:
                    if not has_text:
                        has_text = True
                        yield from pending_warnings
                        pending_warnings.clear()
                    yield anchor, text
                elif has_text:
                    yield anchor, warning
                else:
                    pending_warnings.append((anchor, warning))

            # Preserve the former parse failure if no text was salvaged and
            # any page raised. Empty/scanned PDFs still produce no text, so
            # the indexer keeps its skip behavior.
            if not has_text and has_page_error:
                raise ExtractError("parse")

        chunks = pdf_chunks()
    elif suffix == ".docx":
        from docx import Document
        from docx.table import Table

        if source_sync:
            # The child runs with -I. Use only the adjacent, packaged readers.
            helpers = Path(__file__).resolve().parents[1] / "document_revisions"
            guard = runpy.run_path(str(helpers / "encrypted_input.py"))
            try:
                guard["reject_encrypted_input"](body, "docx")
            except guard["EncryptedDocument"]:
                raise ExtractError("encrypted") from None
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            members = archive.infolist()
            if len(members) > 2048 or sum(member.file_size for member in members) > 48 * 1024 * 1024:
                raise ExtractError("limit")
        if not repair_only:
            try:
                doc = Document(io.BytesIO(body))
            except KeyError as exc:
                if not source_sync or exc.args != ("There is no item named 'word/NULL' in the archive",):
                    raise
                repair_only = True
        if repair_only:
            # Historical failures only record 'parse'. Check that the relationship
            # really is a missing side image before processing the body.
            repair = runpy.run_path(str(helpers / "word_body.py"))
            copy, repaired = repair["word_without_headers_and_footers"](body, repair_only=True)
            if not repaired:
                raise ExtractError("not_applicable")
            doc = Document(io.BytesIO(copy))

        def docx_blocks():
            for n, block in enumerate(doc.iter_inner_content(), 1):
                if isinstance(block, Table):
                    rows = (" | ".join(cell.text for cell in row.cells) for row in block.rows)
                    yield f"[Table {n}]", "\n".join(rows)
                else:
                    yield f"[Paragraph {n}]", block.text

        chunks = docx_blocks()
    else:
        raise ExtractError("parse")
    out = bytearray()
    for anchor, text in chunks:
        cleaned = text.replace("\x00", "").strip()
        if cleaned:
            out.extend(f"{anchor}\n{cleaned}\n\n".encode("utf-8"))
            if len(out) > MAX_TEXT_BYTES:
                raise ExtractError("limit")
    return bytes(out).rstrip()


async def extract(
    path: str, body: bytes, *, isolated_memory: bool = False, source_sync: bool = False,
    repair_only: bool = False, pdf_profile: bool = False,
) -> str:
    suffix = PurePosixPath(path).suffix.lower()
    if len(body) > MAX_FILE_BYTES:
        raise ExtractError("limit")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-B", __file__, suffix,
        *(["--isolated-memory"] if isolated_memory else []),
        *(["--source-sync"] if source_sync else []),
        *(["--repair-only"] if repair_only else []),
        *(["--pdf-profile"] if pdf_profile else []),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ},
    )
    try:
        async with asyncio.timeout(25):
            text, _ = await proc.communicate(body)
    except TimeoutError:
        raise ExtractError("limit") from None
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            # Drain closed subprocess transports, including when the run was cancelled.
            await proc.communicate()
    if repair_only and proc.returncode == 6:
        raise ExtractError("not_applicable")
    if source_sync and proc.returncode in (4, 5):
        raise ExtractError("encrypted" if proc.returncode == 4 else "long")
    if proc.returncode != 0:
        raise ExtractError("limit" if proc.returncode == 3 or proc.returncode < 0 else "parse")
    if len(text) > MAX_TEXT_BYTES:
        raise ExtractError("limit")
    return text.decode("utf-8")


def _main() -> int:
    try:
        if "--isolated-memory" in sys.argv[2:]:
            # The worker runs under -I; import only the adjacent, packaged helper.
            runpy.run_path(str(Path(__file__).with_name("memory.py")))["protect_process"]()
        _limits()
        body = sys.stdin.buffer.read(MAX_FILE_BYTES + 1)
        if "--source-sync" in sys.argv[2:]:
            sys.stdout.buffer.write(_extract(body, sys.argv[1], source_sync=True,
                                             repair_only="--repair-only" in sys.argv[2:],
                                             pdf_profile="--pdf-profile" in sys.argv[2:]))
        else:
            sys.stdout.buffer.write(_extract(body, sys.argv[1]))
    except ExtractError as exc:
        return {"limit": 3, "encrypted": 4, "long": 5, "not_applicable": 6}.get(exc.code, 2)
    except MemoryError:
        return 3
    except Exception:  # noqa: BLE001 — do not log file content or parser exceptions.
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
