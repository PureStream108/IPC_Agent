"""Reserve deleted project names until filesystem cleanup succeeds."""

from alembic import op

revision = "20261213_0025"
down_revision = "20261212_0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS project_file_cleanup ("
        "project_id TEXT PRIMARY KEY, log_filename TEXT NOT NULL, "
        "queued_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS project_file_cleanup")
