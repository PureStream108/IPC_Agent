BEGIN;
SELECT pg_advisory_xact_lock(815263114);
DO $$ BEGIN
    IF (SELECT version FROM ipc_sdk.schema_version) = 4 THEN
        UPDATE ipc_sdk.schema_version SET version = 5;
    ELSIF (SELECT version FROM ipc_sdk.schema_version) <> 5 THEN
        RAISE EXCEPTION 'unsupported ipc_sdk schema version';
    END IF;
END $$;

-- One row per working seat. session_ref survives a handoff so the replacement
-- worker continues the same conversation; epoch fences the worker it replaced.
CREATE TABLE IF NOT EXISTS ipc_sdk.seats (
    scope_id text NOT NULL,
    seat_key text NOT NULL,
    role text NOT NULL DEFAULT 'primary',
    owner text NOT NULL,
    epoch bigint NOT NULL DEFAULT 1,
    session_ref text,
    expires_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope_id, seat_key)
);
COMMIT;
