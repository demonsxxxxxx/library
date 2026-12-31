"""Owner-only share routes; deliberately separate from the upload catalog."""
from __future__ import annotations

import hmac
import sqlite3
import sys
from contextlib import asynccontextmanager
from json import loads
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from library.config import Settings, get_settings
from library.share_index.catalogue import CatalogueStore
from library.share_index.connector import BrokerConnector
from library.share_index.grant import OwnerGrant
from library.share_index.memory import require_protected_process
from library.share_index.service import RunUnavailable, ShareIndexer
from library.share_index.store import IndexStore


@asynccontextmanager
async def _lifespan(_app):
    settings = get_settings()
    if _enabled(settings) and settings.share_index_key_file and settings.share_index_account:
        _owner_service(settings)
    try:
        yield
    finally:
        await stop_share_index()


router = APIRouter(prefix="/share-index", tags=["share-index"], lifespan=_lifespan)
_service: ShareIndexer | None = None
_binding: tuple | None = None
_lease: BinaryIO | None = None
_PRIVATE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


async def stop_share_index() -> None:
    global _service, _binding, _lease
    try:
        if _service is not None:
            await _service.stop()
    finally:
        _service = _binding = None
        if _lease is not None:
            _lease.close()
            _lease = None


def _check_secret_memory_policy() -> None:
    if get_settings().share_index_isolated_memory:
        require_protected_process()
        return
    if sys.platform != "linux":
        raise OSError("unsupported platform")
    import resource

    swap = Path("/proc/swaps").read_text().splitlines()
    core_pattern = Path("/proc/sys/kernel/core_pattern").read_text().lstrip()
    if (
        len(swap) != 1 or not swap[0].startswith("Filename") or core_pattern.startswith("|")
        or resource.getrlimit(resource.RLIMIT_CORE) != (0, 0)
    ):
        raise OSError("secret memory policy not met")


def _acquire_lease(directory: Path) -> BinaryIO:
    import fcntl

    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = (directory / "owner.lock").open("a+b")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise
    return handle


def _matches_origin(request: Request, origin: str) -> bool:
    try:
        configured = urlsplit(origin)
        if not configured.hostname or configured.username is not None:
            return False
        if configured.scheme not in {"http", "https"} or origin != f"{configured.scheme}://{configured.netloc}":
            return False
        # Uvicorn sets the ASGI scheme after validating a configured trusted proxy.
        # Do not consume X-Forwarded-Proto or X-Forwarded-Host in the application.
        if request.url.scheme != configured.scheme:
            return False
        host = request.headers.get("host", "")
        incoming = urlsplit(f"{configured.scheme}://{host}")
        if incoming.netloc != host or incoming.username is not None:
            return False
        default_port = 443 if configured.scheme == "https" else 80
        configured_port = default_port if configured.port is None else configured.port
        incoming_port = default_port if incoming.port is None else incoming.port
        if (configured.hostname, configured_port) != (incoming.hostname, incoming_port):
            return False
        return request.method == "GET" or request.headers.get("origin") == origin
    except ValueError:
        return False


def _enabled(settings: Settings) -> bool:
    return bool(
        settings.share_index_owner_only and settings.library_api_token and settings.share_index_origin
        and settings.share_index_source_id and settings.share_index_source_label
        and Path(settings.share_index_socket).is_absolute()
    )


async def _authorized(request: Request) -> ShareIndexer:
    settings = get_settings()
    token = settings.library_api_token
    if not _enabled(settings):
        raise HTTPException(404, "disabled")
    if not _matches_origin(request, settings.share_index_origin):
        raise HTTPException(403, "private_origin_required")
    if not hmac.compare_digest(request.headers.get("authorization", "").encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "unauthorized")
    # An old tab must never authorize or clear a different source after a cutover.
    if (settings.share_index_catalogue and request.method != "GET"
            and request.headers.get("x-share-source") != settings.share_index_source_id):
        raise HTTPException(412, "source_changed", headers=_PRIVATE_HEADERS)
    return _owner_service(settings)


def _owner_binding(settings: Settings) -> tuple:
    return (
        settings.library_home, settings.share_index_source_id,
        settings.share_index_socket, settings.share_index_source_label,
        settings.share_index_isolated_memory, settings.share_index_key_file,
        settings.share_index_account, settings.share_index_origin, settings.share_index_catalogue,
        settings.share_index_body_plan,
        (settings.pdf_revision_weknora_python, settings.pdf_revision_weknora_source)
        if settings.share_index_body_plan or not settings.share_index_catalogue else None,
    )


def _check_grant_policy() -> None:
    settings = get_settings()
    if not _enabled(settings) or _owner_binding(settings) != _binding:
        raise OSError("owner binding changed")
    _check_secret_memory_policy()


