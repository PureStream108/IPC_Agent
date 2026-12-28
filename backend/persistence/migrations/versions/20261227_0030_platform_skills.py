"""platform skills personal library

Revision ID: 20261227_0030
Revises: 20261227_0029
Create Date: 2026-12-27
"""
from __future__ import annotations

from alembic import op

from backend.platform_skills.schema import PLATFORM_SKILLS_SCHEMA

revision = "20261227_0030"
down_revision = "20261227_0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in PLATFORM_SKILLS_SCHEMA:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS platform_skills")
