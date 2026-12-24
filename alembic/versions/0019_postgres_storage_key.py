"""Allow mirror keys with full paths on existing PostgreSQL installations."""
from alembic import op

from library.db.bootstrap import _widen_postgres_storage_key

revision = "0019_postgres_storage_key"
down_revision = "0018_revision_passages"
branch_labels = None
depends_on = None


def upgrade() -> None:
    _widen_postgres_storage_key(op.get_bind())


def downgrade() -> None:
    # Previous application versions can read TEXT. Never truncate a live mirror key.
    pass
