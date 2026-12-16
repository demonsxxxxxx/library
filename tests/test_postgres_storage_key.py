from types import SimpleNamespace

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from library.db import bootstrap
from library.db.models import File


def test_postgres_mirror_key_preserves_constraints_and_widens_once(monkeypatch):
    key = File.__table__.c.storage_key
    assert isinstance(key.type, sa.Text) and key.unique and not key.nullable
    column = {"name": "storage_key", "type": postgresql.VARCHAR(255)}
    statements = []
    bind = SimpleNamespace(dialect=postgresql.dialect(), execute=statements.append)
    monkeypatch.setattr(sa, "inspect", lambda _: SimpleNamespace(get_columns=lambda table: [column]))
    bootstrap._widen_postgres_storage_key(bind)
    column["type"] = postgresql.TEXT()
    bootstrap._widen_postgres_storage_key(bind)
    assert [str(s) for s in statements] == ["ALTER TABLE files ALTER COLUMN storage_key TYPE TEXT"]


def test_postgres_inbox_seed_has_explicit_parameter_types(monkeypatch):
    statements = []
    monkeypatch.setattr(bootstrap.Base.metadata, "create_all", lambda bind: None)
    bootstrap.bootstrap_baseline_sync(SimpleNamespace(execute=lambda stmt, params: statements.append((stmt, params))))
    (stmt, params), = statements
    sql = str(stmt.compile(dialect=postgresql.asyncpg.dialect()))
    assert sql.count("$1::VARCHAR") == 2
    assert "TIMESTAMP WITH TIME ZONE" in sql
    assert params["now"].tzinfo is not None
