"""Replace the blackboard engine with the contract/observation/judgment engine.

Existing projects and their blackboard rows are removed by this revision; take a
database backup before upgrading.  Downgrade recreates the empty blackboard
tables so earlier revisions stay runnable, but it cannot restore the data.
"""

from alembic import op

from backend.foundation.schema import FOUNDATION_COMPATIBILITY_STATEMENTS, FOUNDATION_SCHEMA

revision = "20261212_0024"
down_revision = "20261210_0023"
branch_labels = None
depends_on = None

FOUNDATION_TABLES = (
    "foundation_judgments",
    "foundation_work",
    "foundation_observations",
    "foundation_items",
    "foundation_contracts",
)

BLACKBOARD_TABLES = (
    "intent_sources",
    "hints",
    "agent_links",
    "agents",
    "intents",
    "facts",
)

BLACKBOARD_DDL = (
    """
    CREATE TABLE IF NOT EXISTS facts (
        id TEXT NOT NULL,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        description TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (id, project_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS intents (
        id TEXT NOT NULL,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        to_fact_id TEXT,
        description TEXT NOT NULL,
        creator TEXT NOT NULL,
        worker TEXT,
        last_heartbeat_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL,
        concluded_at TIMESTAMPTZ,
        lease_owner TEXT,
        lease_token TEXT,
        lease_version BIGINT NOT NULL DEFAULT 0,
        lease_expires_at TIMESTAMPTZ,
        retry_count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (id, project_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_intents_claim ON intents(project_id, concluded_at, lease_expires_at, created_at)",
    """
    CREATE TABLE IF NOT EXISTS intent_sources (
        intent_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        fact_id TEXT NOT NULL,
        PRIMARY KEY (intent_id, project_id, fact_id),
        FOREIGN KEY (intent_id, project_id) REFERENCES intents(id, project_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS hints (
        id TEXT NOT NULL,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        content TEXT NOT NULL,
        creator TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (id, project_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agents (
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        role TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'idle',
        start_fact_id TEXT,
        created_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (project_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_links (
        id BIGSERIAL PRIMARY KEY,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        src TEXT NOT NULL,
        dst TEXT NOT NULL,
        kind TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL
    )
    """,
)


def upgrade() -> None:
    bind = op.get_bind()
    bind.exec_driver_sql("LOCK TABLE projects, competition_challenges, competition_runs IN ACCESS EXCLUSIVE MODE")
    populated = bind.exec_driver_sql(
        "SELECT EXISTS (SELECT FROM projects) OR EXISTS (SELECT FROM competition_runs) "
        "OR EXISTS (SELECT FROM competition_challenges)"
    ).scalar_one()
    if populated and op.get_context().config.attributes.get("allow_verified_0024_reset") is not True:
        raise RuntimeError(
            "0024 would erase project and competition history. Automatic upgrade stopped. "
            "Restore and verify a backup in isolation before authorizing an explicit reset."
        )
    for statement in (*FOUNDATION_COMPATIBILITY_STATEMENTS, *FOUNDATION_SCHEMA):
        op.execute(statement)
    op.execute("TRUNCATE competition_challenges, competition_runs CASCADE")
    op.execute("DELETE FROM projects")
    for table in BLACKBOARD_TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")


def downgrade() -> None:
    for statement in BLACKBOARD_DDL:
        op.execute(statement)
    for table in FOUNDATION_TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table}")
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS verdict")
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS task_engine")
