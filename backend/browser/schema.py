"""Idempotent DDL for Edge browser collaboration tables."""

BROWSER_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS browser_pair_codes (
        code_hash TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        owner_hash TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        used_at TIMESTAMPTZ,
        attempts INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_browser_pair_codes_session ON browser_pair_codes(session_id, expires_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS browser_connections (
        id TEXT PRIMARY KEY,
        token_hash TEXT NOT NULL UNIQUE,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        owner_hash TEXT NOT NULL,
        label TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'active'
            CHECK (status IN ('active', 'paused', 'disconnected', 'revoked')),
        created_at TIMESTAMPTZ NOT NULL,
        last_seen_at TIMESTAMPTZ,
        paused_at TIMESTAMPTZ,
        disconnected_at TIMESTAMPTZ,
        revoked_at TIMESTAMPTZ
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_browser_connections_live ON browser_connections(session_id) WHERE status <> 'revoked'",
    """
    CREATE TABLE IF NOT EXISTS browser_tabs (
        connection_id TEXT NOT NULL REFERENCES browser_connections(id) ON DELETE CASCADE,
        tab_id INTEGER NOT NULL,
        origin TEXT NOT NULL,
        url_path TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        authorized_at TIMESTAMPTZ NOT NULL,
        last_seen_at TIMESTAMPTZ NOT NULL,
        refs JSONB NOT NULL DEFAULT '{}'::jsonb,
        refs_snapshot_id TEXT,
        refs_at TIMESTAMPTZ,
        PRIMARY KEY (connection_id, tab_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS browser_commands (
        id TEXT PRIMARY KEY,
        connection_id TEXT NOT NULL REFERENCES browser_connections(id) ON DELETE CASCADE,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        tab_id INTEGER,
        kind TEXT NOT NULL
            CHECK (kind IN ('read', 'screenshot', 'scroll', 'click', 'fill')),
        payload JSONB NOT NULL DEFAULT '{}'::jsonb,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'leased', 'succeeded', 'failed', 'expired', 'cancelled')),
        result JSONB,
        error TEXT,
        error_code TEXT,
        lease_token TEXT,
        lease_expires_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        leased_at TIMESTAMPTZ,
        finished_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_browser_commands_connection ON browser_commands(connection_id, status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_browser_commands_session ON browser_commands(session_id, created_at DESC)",
)
