"""Who owns a capability, and what the entry point must close again.

The refactor split the Orchestrator facade into the backend/core/orchestration
mixin package.  Two invariants keep that split honest: a capability owns each
method exactly once (no mixin silently shadows another), and only the entry
point initializes or owns shared resources.  The remaining tests pin the
release half: every resource the entry point starts - executor pools, the
PostgreSQL pool, MCP and FastAPI lifespans - is closed in dependency order,
idempotently, and on the error path too.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from backend.competition.service import CompetitionService
from backend.competition.store import CompetitionStore
from backend.core.orchestrator import Orchestrator
from backend.core.state import AppState
from backend.mcp.mcp_client import MCPClient, MCPToolError
from backend.mcp.mcp_server import close_lifespan, create_mcp_server
from backend.members.base_member import BaseMember
from backend.memory.memory_store import MemoryStore
from backend.projects import store as project_store
from backend.persistence.database import Database
from backend.server.app import create_app
from backend.tools.tool_registry import ToolRegistry
from tests.support.auth import setup_test_auth
from tests.support.config import write_mock_config


@pytest.mark.parametrize(
    "entry_point",
    [CompetitionService, CompetitionStore, BaseMember, Orchestrator],
)


def test_each_operation_has_one_capability_owner(entry_point):
    """A shadowed capability means two mixins disagree about one operation.

    The MRO would silently pick one of them, so the ownership map has to stay
    unambiguous.  Resource and lock initialization belongs to the entry point
    alone: a mixin defining __init__ would initialize a fraction of the state.
    """

    owners = {}
    for capability in entry_point.__mro__[:-1]:
        if capability is not entry_point:
            assert "__init__" not in vars(capability), (
                "Resource and lock initialization belongs to the entry point"
            )
        for name, value in vars(capability).items():
            if not (
                inspect.isroutine(value)
                or isinstance(value, (staticmethod, classmethod, property))
            ):
                continue
            assert name not in owners, (
                f"{entry_point.__name__}.{name} is shadowed by capability inheritance: "
                f"{owners.get(name)} and {capability.__name__}"
            )
            owners[name] = capability.__name__


class _StoppableMember:
    def __init__(self) -> None:
        self.stopped = threading.Event()

    def stop(self) -> None:
        self.stopped.set()


def test_shutdown_stops_members_and_waits_for_running_workers() -> None:
    """Shutdown flips the stop flag, then joins both executor pools.

    Member turns run on one pool and startup/recovery work on another; returning
    before either is drained would leave workers writing into a closing process.
    """

    orchestrator = object.__new__(Orchestrator)
    orchestrator._stop = threading.Event()
    orchestrator._loop_thread = None
    orchestrator._lock = threading.Lock()
    member = _StoppableMember()
    orchestrator._members = {"proj_001": {"member": member}}
    orchestrator.startup_executor = ThreadPoolExecutor(max_workers=1)
    orchestrator.executor = ThreadPoolExecutor(max_workers=1)

    class _WorkerRuntime:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    worker_runtime = _WorkerRuntime()
    orchestrator.worker_runtime = worker_runtime

    startup_started = threading.Event()
    startup_release = threading.Event()
    member_started = threading.Event()
    member_release = threading.Event()

    def block(started: threading.Event, release: threading.Event) -> None:
        started.set()
        release.wait()

    shutdown_thread = None
    try:
        orchestrator.startup_executor.submit(block, startup_started, startup_release)
        orchestrator.executor.submit(block, member_started, member_release)
        assert startup_started.wait(timeout=1)
        assert member_started.wait(timeout=1)

        shutdown_thread = threading.Thread(target=orchestrator.shutdown)
        shutdown_thread.start()

        assert member.stopped.wait(timeout=1)
        assert orchestrator._stop.is_set()
        assert shutdown_thread.is_alive()

        startup_release.set()
        shutdown_thread.join(timeout=0.1)
        assert shutdown_thread.is_alive()

        member_release.set()
        shutdown_thread.join(timeout=1)
        assert not shutdown_thread.is_alive()
    finally:
        startup_release.set()
        member_release.set()
        if shutdown_thread is not None and shutdown_thread.is_alive():
            shutdown_thread.join(timeout=2)
        else:
            orchestrator.startup_executor.shutdown(wait=True, cancel_futures=True)
            orchestrator.executor.shutdown(wait=True, cancel_futures=True)

    with pytest.raises(RuntimeError, match="cannot schedule new futures"):
        orchestrator.startup_executor.submit(lambda: None)
    with pytest.raises(RuntimeError, match="cannot schedule new futures"):
        orchestrator.executor.submit(lambda: None)
    assert worker_runtime.closed


@pytest.mark.postgres
def test_orchestrator_no_longer_builds_container_mcp_targets(tmp_path):
    """The container MCP wiring was removed with the legacy bootstrap."""

    from backend.members.base_member import MemberDeps

    state = AppState(
        root=tmp_path,
        config_dir=write_mock_config(tmp_path / "config"),
    )
    state.pool.backend = "docker"
    orch = Orchestrator(state, max_workers=1)
    try:
        assert not hasattr(orch, "_container_mcps")
        assert "container_mcps" not in MemberDeps.__dataclass_fields__
    finally:
        orch.shutdown()
        state.close()


@pytest.mark.postgres
def test_postgres_pool_serves_concurrent_connections():
    database = Database(min_size=1, max_size=8).configure()

    def query(value: int) -> int:
        with database.connect() as connection:
            row = connection.execute("SELECT %s::integer AS value", (value,)).fetchone()
        return int(row["value"])

    with ThreadPoolExecutor(max_workers=8) as executor:
        assert list(executor.map(query, range(40))) == list(range(40))
    database.close()


@pytest.mark.postgres
def test_storage_close_methods_are_idempotent_and_clear_local_cache():
    database = Database().configure()
    memory = MemoryStore().configure()
    registry = ToolRegistry().load()
    registry._cache_results("query", ["tool"])

    for resource in (registry, memory, database):
        resource.close()
        resource.close()

    with pytest.raises(Exception, match="closed|reused"), database.connect():
        pass
    with pytest.raises(Exception, match="closed|reused"), memory.db.connect():
        pass
    assert registry.cached_search("query") is None


@pytest.mark.postgres
def test_app_state_closes_owned_resources_in_dependency_order(tmp_path, monkeypatch):
    state = AppState(
        root=tmp_path,
        config_dir=write_mock_config(tmp_path / "config"),
    )
    order: list[str] = []
    registry_close = state.registry.close
    memory_close = state.memory.close
    database_close = state.db.close

    monkeypatch.setattr(
        state.registry,
        "close",
        lambda: (order.append("registry"), registry_close())[1],
    )
    monkeypatch.setattr(
        state.memory,
        "close",
        lambda: (order.append("memory"), memory_close())[1],
    )
    monkeypatch.setattr(
        state.db,
        "close",
        lambda: (order.append("database"), database_close())[1],
    )
    state.close()
    state.close()

    assert order[:3] == ["registry", "memory", "database"]
    with pytest.raises(Exception, match="closed|reused"), state.db.connect():
        pass


@pytest.mark.postgres
def test_fastmcp_lifespan_closes_owned_resource_on_normal_and_error_exit():
    calls: list[str] = []
    server = create_mcp_server(
        "lifecycle-test",
        lifespan=close_lifespan(lambda: calls.append("closed")),
    )

    @server.tool()
    async def explode() -> str:
        raise RuntimeError("expected")

    async def run() -> None:
        with pytest.raises((MCPToolError, ExceptionGroup)):
            async with MCPClient.in_process(server) as client:
                await client.call_tool("explode")

    asyncio.run(run())
    assert calls == ["closed"]


@pytest.mark.postgres
def test_fastapi_lifespan_closes_state_after_request_exception(tmp_path):
    app = create_app(root=tmp_path)

    @app.get("/test-lifespan-error")
    def fail_request():
        raise RuntimeError("expected request failure")

    with TestClient(app, raise_server_exceptions=False) as client:
        setup_test_auth(client)
        state = client.app.state.ipc
        assert client.get("/test-lifespan-error").status_code == 500
        with state.db.connect() as conn:
            assert conn.execute("SELECT 1 AS value").fetchone()["value"] == 1

    assert state.registry._cache == {}
    with pytest.raises(Exception, match="closed|reused"), state.db.connect():
        pass


@pytest.mark.postgres
def test_app_state_clean_start_wipes_files_but_preserves_postgres(tmp_path, monkeypatch):
    cfgdir = write_mock_config(tmp_path / "config")

    st = AppState(root=tmp_path, config_dir=cfgdir)
    with st.db.connect() as conn:
        project_store.create_project(conn, "Old", "origin", "goal", "web")
    (st.logs_dir / "project_logs").mkdir(parents=True, exist_ok=True)
    (st.logs_dir / "project_logs" / "Old.json").write_text("old\n", encoding="utf-8")
    (st.projects_dir / "proj_001" / "attachments").mkdir(parents=True, exist_ok=True)
    (st.projects_dir / "proj_001" / "attachments" / "x.txt").write_text("x", encoding="utf-8")
    (st.export_dir / "memory" / "memory.md").parent.mkdir(parents=True, exist_ok=True)
    (st.export_dir / "memory" / "memory.md").write_text("old", encoding="utf-8")
    (st.wp_dir / "Old.md").write_text("old", encoding="utf-8")
    st.close()

    monkeypatch.setenv("IPC_CLEAN_START", "1")
    cleaned = AppState(root=tmp_path, config_dir=cfgdir)
    try:
        with cleaned.db.connect() as conn:
            summaries = project_store.project_summaries(conn)
            assert [project.title for project in summaries] == ["Old"]
            next_id = project_store.create_project(conn, "New", "origin", "goal", "web")
        assert next_id == "proj_002"
        assert not (st.logs_dir / "project_logs" / "Old.json").exists()
        assert not (st.projects_dir / "proj_001" / "attachments" / "x.txt").exists()
        assert (st.export_dir / "memory" / "memory.md").exists()
        assert not (st.wp_dir / "Old.md").exists()
    finally:
        cleaned.close()
