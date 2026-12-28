"""SQL schema for the personal platform skill library (migration 0030)."""
from __future__ import annotations

PLATFORM_SKILLS_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS platform_skills (
        owner_hash VARCHAR(64) NOT NULL,
        skill_id VARCHAR(64) NOT NULL,
        name VARCHAR(200) NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL,
        digest VARCHAR(64) NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (owner_hash, skill_id)
    )
    """,
)
