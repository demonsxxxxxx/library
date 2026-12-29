"""Offline recovery of the previous private catalogue's path-based text index.

Run with the service stopped and an operator-only backup available. Do not
restore an earlier authorization. No original reads or broker access required.
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path


def restore_paths(db: sqlite3.Connection) -> int:
    """Regenerate the old private search rows from current, still visible jobs."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM documents LIMIT 1").fetchone():
            raise ValueError("Legacy rows already present")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='reader_refresh'").fetchone():
            if db.execute("SELECT 1 FROM reader_refresh WHERE state IN ('pending','ocr') LIMIT 1").fetchone():
                raise ValueError("Finish the selected reader upgrades before changing storage")
        if db.execute("SELECT phase FROM state").fetchone()[0] in {
            "connecting",
            "scanning",
            "publishing",
        }:
            raise ValueError("Stop the private indexer before recovery")
        expected = db.execute("SELECT count(*) FROM body_job WHERE status='ready'").fetchone()[0]
        # The catalogue returns path IDs, not the internal legacy preview UUID.
        rows = db.execute("""SELECT j.path,j.digest,CAST(j.modified AS INTEGER),
                j.size,j.parser,c.text
            FROM body_job j JOIN body_content c ON c.digest=j.digest AND c.parser=j.parser
                AND c.suffix=lower(substr(j.path,-length(c.suffix)))
            JOIN binding b JOIN items i ON i.generation=b.published AND i.path=j.path
                AND i.directory=0 AND i.size=j.size AND i.modified=j.modified
            WHERE j.status='ready' """)
        # A single INSERT ... SELECT with legacy FTS triggers materializes the
        # entire result. Keep only the current row in memory while reconstructing.
        count = db.executemany(
            """INSERT INTO documents(id,path,digest,mtime_ns,size,revision,text)
               VALUES(lower(hex(randomblob(16))),?,?,?,?,?,?)""",
            rows,
        ).rowcount
        if count != expected:
            raise ValueError("Ready entries do not match published sources; no change committed")
        db.execute("INSERT INTO body_fts(body_fts,rank) VALUES('integrity-check',1)")
        # Each statement stays in the same transaction; executescript would commit first.
        db.execute("DROP TRIGGER release_content")
        db.execute("DROP TRIGGER edit_done")
        db.execute("DROP TRIGGER edit_removed")
        db.execute("DROP TABLE body_edits")
        db.execute("DROP TABLE content_fts")
        db.execute("DROP TABLE body_content")
        db.execute("DROP TABLE directory_cursor")
        db.execute("DROP TABLE directory_clock")
        db.execute("DROP TABLE directory_edges")
    return count


def main():
    import fcntl
    import os
    from library.share_index.memory import protect_process

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    protect_process()
    os.umask(0o077)
    path = args.directory / "index.sqlite3"
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        parser.error("Expected an absolute path to the private index directory")
    with (args.directory / "owner.lock").open("a+b") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
        try:
            print("Restored path records:", restore_paths(db))
        finally:
            db.close()


if __name__ == "__main__":
    main()
