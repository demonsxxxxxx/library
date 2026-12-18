"""Verify Word originals and locate field labels without exposing field values."""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from library.config import get_settings
from library.db.models import File
from library.document_revisions.archive import Revision, RevisionArchive
from library.document_revisions.models import DocxInput, DocxLocator
from library.document_revisions.passages import active_ref
from library.document_revisions.word_evidence import is_native_word_table, verified_word_tables
from library.services.form_labels import Location, locate_in_body, verify_title
from library.storage import get_storage


async def verify_original(entry_id: str, file: File, kind: str, version: str) -> Revision | None:
    ref = active_ref(entry_id, file)
    if (not ref or file.ingest_status != "done"
            or (file.original_ext or "").lower().lstrip(".") != "docx"):
        return None
    try:
        digest = hashlib.sha256()
        size = 0
        async for chunk in get_storage().get(file.storage_key):
            size += len(chunk)
            if size > file.size_bytes:
                return None
            digest.update(chunk)
        if size != file.size_bytes or digest.hexdigest() != file.sha256:
            return None
        archive = RevisionArchive(Path(get_settings().library_home))
        rev = await asyncio.to_thread(archive.read, ref, allowed={ref})
    except (OSError, ValueError, ClientError, BotoCoreError):
        return None
    if not isinstance(rev.manifest.input, DocxInput):
        return None
    return rev if verify_title(rev.content, kind, version) else None


def locate_label(rev: Revision, field: str) -> Location | None:
    """Use only verified source ordinals. No grid, no invented row or column."""
    native = {row.table_id for row in rev.source_map if is_native_word_table(rev, row)}
    grids = list(verified_word_tables(rev))
    grids.extend(t for t in rev.tables if isinstance(t.locator, DocxLocator)
                 and t.table_id in native and t.table_id == f"table-{t.locator.table}")
    texts = (rev.content[row.content_start:row.content_end] for row in rev.source_map
             if row.kind in {"native", "table", "ocr"} and not getattr(row.locator, "word_part", None))
    return locate_in_body(field, grids, texts)
