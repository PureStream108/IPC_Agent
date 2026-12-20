BEGIN;
SELECT pg_advisory_xact_lock(815263114);
DO $$ BEGIN
    IF (SELECT version FROM ipc_sdk.schema_version) = 3 THEN
        UPDATE ipc_sdk.schema_version SET version = 4;
    ELSIF (SELECT version FROM ipc_sdk.schema_version) NOT IN (4, 5) THEN
        RAISE EXCEPTION 'unsupported ipc_sdk schema version';
    END IF;
END $$;

-- Work leases need an expiry so a crashed host loses its claim by time alone.
ALTER TABLE ipc_sdk.work_items ADD COLUMN IF NOT EXISTS lease_expires_at timestamptz;

-- Scoped single-writer arbitration. Taking a lease over bumps the epoch, which
-- fences any older holder even if it is still running.
CREATE TABLE IF NOT EXISTS ipc_sdk.engine_leases (
    scope_id text PRIMARY KEY,
    owner text NOT NULL,
    epoch bigint NOT NULL DEFAULT 1,
    expires_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
COMMIT;
