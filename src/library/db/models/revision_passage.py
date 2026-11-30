"""Rebuildable literal search projection; immutable archives remain the read source."""
from sqlalchemy import Column, ForeignKey, String, Table, Text

from .base import Base

revision_passages = Table(
    "revision_passages", Base.metadata,
    Column("entry_id", String(36), ForeignKey("file_entries.id", ondelete="CASCADE"), primary_key=True),
    Column("map_id", String(64), primary_key=True),
    Column("file_id", String(36), nullable=False),
    Column("source_sha", String(64), nullable=False),
    Column("revision_id", String(36), nullable=False),
    Column("body", Text, nullable=False),
    Column("column_context", Text, nullable=False),
    Column("context", Text, nullable=False),
)
