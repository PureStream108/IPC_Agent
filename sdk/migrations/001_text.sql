BEGIN;
SELECT pg_advisory_xact_lock(815263114);
CREATE SCHEMA IF NOT EXISTS ipc_sdk;
CREATE TABLE IF NOT EXISTS ipc_sdk.schema_version (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton), version integer NOT NULL
);
INSERT INTO ipc_sdk.schema_version(version) VALUES (1) ON CONFLICT DO NOTHING;
DO $$ BEGIN
    IF (SELECT version FROM ipc_sdk.schema_version) NOT IN (1, 2, 3, 4, 5) THEN
        RAISE EXCEPTION 'unsupported ipc_sdk schema version';
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS ipc_sdk.sessions (
    id uuid PRIMARY KEY, revision bigint NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now()
);
-- One row per complete turn. Never persist an unfinished response.
CREATE TABLE IF NOT EXISTS ipc_sdk.turns (
    session_id uuid NOT NULL REFERENCES ipc_sdk.sessions(id),
    revision bigint NOT NULL CHECK (revision > 0),
    prompt text NOT NULL, reply text NOT NULL,
    input_tokens bigint CHECK (input_tokens >= 0), output_tokens bigint CHECK (output_tokens >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(session_id,revision)
);
COMMIT;
