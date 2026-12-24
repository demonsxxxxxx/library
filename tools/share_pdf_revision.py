"""Owner maintenance: reuse one verified PDF revision for a private no-text job.

Run with the private API stopped, its exclusive lease and protected environment.
Pipe the verified projection on the same host. Never mount one store in the other.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from uuid import UUID


async def project(entry: str, revision_id: UUID | None) -> None:
    from library.tasks import handlers  # noqa: F401 - same registration order as the API
    from library.api.routes_pdf_revisions import (
        _read,
        _verify_archived_view,
        list_versions,
        recognize,
        BuildOptions,
        get_settings,
    )
    from library.document_revisions._weknora_worker import WEKNORA_COMMIT
    from library.document_revisions.layout import FIGURE_PROJECTION
    from library.document_revisions.paddle_ocr import BACKEND

    if sys.stdout.isatty():
        raise ValueError("Private projection requires a pipe")
    refresh = revision_id is None
    if refresh:
        versions = (await list_versions(entry))["versions"]
        if not versions:
            raise ValueError("No existing OCR evidence for this upload")
        revision_id = versions[0]
    rev, handle, _ = await _read(entry, revision_id)
    manifest = rev.manifest
    if (
        await _verify_archived_view(handle) != "verified"
        or manifest.parser.name != "weknora-docreader-builtin"
        or manifest.parser.ocr_backend != BACKEND
        or manifest.coverage.failed
        or not rev.layout
        or manifest.parser.version != WEKNORA_COMMIT
        or not all(page.engine == "paddle_ocr" for page in manifest.coverage.pages)
    ):
        raise ValueError("Expected a current, fully mapped OCR revision")
    if rev.layout.versions.get("figure_projection") != FIGURE_PROJECTION:
        settings = get_settings()
        if (
            not refresh
            or not settings.pdf_revision_paddle_ocr_enabled
            or not settings.pdf_revision_paddle_ocr_endpoint
        ):
            raise ValueError("Current figure mapping and internal OCR required")
        current = await recognize(entry, BuildOptions(allow_vision=False))
        await project(entry, current["revision_id"])
        return
    pages = [[] for _ in manifest.coverage.pages]
    for row in rev.source_map:
        if row.kind == "ocr":
            pages[row.locator.page - 1].append(rev.content[row.content_start : row.content_end])
    if not pages or not all(pages):
        raise ValueError("Only entirely scanned PDF revisions with text on each page are eligible")
    text = "\n\n".join(f"[Page {i}]\n" + "\n".join(lines) for i, lines in enumerate(pages, 1))
    print(
        json.dumps(
            dict(
                digest=manifest.source_version.sha256,
                size=manifest.source_version.size_bytes,
                revision=str(revision_id),
                text=text,
            ),
            ensure_ascii=False,
        )
    )


async def apply_one(service, rowid: int, revision_id: UUID, data: dict, *, retry=False) -> None:
    from library.share_index.connector import CatalogueSession, ConnectorError
    from library.share_index.extract import DOCREADER_REVISION, MAX_TEXT_BYTES

    store = service.store
    queue = store.bodies
    digest, size, text = data["digest"], data["size"], data["text"]
    if (
        data["revision"] != str(revision_id)
        or not text.strip()
        or "\x00" in text
        or len(text.encode()) > MAX_TEXT_BYTES
    ):
        raise ValueError("Invalid bounded OCR projection")
    with store._transaction() as db:
        row = db.execute(
            """SELECT j.path, j.modified, b.published, g.due, j.status
            FROM body_job j JOIN binding b ON b.root=? JOIN body_plan p ON p.policy=?
                AND p.generation=b.published AND p.error IS NULL
            JOIN items i ON i.generation=b.published AND i.path=j.path AND i.directory=0
                AND i.size=j.size AND i.modified=j.modified
            JOIN saved_grant g ON g.state='active' JOIN state s ON s.source=? AND s.phase='succeeded'
            WHERE j.rowid=? AND (j.status='no_text' OR (? AND j.status='pending' AND j.attempts>0))
              AND j.parser=? AND j.digest=? AND j.size=?
              AND NOT EXISTS (SELECT 1 FROM body_content WHERE digest=j.digest)
              AND NOT EXISTS (SELECT 1 FROM body_job z WHERE z.digest=j.digest AND z.rowid!=j.rowid)""",
            (
                "broker:" + store.source,
                queue.plan.key,
                store.source,
                rowid,
                retry,
                DOCREADER_REVISION,
                digest,
                size,
            ),
        ).fetchone()
    if not row or not row[0].lower().endswith(".pdf") or not queue.plan.accepts(row[0], size):
        raise ValueError("Expected one eligible, current no-text PDF with active access")
    path, stamp, generation, due, prior = row
    service._check_memory()
    grant = service.grant
    envelope = store.reserve_grant()
    if not envelope:
        raise ConnectorError("interrupted")
    async with asyncio.timeout(94):
        async with service.connector.connect(grant.account, grant.open(envelope)) as session:
            if not isinstance(session, CatalogueSession):
                raise ConnectorError("interrupted")
            with store._transaction() as db:
                if not db.execute(
                    """UPDATE saved_grant SET state='active',due=?
                       WHERE state='blocked' AND envelope=? AND EXISTS
                       (SELECT 1 FROM state WHERE source=? AND phase='succeeded')""",
                    (due, envelope, store.source),
                ).rowcount:
                    raise ConnectorError("interrupted")
            # collect re-reads through the broker, checks metadata, calculates the
            # actual content key and waits for the release receipt before returning.
            result = await queue.collect(
                session,
                (generation, [(path, size, stamp)]),
                time.monotonic() + 52,
                service.isolated_memory,
            )
    # A queued retry must actually rerun the private reader and yield no text.
    # Never overwrite a new native transcript, an error or a skipped file.
    if result[1] != [(path, size, stamp, digest, "no_text", "", prior == "no_text")]:
        raise ValueError("Current original or prior extraction does not match")
    with store._transaction() as db:
        db.execute("BEGIN IMMEDIATE")
        updated = db.execute(
            """UPDATE body_job SET status='ready',attempts=attempts+1,reused=1
            WHERE rowid=? AND path=? AND size=? AND modified=? AND parser=? AND digest=? AND status=?
              AND EXISTS (SELECT 1 FROM body_plan p,binding b,state s,saved_grant g,items i
                 WHERE p.generation=b.published AND b.published=? AND b.root=? AND p.policy=?
                  AND p.error IS NULL AND g.state='active' AND g.envelope=? AND s.phase='succeeded' AND s.source=?
                  AND i.path=body_job.path AND i.size=body_job.size AND i.modified=body_job.modified
                  AND i.generation=b.published AND i.directory=0)""",
            (
                rowid,
                path,
                size,
                stamp,
                DOCREADER_REVISION,
                digest,
                prior,
                generation,
                "broker:" + store.source,
                queue.plan.key,
                envelope,
                store.source,
            ),
        )
        if updated.rowcount != 1:
            raise ConnectorError("interrupted")
        db.execute(
            "INSERT INTO body_content(digest,parser,suffix,text) VALUES (?,?,'.pdf',?)",
            (digest, DOCREADER_REVISION, text),
        )
        db.execute("UPDATE body_plan SET updated=?", (time.time(),))


async def receive(rowid: int, revision_id: UUID | None) -> None:
    import os
    from library.share_index.memory import protect_process, require_protected_process

    os.umask(0o077)
    protect_process()
    require_protected_process()
    memcg = Path("/sys/fs/cgroup/memory")
    limit = int((memcg / "memory.limit_in_bytes").read_text())
    if limit != 3072 * 1024**2 or int((memcg / "memory.memsw.limit_in_bytes").read_text()) != limit:
        raise RuntimeError("Expected protected share limit and no container swap")
    os.environ["LIBRARY_API_TOKEN"] = Path("/secrets/api-token").read_text().strip()
    from library.api.routes_share_index import _owner_service, get_settings, stop_share_index
    from library.share_index.extract import MAX_TEXT_BYTES

    raw = sys.stdin.buffer.read(2 * MAX_TEXT_BYTES + 1)
    if len(raw) > 2 * MAX_TEXT_BYTES or not raw:
        raise ValueError("Empty or oversized projection")
    data = json.loads(raw)
    retry = revision_id is None
    if retry:
        revision_id = UUID(data["revision"])
    settings = get_settings()
    if not (
        settings.library_api_token
        and settings.share_index_owner_only
        and settings.share_index_isolated_memory
        and settings.share_index_catalogue
        and settings.share_index_key_file
        and settings.share_index_account
        and settings.share_index_body_plan
    ):
        raise RuntimeError("Private owner service is not configured")
    try:
        service = _owner_service(settings)
        await service.stop()  # cancel scheduler before its first turn; retain the process lease
        await apply_one(service, rowid, revision_id, data, retry=retry)
    finally:
        await stop_share_index()
    print("one verified revision published", revision_id)


if __name__ == "__main__":
    command, target, rid = sys.argv[1:]
    if command == "project":
        asyncio.run(project(target, None if rid == "auto" else UUID(rid)))
    elif command == "receive":
        asyncio.run(receive(int(target), None if rid == "auto" else UUID(rid)))
    else:
        raise ValueError("Expected project or receive")
