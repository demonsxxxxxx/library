"""One local raster in, bounded page evidence out. No HTTP route or caller-supplied destination."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from .connector import FRAME, peer_uid

SOCKET = "/run/library-ocr/layout.sock"
OCR_CONCURRENCY = 2
MAX_RASTER = 4 * 1024**2
MAX_REPLY = 512 * 1024


def _peer(writer):
    if peer_uid(writer.get_extra_info("socket")) != os.geteuid():
        raise PermissionError("Wrong relay peer")


async def _receive(reader, limit):
    (size,) = FRAME.unpack(await reader.readexactly(FRAME.size))
    if not 0 < size <= limit:
        raise ValueError("Invalid private frame")
    return await reader.readexactly(size)


async def recognize(jpeg):
    async with asyncio.timeout(110):
        reader, writer = await asyncio.open_unix_connection(SOCKET)
        try:
            _peer(writer)
            writer.write(FRAME.pack(len(jpeg)) + jpeg)
            await writer.drain()
            reply = json.loads(await _receive(reader, MAX_REPLY))
            if reply.get("error"):
                raise OSError("Layout recognition unavailable")
            return reply
        finally:
            writer.close()


def _project(report):
    from library.document_revisions.paddle_ocr import reuse_layout_without_markdown

    if not report.layout or "paddle_ocr_layout_missing_or_invalid" in report.warnings:
        return {"error": True}
    layout = report.layout
    text = "" if layout.is_figure_only() else report.text
    incomplete = False
    if not text and not layout.is_figure_only():
        text, incomplete = reuse_layout_without_markdown(report)
    return dict(
        text=text,
        table=any(r.kind == "table" for r in layout.regions),
        caption=any(r.is_caption() for r in layout.regions),
        figure=layout.is_figure_only(),
        review=incomplete or "paddle_ocr_table_grid_needs_review" in report.warnings,
    )


@asynccontextmanager
async def private_ocr_socket(settings):
    if os.getenv("LIBRARY_PRIVATE_OCR_RELAY") != "1":
        yield
        return
    import ctypes
    import httpx
    import stat
    from library.document_revisions.paddle_ocr import _request

    endpoint = os.environ.get("PDF_REVISION_PADDLE_OCR_ENDPOINT", "")
    url = urlsplit(endpoint)
    path = Path(SOCKET)
    directory = path.parent.stat()
    if (
        not settings.pdf_revision_paddle_ocr_enabled
        or not endpoint
        or endpoint != settings.pdf_revision_paddle_ocr_endpoint
        or url.scheme not in {"http", "https"}
        or url.username is not None
        or not ip_address(url.hostname).is_private
        or url.path != "/layout-parsing"
        or directory.st_uid != os.geteuid()
        or directory.st_mode & 0o077
    ):
        raise RuntimeError("Expected private OCR destination and dedicated socket directory")
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:
        raise RuntimeError("Cannot disable process dumps")
    if path.exists() and not stat.S_ISSOCK(path.lstat().st_mode):
        raise RuntimeError("Unexpected relay path")
    gate = asyncio.BoundedSemaphore(OCR_CONCURRENCY)
    in_flight = peak = 0
    async with httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=httpx.Timeout(90, connect=5)
    ) as client:

        async def transfer(reader, writer):
            nonlocal in_flight, peak
            try:
                _peer(writer)
                async with asyncio.timeout(105), gate:
                    data = await _receive(reader, MAX_RASTER)
                    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
                        return
                    in_flight += 1
                    try:
                        if in_flight > peak:
                            peak = in_flight
                            logging.getLogger(__name__).info("Private OCR peak in flight: %d", peak)
                        result = await _request(
                            client, data, (1,), endpoint=endpoint, private_raster=True
                        )
                    finally:
                        in_flight -= 1
                    blob = json.dumps(_project(result[1]), ensure_ascii=False).encode()
                    if len(blob) <= MAX_REPLY:
                        writer.write(FRAME.pack(len(blob)) + blob)
                        await writer.drain()
            except (ValueError, OSError, asyncio.IncompleteReadError):
                return
            finally:
                writer.close()

        server = await asyncio.start_unix_server(transfer, path=SOCKET, backlog=2)
        path.chmod(0o600)
        async with server:
            yield
