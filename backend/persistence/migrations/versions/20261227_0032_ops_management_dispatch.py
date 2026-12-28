"""Ops controlled management and dispatch records

Revision ID: 20261227_0032
Revises: 20261227_0031
"""

from alembic import op

from backend.ops.schema_ops import OPS_MANAGEMENT_DOWNGRADE, OPS_MANAGEMENT_SCHEMA

revision = "20261227_0032"
down_revision = "20261227_0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in OPS_MANAGEMENT_SCHEMA:
        op.execute(statement)


def downgrade() -> None:
    for statement in OPS_MANAGEMENT_DOWNGRADE:
        op.execute(statement)
