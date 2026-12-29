from alembic import op

from backend.projects.schema import PROJECT_RECORDS

revision = "20261229_0034"
down_revision = "20261228_0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in PROJECT_RECORDS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS ipc_project_end ON projects")
    op.execute("DROP FUNCTION IF EXISTS ipc_project_ended_at()")
    op.execute("ALTER TABLE attachments DROP COLUMN IF EXISTS upload_request")
    for column in ("create_digest", "create_request", "ended_at", "archive_uid"):
        op.execute(f"ALTER TABLE projects DROP COLUMN IF EXISTS {column}")
