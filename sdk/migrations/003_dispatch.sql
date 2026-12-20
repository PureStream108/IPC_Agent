BEGIN;
SELECT pg_advisory_xact_lock(815263114);
DO $$ BEGIN
    IF (SELECT version FROM ipc_sdk.schema_version) = 2 THEN
        UPDATE ipc_sdk.schema_version SET version = 3;
    ELSIF (SELECT version FROM ipc_sdk.schema_version) NOT IN (3, 4, 5) THEN
        RAISE EXCEPTION 'unsupported ipc_sdk schema version';
    END IF;
END $$;

-- Shadow projection of the application's work items. One row per item: the
-- application keeps its own history table and remains the only writer of record.
CREATE TABLE IF NOT EXISTS ipc_sdk.work_items (
    scope_id text NOT NULL,
    item_key text NOT NULL,
    status text NOT NULL CHECK (status IN ('open', 'claimed', 'done', 'dropped')),
    question text NOT NULL DEFAULT '',
    delivery text NOT NULL DEFAULT '',
    member text NOT NULL DEFAULT '',
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    lease_owner text,
    lease_token text,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope_id, item_key)
);
CREATE INDEX IF NOT EXISTS work_items_by_status ON ipc_sdk.work_items(scope_id, status);

-- Append-only evidence and the verdict it produced.
CREATE TABLE IF NOT EXISTS ipc_sdk.observations (
    scope_id text NOT NULL,
    observation_id text NOT NULL,
    kind text NOT NULL,
    payload jsonb NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope_id, observation_id)
);
CREATE TABLE IF NOT EXISTS ipc_sdk.judgments (
    scope_id text NOT NULL,
    item_key text NOT NULL,
    verdict text NOT NULL,
    reason text NOT NULL DEFAULT '',
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope_id, item_key)
);
COMMIT;
