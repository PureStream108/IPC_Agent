"""Anchor the starvation clock to the first time the run saw a challenge.

ready_at lives in challenge metadata and platform sync can rewrite it, which
leaves value_density's aging term at zero. first_seen_at is written once at
registration and never touched again.
"""

from alembic import op

revision = "20261113_0017"
down_revision = "20261025_0016"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "ALTER TABLE competition_challenges "
        "ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMPTZ"
    )
    op.execute(
        """
        UPDATE competition_challenges
           SET first_seen_at = CASE
                 WHEN metadata->>'ready_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}'
                 THEN (metadata->>'ready_at')::timestamptz
                 ELSE COALESCE(first_assigned_at, now())
               END
         WHERE first_seen_at IS NULL
        """
    )


def downgrade():
    op.execute("ALTER TABLE competition_challenges DROP COLUMN IF EXISTS first_seen_at")
