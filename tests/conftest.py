from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _default_start_mode_for_tests(request, monkeypatch):
    """Existing suites describe the CTF/competition dispatch baseline.

    In production START_MODE defaults to Pentest (per normalize_start_mode).
    Pin the historical suite to ctf unless a test sets START_MODE itself.
    The start-mode unit test must still observe the unprefixed environment.
    """
    if "test_start_mode" in getattr(request.module, "__name__", ""):
        return
    if "START_MODE" not in os.environ:
        monkeypatch.setenv("START_MODE", "ctf")


def _native_pg_ctl() -> str | None:
    """Locate a usable pg_ctl for the pytest-postgresql managed cluster."""
    if importlib.util.find_spec("pytest_postgresql") is None:
        return None
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return None
    configured = os.environ.get("IPC_TEST_POSTGRES_EXECUTABLE") or shutil.which("pg_ctl")
    if configured and Path(configured).is_file():
        return configured
    pg_config = shutil.which("pg_config")
    if pg_config:
        try:
            result = subprocess.run(
                [pg_config, "--bindir"], capture_output=True, text=True, timeout=5, check=True
            )
        except (subprocess.SubprocessError, OSError):
            return None
        executable = Path(result.stdout.strip()) / ("pg_ctl.exe" if os.name == "nt" else "pg_ctl")
        if executable.is_file():
            return str(executable)
    return None


NATIVE_PG_CTL = _native_pg_ctl()
if NATIVE_PG_CTL:
    from pytest_postgresql.factories import postgresql_proc

    ipc_postgresql_proc = postgresql_proc(
        executable=NATIVE_PG_CTL, host="127.0.0.1", port=None, user="postgres", dbname="ipc_test_native"
    )


@pytest.fixture(scope="session")
def postgres_test_dsn(request):
    """A PostgreSQL DSN for database-backed tests.

    A configured IPC_TEST_DATABASE_URL always wins; otherwise a managed native
    cluster is started once per session. Tests that need a database carry the
    "postgres" marker, and the whole run fails collection with
    --require-postgres when neither is available (see CI).
    """
    configured = os.environ.get("IPC_TEST_DATABASE_URL", "").strip()
    if configured:
        yield configured
        return
    if NATIVE_PG_CTL is None:
        pytest.skip("install native PostgreSQL or set IPC_TEST_DATABASE_URL")
    process = request.getfixturevalue("ipc_postgresql_proc")
    from urllib.parse import quote

    password = f":{quote(process.password, safe='')}" if process.password else ""
    dsn = (
        f"postgresql://{quote(process.user, safe='')}{password}@"
        f"{process.host}:{process.port}/"
        f"{getattr(process, 'maintenance_dbname', 'postgres')}"
    )
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("IPC_TEST_DATABASE_URL", dsn)
        yield dsn


@pytest.fixture(scope="session")
def postgres_worker_schema(postgres_test_dsn):
    """One migrated schema per worker, shared by all of its database tests.

    Every database test used to create its own schema and replay all Alembic
    migrations, which dominated the suite's runtime. The schema is migrated
    once per worker instead; per-test isolation comes from reset_schema().
    """
    # Imported here, not at module scope: every worker imports this file even
    # for database-free runs, and alembic/sqlalchemy are only needed by the
    # handful of tests that carry the postgres marker.
    from tests.support.postgres import (
        create_schema,
        drop_schema,
        migrate,
        schema_dsn,
        table_names,
    )

    schema = "ipc_test_" + uuid.uuid4().hex[:12]
    dsn = schema_dsn(postgres_test_dsn, schema)
    create_schema(postgres_test_dsn, schema)
    try:
        migrate(dsn)
        from backend.persistence.database import Database

        # The schema was just migrated to the contract alembic head, so the DDL
        # self-check would only replay idempotent statements on every worker.
        Database(dsn, min_size=1, max_size=2).configure(skip_if_migrated=True).close()
        yield {
            "base": postgres_test_dsn,
            "dsn": dsn,
            "schema": schema,
            "tables": table_names(dsn),
        }
    finally:
        drop_schema(postgres_test_dsn, schema)


