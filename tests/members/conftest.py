"""Shared fixtures for the Member test domain.

The database-backed integration files (test_members.py,
test_member_execution.py) need the same realistic MemberDeps: a migrated
project database from the worker schema, a durable memory store, the loaded
tool registry and a started local sandbox. Building it here keeps the two
files from drifting apart; per-test isolation still comes from the autouse
``isolated_postgres`` fixture in tests/conftest.py.

The unit files (test_member_seams.py, test_native_runtime.py,
test_member_tools.py) use ``member_factory`` instead: one BaseMember built
with fake dependencies, so the real mixin code runs without a database, a
container or a provider.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.members.base_member import BaseMember, MemberDeps


class FakeLogger:
    """Collects the supervisor events a Member emits."""

    def __init__(self):
        self.events = []

    def project(self, event, *args, **kwargs):
        self.events.append((event, args, kwargs))

    def tool(self, *args, **kwargs):
        self.events.append((args[0] if args else "tool", args, kwargs))

    def llm(self, event, *args, **kwargs):
        self.events.append((f"llm:{event}", args, kwargs))


class FakeAdapter:
    """The minimum adapter surface BaseMember needs for its seams."""

    config = SimpleNamespace(api_format="mock")

    def turn(self, *args):
        return None


def make_member(**changes):
    """Build one BaseMember with fake deps; override any MemberDeps field."""
    logger = changes.pop("logger", FakeLogger())
    values = {
        "db": None,
        "logger": logger,
        "sandbox": SimpleNamespace(),
        "mcps": SimpleNamespace(names=list),
        "registry": SimpleNamespace(search=lambda *_args, **_kwargs: []),
        "memory": None,
        "competition_store": None,
        "competition_assignment": None,
    }
    values.update(changes)
    return BaseMember("amber", FakeAdapter(), MemberDeps(**values)), logger


@pytest.fixture
def member_factory():
    """Build a Member over fake deps: ``solver, logger = member_factory()``."""
    return make_member


@pytest.fixture
def deps(tmp_path):
    """One standalone Member's dependencies, cleaned up after the test."""
    # Imported inside the fixture, not at module scope: every database-free run
    # of this domain still imports this file, and only the integration files
    # need the database, memory and sandbox stacks.
    from backend.core.logging_util import IPCLogger
    from backend.mcp.mcp_client import MCPRegistry
    from backend.memory.memory_mcp import build_memory_mcp
    from backend.memory.memory_store import MemoryStore
    from backend.persistence.database import Database
    from backend.sandbox.sandbox import LocalSandbox
    from backend.tools.tool_registry import ToolRegistry

    db = Database().configure(skip_if_migrated=True)
    memory = MemoryStore(db).configure()
    registry = ToolRegistry().load()
    mcps = MCPRegistry()
    mcps.register(build_memory_mcp(memory))
    sandbox = LocalSandbox("test", tmp_path / "ws")
    sandbox.start()
    flags: list[str] = []
    member_deps = MemberDeps(
        db=db,
        logger=IPCLogger(tmp_path / "logs", enabled=True),
        sandbox=sandbox,
        mcps=mcps,
        registry=registry,
        memory=memory,
        on_flag=lambda pid: flags.append(pid),
        expected_flag="flag{test}",
    )
    try:
        yield db, member_deps, flags
    finally:
        sandbox.stop()
        db.close()