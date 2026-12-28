"""Add Edge browser collaboration tables

Revision ID: 20261227_0031
Revises: 20261227_0030
"""

from alembic import op

from backend.browser.schema import BROWSER_SCHEMA

revision = "20261227_0031"
down_revision = "20261227_0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in BROWSER_SCHEMA:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS browser_commands")
    op.execute("DROP TABLE IF EXISTS browser_tabs")
    op.execute("DROP TABLE IF EXISTS browser_connections")
    op.execute("DROP TABLE IF EXISTS browser_pair_codes")
