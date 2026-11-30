"""Rebuild the pilot projection for explicit catalogue entries; never reparse originals."""
import argparse
import asyncio
from uuid import UUID

from library.config import get_settings
from library.db.engine import dispose_engine
from library.db.session import session_scope
from library.repositories.entries import get_live_with_file
from library.repositories.tasks import lock_ingest_file

from .passages import index_passages


async def rebuild_entry(db, entry_id: str) -> bool:
    pair = await get_live_with_file(db, entry_id)
    if pair is None:
        return False
    file_id = pair[1].id
    await lock_ingest_file(db, file_id)
    db.expire_all()  # The file or entry may have changed while taking the publication lock.
    current = await get_live_with_file(db, entry_id)
    if current is None or current[1].id != file_id:
        return False
    return await index_passages(db, *current)


async def _run(entry_ids: list[str]) -> int:
    failed = False
    try:
        for entry_id in entry_ids:
            async with session_scope() as db:
                try:
                    rebuilt = await rebuild_entry(db, entry_id)
                    if rebuilt:
                        await db.commit()
                except (OSError, ValueError) as exc:
                    print(f"{entry_id}: archive unavailable or not owned by this entry ({type(exc).__name__})")
                    failed = True
                else:
                    print(f"{entry_id}: {'rebuilt' if rebuilt else 'no active revision'}")
                    failed |= not rebuilt
    finally:
        await dispose_engine()
    return int(failed)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("entry_id", type=UUID, nargs="+")
    args = parser.parse_args()
    settings = get_settings()
    if not (settings.word_revision_recall_enabled or settings.pdf_revision_recall_enabled):
        parser.error("Enable Word or PDF revision recall before rebuilding passages")
    return asyncio.run(_run(list(dict.fromkeys(str(value) for value in args.entry_id))))


if __name__ == "__main__":
    raise SystemExit(main())
