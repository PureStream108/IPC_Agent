"""Remove retired member-report edges without changing other project links."""

from alembic import op

revision = "20261210_0023"
down_revision = "20261210_0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM agent_links WHERE kind = 'report'")
    op.create_check_constraint("ck_agent_links_no_report", "agent_links", "kind <> 'report'")


def downgrade() -> None:
    # The deleted edges cannot be reconstructed.
    op.drop_constraint("ck_agent_links_no_report", "agent_links", type_="check")
