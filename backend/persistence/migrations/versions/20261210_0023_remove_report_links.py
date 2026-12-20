"""Remove retired member-report edges without changing other project links."""

import sqlalchemy as sa
from alembic import op

revision = "20261210_0023"
down_revision = "20261210_0022"
branch_labels = None
depends_on = None


def _agent_links_present() -> bool:
    """A fresh install no longer creates the blackboard, so this revision is a no-op there."""

    bind = op.get_bind()
    scalar = bind.execute(sa.text("SELECT to_regclass('public.agent_links') IS NOT NULL")).scalar()
    return bool(scalar)


def upgrade() -> None:
    if not _agent_links_present():
        return
    op.execute("DELETE FROM agent_links WHERE kind = 'report'")
    op.create_check_constraint("ck_agent_links_no_report", "agent_links", "kind <> 'report'")


def downgrade() -> None:
    if not _agent_links_present():
        return
    op.execute(
        "ALTER TABLE IF EXISTS agent_links "
        "DROP CONSTRAINT IF EXISTS ck_agent_links_no_report"
    )
