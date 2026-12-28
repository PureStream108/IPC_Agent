"""DDL for Ops controlled management and dispatch tables (migration 0032)."""

OPS_MANAGEMENT_SCHEMA: tuple[str, ...] = (
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS tags JSONB NOT NULL DEFAULT '[]'::jsonb",
    "CREATE INDEX IF NOT EXISTS idx_projects_tags ON projects USING GIN (tags)",
    """
    CREATE TABLE IF NOT EXISTS ops_dispatches (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        owner_hash TEXT NOT NULL DEFAULT '',
        preview_version INTEGER NOT NULL,
        preview_digest TEXT NOT NULL,
        preview_json JSONB NOT NULL,
        items_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        status TEXT NOT NULL DEFAULT 'pending',
        preview_message_id BIGINT,
        confirmation_message_id BIGINT,
        error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        confirmed_at TIMESTAMPTZ,
        CONSTRAINT ops_dispatches_status_check CHECK (status IN ('pending', 'confirmed', 'superseded', 'rejected')),
        CONSTRAINT ops_dispatches_version_check CHECK (preview_version > 0)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ops_dispatches_session ON ops_dispatches (session_id, preview_version DESC)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_ops_dispatches_one_pending ON ops_dispatches (session_id) WHERE status = 'pending'",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_ops_dispatches_confirmation_message ON ops_dispatches (confirmation_message_id) WHERE confirmation_message_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_ops_dispatches_status ON ops_dispatches (status, updated_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS ops_dispatch_items (
        dispatch_id TEXT NOT NULL REFERENCES ops_dispatches(id) ON DELETE CASCADE,
        item_key TEXT NOT NULL,
        position INTEGER NOT NULL,
        title TEXT NOT NULL,
        project_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (dispatch_id, item_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ops_dispatch_items_project ON ops_dispatch_items (project_id)",
    """
    CREATE TABLE IF NOT EXISTS ops_audit_log (
        id BIGSERIAL PRIMARY KEY,
        actor TEXT NOT NULL,
        session_id TEXT NOT NULL DEFAULT '',
        action TEXT NOT NULL,
        target_type TEXT NOT NULL DEFAULT '',
        target_id TEXT NOT NULL DEFAULT '',
        detail JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ops_audit_log_created ON ops_audit_log (created_at DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_ops_audit_log_action ON ops_audit_log (action, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_ops_audit_log_target ON ops_audit_log (target_type, target_id, id DESC)",
)

OPS_MANAGEMENT_DOWNGRADE: tuple[str, ...] = (
    "DROP TABLE IF EXISTS ops_audit_log",
    "DROP TABLE IF EXISTS ops_dispatch_items",
    "DROP TABLE IF EXISTS ops_dispatches",
    "DROP INDEX IF EXISTS idx_projects_tags",
    "ALTER TABLE projects DROP COLUMN IF EXISTS tags",
)

OPS_MANAGEMENT_TABLES: tuple[str, ...] = ("ops_dispatches", "ops_dispatch_items", "ops_audit_log")
