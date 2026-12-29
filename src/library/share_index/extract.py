"""Start the sole private WeKnora reader. Never pass an original path or API environment."""

from __future__ import annotations

import asyncio
import os
import signal
from pathlib import Path, PurePosixPath

from library.share_index.connector import MAX_FILE_BYTES, SUPPORTED_SUFFIXES

MAX_TEXT_BYTES = 512 * 1024
# A protected queue document may contain several independently bounded
# pages or Word lines. Preview, local sync and the OCR wire keep their caps.
MAX_BODY_BYTES = 4 * MAX_TEXT_BYTES
# v0.9.3 changes table and source projection. Never label R4 text as an R5 extraction.
DOCREADER_REVISION = 5
# Reading a published transcript and reusing an extraction have different contracts.
# v2/v3 predate the private DocReader page map and are not eligible.
PUBLISHED_READERS = (4, DOCREADER_REVISION)
LIMIT_EXITS = {3: "memory", 8: "package", 9: "output", 10: "raster", 11: "input"}


class ExtractError(Exception):
    def __init__(self, code: str, *, reason: str | None = None) -> None:
        self.code = code
        self.reason = reason
        super().__init__(code)


def check_child_exit(code: int) -> None:
    # A hard CPU limit can also produce SIGKILL. Do not diagnose OOM from -9.
    if code < 0:
        if -code == getattr(signal, "SIGXCPU", None):
            reason = "cpu"
        elif -code == getattr(signal, "SIGKILL", None):
            reason = "killed"
        else:
            reason = "signal"
        raise ExtractError("limit", reason=reason)
    if code in LIMIT_EXITS:
        raise ExtractError("limit", reason=LIMIT_EXITS[code])
    if code:
        raise ExtractError("parse")


def _runtime_paths(settings):
    python = Path(settings.pdf_revision_weknora_python)
    checkout = Path(settings.pdf_revision_weknora_source)
    if not (
        python.is_absolute()
        and python.is_file()
        and checkout.is_absolute()
        and (checkout / "docreader" / "parser").is_dir()
    ):
        raise ValueError("Private catalogue requires the configured WeKnora runtime")
    return python, checkout


def require_runtime(settings):
    """Read the real files as the service user before any grant or catalogue work."""
    from library.document_revisions._weknora_office_worker import _EXCEL, _MARKDOWN, _WORD
    from library.document_revisions._weknora_worker import _BLOBS, verified_source

    python, checkout = _runtime_paths(settings)
    for name, expected in (_BLOBS | _EXCEL | _MARKDOWN | _WORD).items():
        verified_source(checkout, name, expected)
    return python, checkout


async def extract(
    path: str,
    body: bytes,
    *,
    isolated_memory: bool = False,
    source_sync: bool = False,
    repair_only: bool = False,
    pdf_profile: bool = False,
    recovery: bool = False,
    raster: tuple[int, list[int]] | None = None,
) -> str:
    """One bounded child per original. Only presentation and skip policy vary by caller."""
    from library.config import get_settings
    from library.document_revisions.weknora import PARSER_ENV

    suffix = PurePosixPath(path).suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise ExtractError("parse")
    if len(body) > MAX_FILE_BYTES:
        raise ExtractError("limit", reason="input")
    if repair_only and (not source_sync or suffix != ".docx"):
        raise ExtractError("not_applicable")
    if pdf_profile and (not source_sync or suffix != ".pdf"):
        raise ExtractError("not_applicable")
    python, checkout = _runtime_paths(get_settings())
    args = [
        str(python),
        "-I",
        "-B",
        str(Path(__file__).with_name("docreader.py")),
        suffix,
        str(checkout),
    ]
    if isolated_memory:
        args.append("--isolated-memory")
    if not source_sync:
        args.append("--preview")
    if repair_only:
        args.append("--repair-only")
    if pdf_profile:
        args.append("--pdf-profile")
    if raster is not None:
        import json

        if not source_sync or suffix != ".pdf" or pdf_profile or repair_only:
            raise ExtractError("not_applicable")
        args.extend(["--raster", json.dumps(raster)])
    if recovery:
        if not source_sync or not isolated_memory:
            raise ValueError("Recovery requires the protected catalogue worker")
        args.append("--recovery")
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env | PARSER_ENV | {"OPENBLAS_NUM_THREADS": "1"},
        )
    except OSError as exc:
        raise RuntimeError("Private DocReader runtime unavailable") from exc
    try:
        async with asyncio.timeout(55 if recovery else 25):
            text, _ = await proc.communicate(body)
    except TimeoutError:
        raise ExtractError("limit", reason="timeout") from None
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
    if proc.returncode == 7:
        raise RuntimeError("Private DocReader runtime unavailable")
    if proc.returncode == 4:
        raise ExtractError("encrypted" if source_sync else "parse")
    if proc.returncode == 5:
        raise ExtractError("long" if source_sync else "limit")
    check_child_exit(proc.returncode)
    large = isolated_memory and source_sync and not (repair_only or pdf_profile)
    cap = MAX_BODY_BYTES if large else MAX_TEXT_BYTES
    if len(text) > (24 * 1024**2 if raster is not None else cap):
        raise ExtractError("limit", reason="raster" if raster is not None else "output")
    return text.decode("utf-8")
