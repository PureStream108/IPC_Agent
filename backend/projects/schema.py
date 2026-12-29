from __future__ import annotations

PROJECT_SCHEMA = (
    "ALTER TABLE IF EXISTS projects ADD COLUMN IF NOT EXISTS priority INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE IF EXISTS projects ADD COLUMN IF NOT EXISTS queued_at TIMESTAMPTZ",
    "CREATE INDEX IF NOT EXISTS idx_projects_queue_order ON projects (priority DESC, created_at ASC) WHERE queued_at IS NOT NULL",
)

PROJECT_RECORDS = (
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS archive_uid TEXT",
    "ALTER TABLE projects ALTER COLUMN archive_uid SET DEFAULT gen_random_uuid()::text",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS ended_at TIMESTAMPTZ",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS create_request TEXT",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS create_digest TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_project_create_request ON projects(create_request) WHERE create_request IS NOT NULL",
    "ALTER TABLE attachments ADD COLUMN IF NOT EXISTS upload_request TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_attachment_request ON attachments(project_id,upload_request) WHERE upload_request IS NOT NULL",
    """
    UPDATE projects SET ended_at = COALESCE(flag_verified_at, updated_at)
    WHERE ended_at IS NULL AND status IN ('parked','solved','completed','stopped','timeout','infra_error','failed')
    """,
    """
    CREATE OR REPLACE FUNCTION ipc_project_ended_at() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.status IN ('parked','solved','completed','stopped','timeout','infra_error','failed') THEN
            IF TG_OP = 'INSERT' OR OLD.ended_at IS NULL THEN
                NEW.ended_at := COALESCE(NEW.flag_verified_at, clock_timestamp());
            END IF;
        ELSE
            NEW.ended_at := NULL;
        END IF;
        RETURN NEW;
    END $$
    """,
    """
    CREATE OR REPLACE TRIGGER ipc_project_end BEFORE INSERT OR UPDATE OF status ON projects
    FOR EACH ROW EXECUTE FUNCTION ipc_project_ended_at()
    """,
)
