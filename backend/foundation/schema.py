from __future__ import annotations

FOUNDATION_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS foundation_contracts (
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        version INTEGER NOT NULL,
        objective TEXT NOT NULL,
        scope TEXT NOT NULL DEFAULT '',
        policy TEXT NOT NULL DEFAULT '',
        permissions JSONB NOT NULL DEFAULT '{}'::jsonb,
        budget JSONB NOT NULL DEFAULT '{}'::jsonb,
        stop_conditions JSONB NOT NULL DEFAULT '[]'::jsonb,
        created_by TEXT NOT NULL DEFAULT 'operator',
        change_reason TEXT,
        created_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (project_id, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS foundation_items (
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        contract_version INTEGER NOT NULL,
        item_key TEXT NOT NULL,
        kind TEXT NOT NULL,
        required BOOLEAN NOT NULL DEFAULT TRUE,
        target JSONB NOT NULL DEFAULT '{}'::jsonb,
        criteria JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (project_id, contract_version, item_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS foundation_observations (
        id BIGSERIAL PRIMARY KEY,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        contract_version INTEGER NOT NULL DEFAULT 0,
        kind TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        source_ref TEXT NOT NULL DEFAULT '',
        item_key TEXT,
        condition JSONB NOT NULL DEFAULT '{}'::jsonb,
        artifact_ref TEXT,
        digest TEXT,
        payload JSONB NOT NULL DEFAULT '{}'::jsonb,
        observed_at TIMESTAMPTZ NOT NULL,
        dedupe_key TEXT NOT NULL,
        UNIQUE (project_id, dedupe_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_foundation_observations_project ON foundation_observations(project_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_foundation_observations_item ON foundation_observations(project_id, item_key, id)",
    """
    CREATE TABLE IF NOT EXISTS foundation_judgments (
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        item_key TEXT NOT NULL,
        contract_version INTEGER NOT NULL DEFAULT 0,
        result TEXT NOT NULL,
        refs JSONB NOT NULL DEFAULT '[]'::jsonb,
        gaps JSONB NOT NULL DEFAULT '[]'::jsonb,
        watermark BIGINT NOT NULL DEFAULT 0,
        evaluated_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (project_id, item_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS foundation_work (
        id BIGSERIAL PRIMARY KEY,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        item_key TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'investigate',
        status TEXT NOT NULL DEFAULT 'open',
        question TEXT NOT NULL,
        delivery JSONB NOT NULL DEFAULT '{}'::jsonb,
        budget JSONB NOT NULL DEFAULT '{}'::jsonb,
        member TEXT,
        lease_owner TEXT,
        lease_token TEXT,
        lease_expires_at TIMESTAMPTZ,
        attempts INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_foundation_work_project ON foundation_work(project_id, status, id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_foundation_work_one_open ON foundation_work(project_id, item_key) WHERE status IN ('open', 'claimed')",
)

FOUNDATION_COMPATIBILITY_STATEMENTS = (
    "ALTER TABLE IF EXISTS projects ADD COLUMN IF NOT EXISTS task_engine TEXT NOT NULL DEFAULT 'foundation'",
    "ALTER TABLE IF EXISTS projects ADD COLUMN IF NOT EXISTS verdict TEXT",
    "ALTER TABLE IF EXISTS member_message_sessions "
    "DROP CONSTRAINT IF EXISTS member_message_sessions_project_id_intent_id_fkey",
)
