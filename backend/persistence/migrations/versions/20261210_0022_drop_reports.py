"""Drop the removed report feature table.

Member difficulty reports were removed together with their writer, readers and
the Diamond escalation path; the table only kept historical rows. The schema
contract no longer recreates it, so existing databases drop it here as well.
"""

from alembic import op

revision = "20261210_0022"
down_revision = "20261116_0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP TABLE IF EXISTS reports")


def downgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS reports (
            id TEXT NOT NULL,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            member TEXT NOT NULL,
            node_id TEXT,
            progress TEXT NOT NULL,
            difficulty TEXT NOT NULL,
            steps_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            directions_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            knowledge_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            created_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (id, project_id)
        )
        """
    )
