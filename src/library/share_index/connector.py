"""Bounded local IPC for the separately installed Linux SMB mount broker."""
from __future__ import annotations

import asyncio
import json
import socket
import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

VERSION = 1
CATALOGUE_VERSION = 2
MAX_HEADER = 16 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_SCAN_BYTES = 2 * 1024**3
MAX_ENTRIES = 5000
SUPPORTED_SUFFIXES = frozenset({".docx", ".pdf"})
HELD_MARKERS = ("历史", "备份", "作废", "旧稿", "旧版", "废弃", "样表", "待更新", "模板")
ERROR_CODES = frozenset({
    "authentication", "mount_denied", "unavailable", "limit", "source_changed", "source_read", "interrupted",
})
FRAME = struct.Struct("!I")
PEER = struct.Struct("=iII")
open_unix_connection = getattr(asyncio, "open_unix_connection", None)


class ConnectorError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code if code in ERROR_CODES else "unavailable"
        super().__init__(self.code)


@dataclass(frozen=True, slots=True)
class SourceFile:
    path: str
    body: bytes | None = field(repr=False)
    mtime_ns: int


def valid_path(path: str) -> bool:
    return bool(
        path and len(path) <= 2048 and "\\" not in path and ":" not in path
        and not any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in path)
        and all(part not in {"", ".", ".."} for part in path.split("/"))
    )


def is_sidecar(path: str) -> bool:
    """Keep AppleDouble metadata in listings, not in the document body queue."""
    return path.rpartition('/')[2].startswith('._')


@dataclass(frozen=True)
class BodyScope:
    """Operator-selected root and exact business folders, never supplied by HTTP."""

    root: str
    branches: tuple[str, ...]

    def __post_init__(self):
        if not valid_path(self.root) or not self.branches or any(
            not valid_path(name) or '/' in name for name in self.branches
        ):
            raise ValueError('Invalid project body scope')

    def accepts(self, path: str, size: int) -> bool:
        if not valid_path(path) or not path.startswith(self.root + '/') or not 0 < size <= MAX_FILE_BYTES:
            return False
        parts = path[len(self.root) + 1:].split('/')
        return (len(parts) >= 3 and parts[1] in self.branches
                and not parts[-1].startswith('~$') and not is_sidecar(path)
                and PurePosixPath(path).suffix.lower() in SUPPORTED_SUFFIXES
                and not any(x in path for x in HELD_MARKERS))


def encode_header(value: dict[str, Any]) -> bytes:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if not 0 < len(payload) <= MAX_HEADER:
        raise ConnectorError("limit")
    return FRAME.pack(len(payload)) + payload


def decode_header(payload: bytes) -> dict[str, Any]:
    try:
        value = json.loads(payload.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ConnectorError("source_read") from None
    if not isinstance(value, dict):
        raise ConnectorError("source_read")
    return value


def peer_uid(sock: socket.socket) -> int:
    """Linux SO_PEERCRED; never substitute caller-supplied identity."""
    _, uid, _ = PEER.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEER.size))
    return uid


class BrokerConnector:
    def __init__(self, socket_path: str, source_id: str, *, catalogue: bool = False) -> None:
        self._version = CATALOGUE_VERSION if catalogue else VERSION
        self._socket_path = socket_path
        self._source_id = source_id

    @asynccontextmanager
    async def connect(self, username: str, password: str) -> AsyncIterator[AsyncIterator[SourceFile] | CatalogueSession]:
        if open_unix_connection is None:
            raise ConnectorError("unavailable")
        writer = None
        try:
            try:
                async with asyncio.timeout(85):
                    reader, writer = await open_unix_connection(self._socket_path)
                    # The listener belongs to the host's root systemd instance.
                    # Check kernel peer identity before transmitting a password.
                    if peer_uid(writer.get_extra_info("socket")) != 0:
                        raise ConnectorError("unavailable")
                    writer.write(encode_header({
                        "type": "open", "version": self._version, "source_id": self._source_id,
                        "username": username, "password": password,
                    }))
                    del username, password
                    await writer.drain()
                    reply = await _read_header(reader, timeout=80)
                if reply != {"type": "ready", "version": self._version, "source_id": self._source_id}:
                    raise ConnectorError("unavailable")
            except (AttributeError, OSError, TimeoutError, ValueError):
                raise ConnectorError("unavailable") from None
            if self._version == CATALOGUE_VERSION:
                yield CatalogueSession(reader, writer)
            else:
                yield _files(reader)
        finally:
            if writer is not None:
                writer.transport.abort()


