"""The upgrade path from an old schema to the current Alembic head.

These cases drive Alembic against real PostgreSQL state, because a migration is
the only place where a deployed history can be silently lost: a backfill that
skips a row, a re-pointed foreign key or a revision that aborts halfway is
invisible to a mocked ``op``.

Two decisions keep the cost bounded without weakening a check:

* Each case owns a schema (``search_path``) instead of a database. The
  isolation is the same - unqualified DDL resolves inside the schema, exactly
  as the per-worker test schema already relies on - while ``DROP SCHEMA``
  avoids the checkpoint that ``DROP DATABASE ... WITH FORCE`` performs. On a
  loaded runner that checkpoint measured between 3 and 100 seconds per case.
* Every historical row the revisions have to observe is seeded into one
  schema before one upgrade run. The three scenarios that start at
  ``20260925_0008`` used to create a database each and replay the same 17
  revisions to head; they now share that upgrade and scope their assertions
  to the rows they seeded.

The end of the file pins the per-worker schema harness (tests/conftest.py) the
whole database suite depends on: one migrated schema per worker, TRUNCATE
between cases, and a pool teardown that fails instead of leaking.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg import connect

from tests.support.postgres import (
    assert_no_connections,
    create_schema,
    drop_schema,
    reset_schema,
    schema_dsn,
)

pytestmark = pytest.mark.postgres

FIRST_REVISION = "20260807_0002"
COMPETITION_REVISION = "20260925_0008"


def _head_revision(config: Config) -> str:
    """The single head of the migration graph.

    Asserting against this rather than a literal id keeps the test about "an
    old database reaches head" instead of about which revision is current, and
    fails loudly if the graph ever grows a second head.
    """
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1, f"migration graph has multiple heads: {heads}"
    return heads[0]


@contextmanager
def _schema_at(postgres_test_dsn: str, monkeypatch, revision: str):
    """Yield a DSN and Alembic config for a schema migrated to ``revision``."""
    schema = "ipc_upgrade_" + uuid.uuid4().hex[:10]
    create_schema(postgres_test_dsn, schema)
    try:
        dsn = schema_dsn(postgres_test_dsn, schema)
        monkeypatch.setenv("IPC_DATABASE_URL", dsn)
        config = Config("alembic.ini")
        # The attribute is what env.py reads; sqlalchemy.url stays the ini
        # default so the schema-qualified DSN's percent-encoded query never
        # reaches configparser.
        config.attributes["ipc_database_url"] = dsn
        command.upgrade(config, revision)
        yield dsn, config
    finally:
        drop_schema(postgres_test_dsn, schema)


def test_old_revision_upgrades_forward_and_keeps_legacy_rows(
    postgres_test_dsn, monkeypatch
):
    """A row written before the later revisions still exists at head."""
    with _schema_at(postgres_test_dsn, monkeypatch, FIRST_REVISION) as (dsn, config):
        with connect(dsn) as connection:
            connection.execute(
                """INSERT INTO workflows
                   (id,source,name,spec_json,spec_digest,created_at,updated_at)
                   VALUES ('legacy-workflow','legacy','Legacy','{}','legacy-digest',now(),now())"""
            )
            connection.commit()

        command.upgrade(config, "head")

        with connect(dsn) as connection:
            workflow = connection.execute(
                "SELECT id,name FROM workflows WHERE id='legacy-workflow'"
            ).fetchone()
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname=current_schema()"
                ).fetchall()
            }
            revision = connection.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchone()[0]

        assert workflow == ("legacy-workflow", "Legacy")
        assert {
            "competition_runs",
            "competition_challenges",
            "competition_sessions",
            "competition_artifacts",
            "competition_run_observations",
            "agent_sessions",
            "agent_session_writers",
            "agent_events",
            "agent_turns",
            "agent_compactions",
            "agent_jobs",
        }.issubset(tables)
        assert revision == _head_revision(config)


def _seed_competition_history(connection) -> None:
    """Seed every legacy competition shape the later revisions must handle.

    The scenarios share one run, because uq_competition_one_active permits a
    single live run; they keep separate challenges, sessions and members so the
    shared upgrade cannot blur which row proves which behaviour.
    """
    connection.execute(
        """INSERT INTO workflows
           (id,source,name,spec_json,spec_digest,created_at,updated_at)
           VALUES ('wf','legacy','WF','{}','digest',now(),now())"""
    )
    connection.execute(
        """INSERT INTO competition_runs
           (id,workflow_id,identity_key,idempotency_key,config_snapshot,status)
           VALUES ('run','wf','platform/game/team','idem','{}','running')"""
    )
    # Scenario A: three active sessions on one task; only the live-assignment
    # seat may survive the one-active-root-session rule introduced by 0009.
    connection.execute(
        """INSERT INTO competition_challenges
           (id,identity_key,external_id,run_id,state,first_assigned_at,deadline_at)
           VALUES ('chal','platform/game/team','1','run','solving',
                   now(),now()+interval '5 hours')"""
    )
    connection.execute(
        "INSERT INTO competition_run_challenges (run_id,challenge_id) "
        "VALUES ('run','chal')"
    )
    connection.execute(
        """INSERT INTO competition_sessions
           (id,run_id,challenge_id,member,state,next_sequence,created_at)
           VALUES ('sess-live','run','chal','amber','active',1,
                   now()-interval '30 minutes'),
                  ('sess-stale','run','chal','agate','active',1,
                   now()-interval '10 minutes'),
                  ('sess-newest','run','chal','topaz','active',1, now())"""
    )
    connection.execute(
        """INSERT INTO competition_assignments
           (id,run_id,challenge_id,session_id,member,role,position,
            lease_owner,lease_expires_at)
           VALUES ('a-live','run','chal','sess-live','amber','primary',1,
                   'worker-1',now()+interval '60 seconds'),
                  ('a-expired','run','chal','sess-stale','agate','helper',2,
                   'worker-2',now()-interval '10 minutes')"""
    )
    # Scenario B: the legacy kind column had no CHECK, so unknown kinds exist.
    connection.execute(
        """INSERT INTO competition_sessions (id,run_id,member,next_sequence)
           VALUES ('sess-kinds','run','amber',4)"""
    )
    connection.execute(
        """INSERT INTO competition_session_events
           (session_id,sequence,event_key,kind,payload)
           VALUES ('sess-kinds',1,'e1','member_thought','{"text":"hmm"}'::jsonb),
                  ('sess-kinds',2,'e2','difficulty_report','{"score":3}'::jsonb),
                  ('sess-kinds',3,'e3','tool_call','{"id":"c1"}'::jsonb)"""
    )
    # Scenario C: the full set of child tables on its own challenge, so the
    # backfill and the 0024 cleanup are both observable.
    connection.execute(
        """INSERT INTO competition_challenges
           (id,identity_key,external_id,run_id,state,first_assigned_at,deadline_at)
           VALUES ('chal-history','platform/game/team','2','run','solving',
                   now(),now()+interval '5 hours')"""
    )
    connection.execute(
        "INSERT INTO competition_run_challenges (run_id,challenge_id) "
        "VALUES ('run','chal-history')"
    )
    connection.execute(
        """INSERT INTO competition_sessions
           (id,run_id,challenge_id,member,next_sequence)
           VALUES ('sess-history','run','chal-history','sapphire',3)"""
    )
    connection.execute(
        """INSERT INTO competition_session_events
           (session_id,sequence,event_key,kind,payload)
           VALUES ('sess-history',1,'session:user:initial','provider_messages',
                   '{"messages":[{"role":"user","content":"start"}]}'::jsonb),
                  ('sess-history',2,'compact:1','context_compacted',
                   '{"summary":"legacy summary","messages":[]}'::jsonb)"""
    )
    connection.execute(
        """INSERT INTO competition_assignments
           (id,run_id,challenge_id,session_id,member,role,position,
            lease_owner,lease_expires_at)
           VALUES ('assign-history','run','chal-history',
                   'sess-history','sapphire','primary',1,
                   'worker',now()+interval '60 seconds')"""
    )
    connection.execute(
        """INSERT INTO competition_submissions
           (id,challenge_id,run_id,session_id,member,candidate,candidate_hash,
            evidence,instance_generation,status)
           VALUES ('sub-history','chal-history','run','sess-history',
                   'sapphire','flag{x}','hash','evidence',0,'correct')"""
    )
    connection.execute(
        """INSERT INTO competition_wp_jobs (challenge_id,run_id,member,session_id)
           VALUES ('chal-history','run','sapphire','sess-history')"""
    )
    connection.execute(
        "INSERT INTO competition_message_cursors (session_id,sequence) "
        "VALUES ('sess-history',7)"
    )
    connection.execute(
        """INSERT INTO competition_artifacts
           (challenge_id,path,sha256,size_bytes,updated_by_session)
           VALUES ('chal-history','shared/a.txt','sha',12,'sess-history')"""
    )


def _assert_live_seat_survives_supersede(connection) -> None:
    """Scenario A: the session holding an unreleased lease is the survivor."""
    states = dict(
        connection.execute(
            "SELECT id,state FROM agent_sessions WHERE id IN "
            "('sess-live','sess-stale','sess-newest') ORDER BY id"
        ).fetchall()
    )
    notes = connection.execute(
        """SELECT session_id, payload->>'status', payload->>'had_live_assignment'
           FROM agent_events
           WHERE event_key='migration:20260929_0009:superseded'
             AND session_id IN ('sess-live','sess-stale','sess-newest')
           ORDER BY session_id"""
    ).fetchall()
    sequences = dict(
        connection.execute(
            "SELECT id,next_sequence FROM agent_sessions WHERE id IN "
            "('sess-live','sess-stale') ORDER BY id"
        ).fetchall()
    )

    assert states == {
        "sess-live": "active",
        "sess-newest": "superseded",
        "sess-stale": "superseded",
    }
    assert notes == [
        ("sess-newest", "superseded_by_migration", "false"),
        ("sess-stale", "superseded_by_migration", "false"),
    ]
    assert sequences["sess-stale"] == 2
    assert sequences["sess-live"] == 1


def _assert_unknown_event_kinds_survive(connection) -> None:
    """Scenario B: an unknown kind becomes status with its name in the payload."""
    rows = connection.execute(
        """SELECT sequence, kind, payload->>'legacy_kind', payload->'payload'
           FROM agent_events WHERE session_id='sess-kinds' ORDER BY sequence"""
    ).fetchall()

    assert rows[0] == (1, "status", "member_thought", {"text": "hmm"})
    assert rows[1] == (2, "status", "difficulty_report", {"score": 3})
    assert rows[2][:3] == (3, "tool_call", None)


def _assert_history_backfill_and_cleanup(connection) -> None:
    """Scenario C: the transcript is backfilled, then 0024 drops the legacy rows."""
    session = connection.execute(
        "SELECT id,kind,task_key,state,next_sequence FROM agent_sessions "
        "WHERE id='sess-history'"
    ).fetchone()
    events = connection.execute(
        "SELECT sequence,kind FROM agent_events "
        "WHERE session_id='sess-history' ORDER BY sequence"
    ).fetchall()
    compaction = connection.execute(
        """SELECT up_to_sequence, summary->>'text', summary->>'legacy'
           FROM agent_compactions WHERE session_id='sess-history'"""
    ).fetchone()
    writer = connection.execute(
        "SELECT owner,epoch FROM agent_session_writers "
        "WHERE session_id='sess-history'"
    ).fetchone()
    children = connection.execute(
        """SELECT s.id, sub.id, wp.challenge_id, cur.sequence, art.path
           FROM agent_sessions s
           JOIN competition_assignments a ON a.session_id=s.id
           JOIN competition_submissions sub ON sub.session_id=s.id
           JOIN competition_wp_jobs wp ON wp.session_id=s.id
           JOIN competition_message_cursors cur ON cur.session_id=s.id
           JOIN competition_artifacts art ON art.updated_by_session=s.id
           WHERE s.id='sess-history'"""
    ).fetchone()
    legacy_kept = connection.execute(
        "SELECT count(*) FROM competition_session_events "
        "WHERE session_id='sess-history'"
    ).fetchone()[0]
    member_pinning = connection.execute(
        """SELECT count(*) FROM pg_constraint
           WHERE conrelid='competition_assignments'::regclass AND contype='f'
             AND confrelid='competition_sessions'::regclass"""
    ).fetchone()[0]

    assert session == (
        "sess-history",
        "competition",
        "competition:run:chal-history",
        "active",
        3,
    )
    assert events == [(1, "provider_messages"), (2, "context_compacted")]
    assert compaction == (2, "legacy summary", "true")
    assert writer == ("worker", 1)
    assert children is None, "0024 drops every pre-existing competition row"
    assert legacy_kept == 0
    assert member_pinning == 0


def test_competition_history_from_an_old_revision_upgrades_to_head(
    postgres_test_dsn, monkeypatch
):
    """One upgrade covers the seat, enum and backfill scenarios at 0008."""
    with _schema_at(
        postgres_test_dsn, monkeypatch, COMPETITION_REVISION
    ) as (dsn, config):
        with connect(dsn) as connection:
            _seed_competition_history(connection)
            connection.commit()

        with pytest.raises(RuntimeError, match="0024 would erase"):
            command.upgrade(config, "head")
        with connect(dsn) as connection:
            assert connection.execute("SELECT count(*) FROM competition_runs").fetchone()[0] > 0
        config.attributes["allow_verified_0024_reset"] = True
        command.upgrade(config, "head")

        with connect(dsn) as connection:
            _assert_live_seat_survives_supersede(connection)
            _assert_unknown_event_kinds_survive(connection)
            _assert_history_backfill_and_cleanup(connection)
            assert connection.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchone()[0] == _head_revision(config)


# --- the per-worker schema harness every database test builds on ---


def test_worker_schema_is_a_migrated_database(postgres_worker_schema):
    """The shared schema is a normal database at the single migration head."""
    with psycopg.connect(postgres_worker_schema["dsn"]) as connection:
        revision = connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()[0]
        schema = connection.execute("SELECT current_schema()").fetchone()[0]
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT tablename FROM pg_tables "
                "WHERE schemaname = current_schema()"
            ).fetchall()
        }

    heads = ScriptDirectory.from_config(Config("alembic.ini")).get_heads()
    assert heads == [revision], f"schema is at {revision}, graph heads are {heads}"
    assert schema == postgres_worker_schema["schema"]
    assert {"agent_sessions", "competition_runs", "projects", "settings"} <= tables


def test_reset_schema_empties_rows_and_restores_seeded_singletons(
    postgres_worker_schema,
):
    """Between tests the reset clears data, sequences and seed rows."""
    dsn = postgres_worker_schema["dsn"]
    with psycopg.connect(dsn) as connection:
        connection.execute(
            "INSERT INTO workflows "
            "(id,source,name,spec_json,spec_digest,created_at,updated_at) "
            "VALUES ('isolation-wf','test','test','{}','digest',now(),now())"
        )
        connection.execute(
            "UPDATE counters SET value = 7 WHERE name = 'project'"
        )
        # An emptied table must not keep handing out advanced identities.
        connection.execute("SELECT nextval('audit_events_id_seq')")
        connection.execute("SELECT nextval('audit_events_id_seq')")

    reset_schema(dsn, postgres_worker_schema["tables"])

    with psycopg.connect(dsn) as connection:
        assert connection.execute(
            "SELECT count(*) FROM workflows"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone() is not None
        assert connection.execute(
            "SELECT value FROM counters WHERE name = 'project'"
        ).fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM settings").fetchone()[0] == 1
        assert connection.execute(
            "SELECT value FROM mem_counter WHERE name = 'memory'"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT last_value, is_called FROM audit_events_id_seq"
        ).fetchone() == (1, False)
        assert connection.execute(
            "SELECT nextval('audit_events_id_seq')"
        ).fetchone()[0] == 1


def test_unclosed_connection_is_reported(postgres_worker_schema):
    """A connection the test forgot to close fails the suite, not the next test."""
    connection = psycopg.connect(postgres_worker_schema["dsn"], autocommit=True)
    try:
        with pytest.raises(AssertionError, match="retained connections"):
            assert_no_connections(
                postgres_worker_schema["base"],
                postgres_worker_schema["schema"],
                timeout=0,
            )
    finally:
        connection.close()
