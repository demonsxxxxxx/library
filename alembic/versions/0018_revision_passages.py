"""Searchable source-map rows for newly indexed document revisions."""
from alembic import op
from library.db.models import revision_passages

revision = "0018_revision_passages"
down_revision = "0017_cancelled_ingest_tasks"
branch_labels = None
depends_on = None


def upgrade():
    revision_passages.create(op.get_bind(), checkfirst=True)


def downgrade():
    revision_passages.drop(op.get_bind(), checkfirst=True)
