from __future__ import annotations

PROJECT_SCHEMA = (
    "ALTER TABLE IF EXISTS projects ADD COLUMN IF NOT EXISTS priority INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE IF EXISTS projects ADD COLUMN IF NOT EXISTS queued_at TIMESTAMPTZ",
    "CREATE INDEX IF NOT EXISTS idx_projects_queue_order ON projects (priority DESC, created_at ASC) WHERE queued_at IS NOT NULL",
)