async def _read_exact(reader: asyncio.StreamReader, count: int, timeout: float = 60) -> bytes:
    try:
        async with asyncio.timeout(timeout):
            return await reader.readexactly(count)
    except (asyncio.IncompleteReadError, OSError, TimeoutError):
        raise ConnectorError("unavailable") from None


async def _read_header(reader: asyncio.StreamReader, timeout: float = 60) -> dict[str, Any]:
    size, = FRAME.unpack(await _read_exact(reader, FRAME.size, timeout))
    if not 0 < size <= MAX_HEADER:
        raise ConnectorError("source_read")
    head = decode_header(await _read_exact(reader, size))
    if head.get("type") == "error":
        code = head.get("code")
        raise ConnectorError(code if isinstance(code, str) else "unavailable")
    return head


async def _files(reader: asyncio.StreamReader) -> AsyncIterator[SourceFile]:
    entries = source_bytes = 0
    while True:
        head = await _read_header(reader)
        if head.get("type") == "done":
            if type(head.get("entries")) is not int or head["entries"] != entries:
                raise ConnectorError("source_read")
            return
        path, size, mtime_ns = head.get("path"), head.get("size"), head.get("mtime_ns")
        if (
            head.get("type") != "file" or not isinstance(path, str) or not valid_path(path)
            or type(mtime_ns) is not int or not 0 <= mtime_ns <= 2**63 - 1
        ):
            raise ConnectorError("source_read")
        supported = PurePosixPath(path).suffix.lower() in SUPPORTED_SUFFIXES
        if supported != (size is not None) or (
            size is not None and (type(size) is not int or not 0 <= size <= MAX_FILE_BYTES)
        ):
            raise ConnectorError("source_read")
        entries += 1
        source_bytes += size or 0
        if entries > MAX_ENTRIES or source_bytes > MAX_SCAN_BYTES:
            raise ConnectorError("limit")
        yield SourceFile(path, await _read_exact(reader, size) if size is not None else None, mtime_ns)


class CatalogueSession:
    """Only explicitly scoped brokers support selected reads."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self.entries = 0

    async def listing(self, path: str) -> list[tuple[str, bool, int, int]]:
        if path and not valid_path(path):
            raise ConnectorError("source_read")
        self.writer.write(encode_header({"type": "list", "path": path}))
        await self.writer.drain()
        rows = []
        while True:
            head = await _read_header(self.reader)
            if head.get("type") == "listed":
                if type(head.get("entries")) is not int or head["entries"] != len(rows):
                    raise ConnectorError("source_read")
                self.entries += len(rows)
                return rows
            name, folder = head.get("name"), head.get("directory")
            size, modified = head.get("size"), head.get("modified")
            if (
                head.get("type") != "entry" or type(folder) is not bool or not isinstance(name, str)
                or not name or name in {".", ".."} or any(c in name for c in "/\\:\x00")
                or type(size) is not int or not 0 <= size < 2**63 or (folder and size != 0)
                or type(modified) is not int or not -(2**65) < modified < 2**65
                or len(rows) >= MAX_ENTRIES
            ):
                raise ConnectorError("source_read")
            child = f"{path}/{name}" if path else name
            # An unusual basename can be listed but must never become an openable directory.
            if not valid_path(child.replace("\x7f", "_") if not folder else child):
                raise ConnectorError("source_read")
            rows.append((child, folder, size, modified))

    async def read_selected(self, path: str, size: int, modified: int) -> bytes | None:
        if not valid_path(path) or not 0 < size <= MAX_FILE_BYTES:
            raise ConnectorError('source_read')
        self.writer.write(encode_header({'type': 'read', 'path': path, 'size': size, 'modified': modified}))
        await self.writer.drain()
        header = await _read_header(self.reader)
        self.entries += 1
        if header == {'type': 'unavailable', 'path': path}:
            return None
        if (type(header.get('size')) is not int or type(header.get('mtime_ns')) is not int
                or header != {'type': 'file', 'path': path, 'size': size, 'mtime_ns': modified}):
            raise ConnectorError('source_read')
        return await _read_exact(self.reader, size)

    async def finish(self) -> None:
        self.writer.write(encode_header({"type": "finish"}))
        await self.writer.drain()
        done = await _read_header(self.reader)
        if type(done.get("entries")) is not int or done != {"type": "done", "entries": self.entries}:
            raise ConnectorError("source_read")
