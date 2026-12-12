"""Add the contract, observation, judgment and work tables."""

from alembic import op

from backend.foundation.schema import FOUNDATION_COMPATIBILITY_STATEMENTS, FOUNDATION_SCHEMA

revision = "20261212_0024"
down_revision = "20261210_0023"
branch_labels = None
depends_on = None

TABLES = (
    "foundation_judgments",
    "foundation_work",
    "foundation_observations",
    "foundation_items",
    "foundation_contracts",
)


def upgrade() -> None:
    for statement in (*FOUNDATION_COMPATIBILITY_STATEMENTS, *FOUNDATION_SCHEMA):
        op.execute(statement)


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table}")
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS verdict")
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS engine")
