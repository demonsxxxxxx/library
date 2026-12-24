"""Private catalogue text is keyed by content; paths and visibility live in body_job."""

from __future__ import annotations

import sqlite3


# The path-based documents table and its triggers still belong to the separate
# one-time text index. Do not change that index's storage or preview contract.
def initialize_content(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS body_content(
            id INTEGER PRIMARY KEY, digest TEXT NOT NULL, parser INTEGER NOT NULL,
            suffix TEXT NOT NULL, text TEXT NOT NULL, UNIQUE(digest,parser,suffix));
        CREATE VIRTUAL TABLE IF NOT EXISTS content_fts USING fts5(
            text,content='body_content',content_rowid='id',tokenize='trigram');
        CREATE TRIGGER IF NOT EXISTS content_added AFTER INSERT ON body_content BEGIN
            INSERT INTO content_fts(rowid,text) VALUES(new.id,new.text);
        END;
        CREATE TRIGGER IF NOT EXISTS content_removed AFTER DELETE ON body_content BEGIN
            INSERT INTO content_fts(content_fts,rowid,text) VALUES('delete',old.id,old.text);
        END;
        CREATE TRIGGER IF NOT EXISTS release_content AFTER DELETE ON body_job
        WHEN old.status='ready' BEGIN
            DELETE FROM body_content WHERE digest=old.digest AND parser=old.parser
            AND suffix=lower(substr(old.path,-length(suffix)))
            AND NOT EXISTS(SELECT 1 FROM body_job j WHERE j.status='ready'
                AND j.digest=old.digest AND j.parser=old.parser
                AND lower(substr(j.path,-length(body_content.suffix)))=body_content.suffix);
        END;
    """)
    if not db.execute("SELECT 1 FROM documents LIMIT 1").fetchone():
        return
    # One transaction: a crash or conflicting old rows leave the old index usable.
    db.execute("BEGIN IMMEDIATE")
    # An INSERT ... SELECT into a table with FTS triggers can spool every text
    # into a temporary b-tree. Stream rows between separate cursors instead.
    legacy = db.execute("""SELECT digest,revision,
        CASE WHEN lower(substr(path,-4))='.pdf' THEN '.pdf' ELSE '.docx' END,text
        FROM documents""")
    db.executemany(
        """INSERT INTO body_content(digest,parser,suffix,text) VALUES(?,?,?,?)
        ON CONFLICT(digest,parser,suffix) DO NOTHING""",
        legacy,
    )
    if (
        db.execute("""SELECT 1 FROM documents d LEFT JOIN body_job j ON j.path=d.path
        LEFT JOIN body_content c ON c.digest=j.digest AND c.parser=j.parser
            AND lower(substr(j.path,-length(c.suffix)))=c.suffix
        WHERE j.status IS NOT 'ready' OR c.id IS NULL OR c.digest!=d.digest OR c.parser!=d.revision
            OR c.text!=d.text OR d.size!=j.size OR CAST(d.mtime_ns AS TEXT)!=j.modified LIMIT 1""").fetchone()
        or db.execute("""
        SELECT 1 FROM body_job j LEFT JOIN documents d ON j.path=d.path
        WHERE j.status='ready' AND d.id IS NULL LIMIT 1""").fetchone()
    ):
        raise ValueError("Private body migration: inconsistent path or content")
    db.execute("INSERT INTO content_fts(content_fts,rank) VALUES('integrity-check',1)")
    db.execute("DELETE FROM documents")
