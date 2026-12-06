"""Offline, bounded text extraction. The worker accepts originals only via stdin."""
from __future__ import annotations

import asyncio
import io
import os
import runpy
import sys
import zipfile
from pathlib import Path, PurePosixPath

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_TEXT_BYTES = 512 * 1024
PARSER_REVISION = 2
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


def _extract(body: bytes, suffix: str) -> bytes:
    if len(body) > MAX_FILE_BYTES:
        raise ExtractError("limit")
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(body))
        if reader.is_encrypted:
            raise ExtractError("parse")
        if len(reader.pages) > 500:
            raise ExtractError("limit")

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

        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            members = archive.infolist()
            if len(members) > 2048 or sum(member.file_size for member in members) > 48 * 1024 * 1024:
                raise ExtractError("limit")
        doc = Document(io.BytesIO(body))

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


async def extract(path: str, body: bytes, *, isolated_memory: bool = False) -> str:
    suffix = PurePosixPath(path).suffix.lower()
    if len(body) > MAX_FILE_BYTES:
        raise ExtractError("limit")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-B", __file__, suffix,
        *(["--isolated-memory"] if isolated_memory else []),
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
    if proc.returncode != 0:
        raise ExtractError("limit" if proc.returncode == 3 or proc.returncode < 0 else "parse")
    if len(text) > MAX_TEXT_BYTES:
        raise ExtractError("limit")
    return text.decode("utf-8")


def _main() -> int:
    try:
        if sys.argv[2:] == ["--isolated-memory"]:
            # The worker runs under -I; import only the adjacent, packaged helper.
            runpy.run_path(str(Path(__file__).with_name("memory.py")))["protect_process"]()
        _limits()
        body = sys.stdin.buffer.read(MAX_FILE_BYTES + 1)
        sys.stdout.buffer.write(_extract(body, sys.argv[1]))
    except ExtractError as exc:
        return 3 if exc.code == "limit" else 2
    except MemoryError:
        return 3
    except Exception:  # noqa: BLE001 — do not log file content or parser exceptions.
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
