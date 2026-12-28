from __future__ import annotations

import os
import time
import uuid
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pytest
from alembic.config import Config
from psycopg import connect
from psycopg.sql import SQL, Identifier, Literal

# Rows the schema contract seeds once. Truncating a reused worker schema has
# to put them back so the next test starts from the state a fresh migration
# leaves behind.
RESEED_STATEMENTS = (
    "INSERT INTO settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING",
    "INSERT INTO counters (name, value) VALUES ('project', 0) ON CONFLICT (name) DO NOTHING",
    "INSERT INTO mem_counter (name, value) VALUES ('memory', 0) ON CONFLICT (name) DO NOTHING",
)


def dsn_for_database(base: str, database: str) -> str:
    parsed = urlsplit(base)
    if parsed.scheme not in {"postgresql", "postgres"} or not parsed.netloc:
        raise ValueError("IPC_TEST_DATABASE_URL must be a PostgreSQL URL")
    return urlunsplit((parsed.scheme, parsed.netloc, f"/{database}", parsed.query, ""))


def fresh_database(monkeypatch, prefix: str):
    """Create a throwaway database and an Alembic config pointed at it."""
    base = os.environ.get("IPC_TEST_DATABASE_URL", "").strip()
    if not base:
        pytest.skip("set IPC_TEST_DATABASE_URL to run PostgreSQL integration tests")
    database_name = f"{prefix}_{uuid.uuid4().hex[:12]}"
    maintenance = dsn_for_database(base, "postgres")
    target = dsn_for_database(base, database_name)
    with connect(maintenance, autocommit=True) as connection:
        connection.execute(SQL("CREATE DATABASE {} ").format(Identifier(database_name)))
    monkeypatch.setenv("IPC_DATABASE_URL", target)
    config = Config("alembic.ini")
    config.attributes["ipc_database_url"] = target
    config.set_main_option("sqlalchemy.url", target)
    return target, maintenance, database_name, config


def drop_database(maintenance: str, database_name: str) -> None:
    with connect(maintenance, autocommit=True) as connection:
        connection.execute(
            SQL("DROP DATABASE {} WITH (FORCE)").format(Identifier(database_name))
        )


def schema_dsn(base: str, schema: str) -> str:
    """A DSN confined to one schema and tagged for the connection-leak check."""
    parsed = urlsplit(base)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["options"] = f"-csearch_path={schema}"
    query["application_name"] = schema
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def create_schema(base: str, schema: str) -> None:
    with connect(base, autocommit=True) as connection:
        connection.execute(SQL("CREATE SCHEMA {}").format(Identifier(schema)))


def drop_schema(base: str, schema: str) -> None:
    with connect(base, autocommit=True) as connection:
        connection.execute(SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(Identifier(schema)))


def migrate(dsn: str) -> None:
    """Bring one database or schema to the single Alembic head."""
    from alembic import command

    config = Config("alembic.ini")
    # The attribute is what env.py reads; sqlalchemy.url stays the ini default so
    # a schema-qualified DSN's percent-encoded query never hits configparser.
    config.attributes["ipc_database_url"] = dsn
    command.upgrade(config, "head")


def table_names(dsn: str) -> list[str]:
    """Every table in the connection's schema, minus Alembic's bookkeeping."""
    with connect(dsn, autocommit=True) as connection:
        rows = connection.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema() ORDER BY tablename"
        ).fetchall()
    return [name for (name,) in rows if name != "alembic_version"]


def _populated_tables(connection, tables: list[str]) -> list[str]:
    if not tables:
        return []
    query = SQL(" UNION ALL ").join(
        SQL("SELECT {} AS name, count(*) AS total FROM {}").format(
            Literal(name), Identifier(name)
        )
        for name in tables
    )
    return [name for name, total in connection.execute(query).fetchall() if total]


def _reset_after_truncate(connection) -> None:
    connection.execute(
        "SELECT setval(format('%I.%I', schemaname, sequencename)::regclass, start_value, false) "
        "FROM pg_sequences WHERE schemaname = current_schema()"
    )
    for statement in RESEED_STATEMENTS:
        connection.execute(statement)


def reset_schema(dsn: str, tables: list[str]) -> None:
    """Empty a reused schema between tests without replaying migrations.

    Test tables are small, so deleting rows in one transaction is far cheaper
    than TRUNCATE's per-table file replacement.  Discovery uses one query for
    all tables; replica mode skips foreign-key checks while every populated
    table is cleared, then sequences and the migration seed rows are restored.
    A role without superuser rights falls back to the TRUNCATE path.
    """
    with connect(dsn, autocommit=True) as connection:
        delete_sql = "DO $ipc_reset$ BEGIN " + " ".join(
            'DELETE FROM "{}";'.format(name.replace('"', '""')) for name in tables
        ) + " END $ipc_reset$"
        try:
            with connection.transaction():
                connection.execute("SET LOCAL session_replication_role = replica")
                if tables:
                    connection.execute(delete_sql)
                _reset_after_truncate(connection)
        except Exception as error:
            if getattr(error, "sqlstate", None) != "42501":
                raise
            populated = _populated_tables(connection, tables)
            with connection.transaction():
                if populated:
                    connection.execute(
                        SQL("TRUNCATE TABLE {} CASCADE").format(
                            SQL(", ").join(Identifier(name) for name in populated)
                        )
                    )
                _reset_after_truncate(connection)


def assert_no_connections(dsn: str, schema: str, timeout: float = 1.0) -> None:
    """Fail when a test leaves a pooled connection behind.

    A closed pool releases its sockets synchronously, so the short retry only
    absorbs the server-side bookkeeping lag that caught earlier suites out.
    """
    deadline = time.monotonic() + timeout
    while True:
        with connect(dsn, autocommit=True) as connection:
            remaining = connection.execute(
                "SELECT pid, state FROM pg_stat_activity WHERE application_name = %s",
                (schema,),
            ).fetchall()
        if not remaining or time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    assert not remaining, (
        f"test schema {schema} retained connections after pool teardown: {remaining}"
    )
