"""worker-owned loop state, advisory inbox and diamond observations

Revision ID: 20261219_0027
Revises: 20261215_0026
"""

from alembic import op

from backend.workers.schema import WORKER_SCHEMA

revision = "20261219_0027"
down_revision = "20261215_0026"
branch_labels = None
depends_on = None

_TABLES = (
    "diamond_compactions", "diamond_checkpoints", "diamond_journal", "diamond_observers",
    "worker_events", "worker_inbox", "advisor_briefs", "advisor_requests",
    "project_state_history", "project_state", "worker_attempts", "worker_observation_links",
    "worker_outcomes", "worker_turns", "worker_bootstraps", "worker_states", "worker_runs",
)

def upgrade() -> None:
    for statement in WORKER_SCHEMA:
        op.execute(statement)

def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")