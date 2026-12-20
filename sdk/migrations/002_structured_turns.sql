BEGIN;
SELECT pg_advisory_xact_lock(815263114);
-- Structured turns (system/tool parts) reuse the reserved messages column.
-- NULL keeps the legacy prompt/reply projection working unchanged.
DO $$ BEGIN
    IF (SELECT version FROM ipc_sdk.schema_version) = 1 THEN
        ALTER TABLE ipc_sdk.turns ADD COLUMN IF NOT EXISTS messages jsonb;
        UPDATE ipc_sdk.schema_version SET version = 2;
    ELSIF (SELECT version FROM ipc_sdk.schema_version) NOT IN (2, 3, 4, 5) THEN
        RAISE EXCEPTION 'unsupported ipc_sdk schema version';
    END IF;
END $$;
COMMIT;