@pytest.fixture(autouse=True)
def allow_local_sandbox(monkeypatch):
    """Tests run without containers, so they opt into the host-backed sandbox.

    Production refuses sandbox_backend: local unless this flag is set, which
    keeps solver commands inside the task container. See
    tests/sandbox/test_command_guard.py for that guard.
    """
    monkeypatch.setenv("IPC_ALLOW_LOCAL_SANDBOX", "1")
    monkeypatch.delenv("IPC_ARTIFACT_ROOT", raising=False)


def pytest_addoption(parser):
    parser.addoption(
        "--require-postgres",
        action="store_true",
        default=False,
        help="fail instead of skipping when PostgreSQL is unavailable",
    )


def pytest_collection_modifyitems(config, items) -> None:
    has_database = (
        bool(os.environ.get("IPC_TEST_DATABASE_URL", "").strip()) or NATIVE_PG_CTL is not None
    )
    if config.getoption("--require-postgres") and not has_database:
        raise pytest.UsageError(
            "PostgreSQL integration is required: set IPC_TEST_DATABASE_URL or install native PostgreSQL"
        )
    if has_database:
        return
    unavailable = pytest.mark.skip(
        reason="install native PostgreSQL or set IPC_TEST_DATABASE_URL"
    )
    for item in items:
        if item.get_closest_marker("postgres") is not None:
            item.add_marker(unavailable)


@pytest.fixture(autouse=True)
def fast_password_hashing(monkeypatch):
    """Keep the administrator KDF at test speed.

    Production derives 600k PBKDF2 rounds per password; every client fixture
    would pay that cost for a hash no test inspects. 100k is the floor the
    loader itself accepts, so credentials still validate across instances and
    login tests keep their real code path.
    """
    from backend.auth import manager as auth_manager

    monkeypatch.setattr(auth_manager, "_PASSWORD_ITERATIONS", 100_000)


@pytest.fixture(autouse=True)
def isolated_postgres(request, monkeypatch):
    """Give every database-backed test a clean, already-migrated schema.

    The worker schema is created and migrated once (postgres_worker_schema);
    this fixture empties its data before the test and closes any pool the test
    opened, so a leak fails here instead of contaminating the next case.
    """
    if request.node.get_closest_marker("postgres") is None:
        yield
        return

    from tests.support.postgres import assert_no_connections, reset_schema

    postgres = request.getfixturevalue("postgres_worker_schema")
    dsn = postgres["dsn"]
    monkeypatch.setenv("IPC_DATABASE_URL", dsn)
    monkeypatch.setenv("IPC_DB_POOL_MIN", "1")
    monkeypatch.setenv("IPC_DB_POOL_MAX", "4")

    from backend.persistence.database import Database

    databases = []
    original_init = Database.__init__

    def tracked_init(database, *args, **kwargs):
        original_init(database, *args, **kwargs)
        databases.append(database)

    monkeypatch.setattr(Database, "__init__", tracked_init)
    reset_schema(dsn, postgres["tables"])
    try:
        yield
    finally:
        try:
            for database in databases:
                database.close()
            # The check must come from a connection that is not itself tagged
            # with the schema's application_name.
            assert_no_connections(postgres["base"], postgres["schema"])
        finally:
            databases.clear()


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Authenticated app client rooted in tmp_path with an all-mock config.

    Tests that need an unauthenticated or specially bootstrapped app define
    their own client fixture and shadow this one.
    """
    from fastapi.testclient import TestClient

    from backend.server.app import create_app
    from tests.support.auth import setup_test_auth
    from tests.support.config import write_mock_config

    config_dir = write_mock_config(tmp_path / "config")
    monkeypatch.setenv("IPC_ROOT", str(tmp_path))
    app = create_app(root=tmp_path, config_dir=config_dir)
    with TestClient(app) as test_client:
        setup_test_auth(test_client)
        state = test_client.app.state.ipc
        state.config_dir = config_dir
        state.reload_config()
        yield test_client
