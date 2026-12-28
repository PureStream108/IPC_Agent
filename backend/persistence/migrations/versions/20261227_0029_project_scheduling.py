"""Persistent project scheduler queue fields

Revision ID: 20261227_0029
Revises: 20261219_0028
"""

from alembic import op

revision = "20261227_0029"
down_revision = "20261219_0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE projects ADD COLUMN IF NOT EXISTS priority INTEGER NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE projects ADD COLUMN IF NOT EXISTS queued_at TIMESTAMPTZ")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_projects_queue_order "
        "ON projects (priority DESC, created_at ASC) WHERE queued_at IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_projects_queue_order")
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS queued_at")
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS priority")