def _owner_service(settings: Settings) -> ShareIndexer:
    global _service, _binding, _lease
    binding = _owner_binding(settings)
    if _service is None:
        lease = None
        try:
            _check_secret_memory_policy()
            if settings.share_index_body_plan or not settings.share_index_catalogue:
                from library.share_index.extract import require_runtime
                require_runtime(settings)
            directory = Path(settings.library_home) / "private-share-index"
            lease = _acquire_lease(directory)
            if settings.share_index_catalogue:
                store = CatalogueStore(directory, settings.share_index_source_id)
                connector = BrokerConnector(settings.share_index_socket, store.source, catalogue=True)
            else:
                store = IndexStore(directory, settings.share_index_source_id)
                connector = BrokerConnector(settings.share_index_socket, store.source)
            grant = None
            if settings.share_index_key_file and settings.share_index_account:
                grant = OwnerGrant(
                    Path(settings.share_index_key_file), directory.parent, store.source,
                    settings.share_index_origin, settings.share_index_account,
                )
            else:
                store.pause_grant()
            if settings.share_index_body_plan:
                if not isinstance(store, CatalogueStore) or not grant or not settings.share_index_isolated_memory:
                    raise ValueError('Selected reads require saved access and a protected catalogue')
                from library.share_index.body import BodyQueue, Plan
                store.bodies = BodyQueue(store, Plan.read(settings.share_index_body_plan))
            _service = ShareIndexer(
                store, connector, settings.share_index_source_label,
                isolated_memory=settings.share_index_isolated_memory, grant=grant, check_memory=_check_grant_policy,
            )
            _binding = binding
            _lease = lease
            _service.schedule()
        except (OSError, ValueError, sqlite3.Error):
            if lease is not None:
                lease.close()
            raise HTTPException(503, "unavailable") from None
    if _binding != binding:
        raise HTTPException(503, "restart_required")
    return _service


def _private(content: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(content, status_code=status, headers=_PRIVATE_HEADERS)


async def _read_json(request: Request, fields: set[str]) -> dict[str, str]:
    # Avoid FastAPI's default validation response (it may include invalid input).
    if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
        raise HTTPException(415, "invalid_request")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 4096:
            raise HTTPException(413, "invalid_request")
        raw.extend(chunk)
    try:
        value = loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(400, "invalid_request") from None
    finally:
        raw.clear()
    if not isinstance(value, dict) or set(value) != fields or not all(isinstance(x, str) for x in value.values()):
        raise HTTPException(400, "invalid_request")
    return value


@router.get("")
async def status(request: Request, service: ShareIndexer = Depends(_authorized)) -> JSONResponse:
    if request.query_params.get("view") == "authorization" and isinstance(service.store, CatalogueStore):
        if request.headers.get("x-share-source") != service.store.source:
            raise HTTPException(412, "source_changed", headers=_PRIVATE_HEADERS)
        return _private(service.status(authorization_only=True))
    return _private(service.status())


def _rejected(exc: RunUnavailable) -> HTTPException:
    code = {
        "cooldown": 429, "disabled": 404, "invalid_request": 400,
        "grant_unavailable": 503, "reauthorize": 412, "busy": 409,
    }[exc.code]
    return HTTPException(code, exc.code, headers=_PRIVATE_HEADERS)


async def _connect(request: Request, service: ShareIndexer, *, remember: bool) -> JSONResponse:
    try:
        _check_secret_memory_policy()
    except OSError:
        raise HTTPException(503, "unavailable") from None
    value = await _read_json(request, {"username", "password"})
    username, password = value.pop("username"), value.pop("password")
    if (
        not username.strip() or not password or len(username) > 128 or len(password) > 512
        or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in username + password)
    ):
        raise HTTPException(400, "invalid_request")
    try:
        return _private(service.start(username, password, remember=remember), 202)
    except RunUnavailable as exc:
        raise _rejected(exc) from None


@router.post("/runs")
async def start_run(request: Request, service: ShareIndexer = Depends(_authorized)) -> JSONResponse:
    return await _connect(request, service, remember=False)


@router.post("/authorization")
async def save(request: Request, service: ShareIndexer = Depends(_authorized)) -> JSONResponse:
    if service.grant is None:
        raise HTTPException(404, "disabled")
    return await _connect(request, service, remember=True)


@router.post("/sync")
async def sync(service: ShareIndexer = Depends(_authorized)) -> JSONResponse:
    try:
        return _private(service.sync_now(), 202)
    except RunUnavailable as exc:
        raise _rejected(exc) from None


@router.post("/pause")
async def pause(service: ShareIndexer = Depends(_authorized)) -> JSONResponse:
    if service.grant is None:
        raise HTTPException(404, "disabled")
    return _private(await service.pause())


@router.delete("/authorization")
async def revoke(service: ShareIndexer = Depends(_authorized)) -> JSONResponse:
    if service.grant is None and service.store.grant_status()[0] == "empty":
        raise HTTPException(404, "disabled")
    return _private(await service.pause(revoke=True))


@router.delete("/index")
async def clear_index(service: ShareIndexer = Depends(_authorized)) -> JSONResponse:
    return _private(await service.clear())


@router.post("/search")
async def search(request: Request, service: ShareIndexer = Depends(_authorized)) -> JSONResponse:
    query = (await _read_json(request, {"query"}))["query"].strip()
    if not query or len(query) > 160 or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in query):
        raise HTTPException(400, "invalid_request")
    return _private({"hits": service.store.search(query)})


@router.get("/documents/{entry_id}")
async def document(entry_id: str, service: ShareIndexer = Depends(_authorized)) -> JSONResponse:
    result = service.store.document(entry_id)
    if result is None:
        raise HTTPException(404, "missing")
    return _private(result)
