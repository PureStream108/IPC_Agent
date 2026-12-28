"""platform skills are documents only

Revision ID: 20261228_0033
Revises: 20261227_0032
Create Date: 2026-12-28
"""
from __future__ import annotations

from alembic import op

revision = "20261228_0033"
down_revision = "20261227_0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP TABLE IF EXISTS platform_skill_bindings")
    op.execute("DROP TABLE IF EXISTS platform_skill_validations")
    op.execute("DROP TABLE IF EXISTS platform_skill_versions")
    for column in (
        "name VARCHAR(200) NOT NULL DEFAULT ''",
        "description TEXT NOT NULL DEFAULT ''",
        "content TEXT NOT NULL DEFAULT ''",
        "digest VARCHAR(64) NOT NULL DEFAULT ''",
    ):
        op.execute(f"ALTER TABLE platform_skills ADD COLUMN IF NOT EXISTS {column}")


def downgrade() -> None:
    pass
