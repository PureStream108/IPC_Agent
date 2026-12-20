"""Keep advisor request history while allowing a fresh stall episode after outcomes

Revision ID: 20261219_0028
Revises: 20261219_0027
"""

from alembic import op

revision = "20261219_0028"
down_revision = "20261219_0027"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.execute("ALTER TABLE advisor_requests DROP CONSTRAINT IF EXISTS advisor_requests_project_id_worker_slot_reason_episode_key")
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_advisor_requests_live ON advisor_requests(project_id, worker_slot, reason, episode) WHERE status IN ('pending', 'running', 'failed')")

def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_advisor_requests_live")
    op.execute("ALTER TABLE advisor_requests ADD CONSTRAINT advisor_requests_project_id_worker_slot_reason_episode_key UNIQUE (project_id, worker_slot, reason, episode)")
