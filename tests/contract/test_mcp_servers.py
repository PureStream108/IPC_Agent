"""Contracts for the in-process MCP servers the app exposes.

Two servers are covered here: the tool-registry surface
(``backend.tools.tool_mcp``: category listing, ``tool_search`` and tool detail)
and the operator IPC surface (``backend.ops.ipc_mcp``: platform allocation,
question probes and session-scoped tools). The memory catalog server is covered
in test_catalog.py next to the catalog it serves.

Every call goes through the real MCP client/server pair in process, so a tool
that is renamed, unregistered or returns the wrong envelope fails here instead
of in the model loop.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from backend.mcp.mcp_client import MCPClient
from backend.mcp.mcp_server import SERVER_NAMES, build_mcp_server
from backend.ops.ipc_mcp import _session_id_from_context, build_ipc_mcp
from backend.tools.tool_mcp import build_category_tools_mcp, build_tool_search_mcp
from backend.tools.tool_registry import ToolRegistry


def call_tool(server, tool: str, **arguments):
    """Call one tool through the real in-process MCP client."""

    async def run():
        async with MCPClient.in_process(server) as client:
            return await client.call_tool(tool, arguments)

    return asyncio.run(run())


async def _list_tools(server):
    async with MCPClient.in_process(server) as client:
        return await client.list_tools()


# --- the tool registry and its MCP surface ---


@pytest.fixture
def registry():
    return ToolRegistry().load()


def test_registry_loads_all_categories(registry):
    cats = registry.categories()
    for category in ("web", "reverse", "crypto", "pwn", "misc", "ai", "osint"):
        assert category in cats
    assert registry.get("sqlmap") is not None


def test_exposed_for_category(registry):
    web = registry.exposed_for("web")
    names = {tool.name for tool in web}
    assert {"playwright-cli", "sqlmap", "flask-pin"} <= names
    assert all(tool.category == "web" for tool in web)
    assert all(tool.description and tool.exec and tool.when_to_use for tool in web)
    assert not {"browser", "fenjing", "typhonbreaker"} & names


def test_removed_tools_are_not_exposed_or_searchable(registry):
    removed = {"browser", "reverse", "ghidra", "fenjing", "typhonbreaker",
               "php-filter-chain", "jndimap", "shiro550", "rsactftool",
               "rsa-sign2n", "sage", "flask-unsign", "flask-session-cookie",
               "blindwatermark"}
    for name in removed:
        assert registry.get(name) is None
    for query in ("browser playwright mcp", "ghidra decompile", "fenjing ssti",
                  "typhonbreaker pyjail", "jndimap log4shell", "rsa weak modulus",
                  "sage lattice factoring", "flask unsign secret", "blind watermark"):
        hits = {tool.name for tool in registry.search(query)}
        assert not hits & removed


def test_new_cli_tools_are_searchable(registry):
    for query, expected in (
        ("playwright browser screenshot", "playwright-cli"),
        ("flask werkzeug debugger pin", "flask-pin"),
        ("upx unpack packed binary", "upx"),
        ("pcap packet capture wireshark", "tshark"),
        ("syscall trace linux", "strace"),
        ("remote gdb debug", "gdbserver"),
        ("carve files disk image", "foremost"),
        ("elf dwarf readelf", "elfutils"),
        ("socket relay tunnel", "socat"),
    ):
        names = {tool.name for tool in registry.search(query)}
        assert expected in names, (query, names)


def test_cli_registry_executables(registry):
    for name, executable in (
        ("playwright-cli", "playwright-cli"),
        ("flask-pin", "python get_flask_pin_and_cookie.py"),
        ("upx", "upx"),
        ("tshark", "tshark"),
        ("strace", "strace"),
        ("gdbserver", "gdbserver"),
        ("foremost", "foremost"),
        ("elfutils", "eu-readelf"),
        ("socat", "socat"),
        ("radare2", "r2"),
        ("gdb", "gdb"),
    ):
        tool = registry.get(name)
        assert tool is not None, name
        assert tool.exec == executable


def test_unavailable_mcp_tools_are_filtered(registry):
    assert registry.get("zap", available_mcps=set()) is None
    assert not registry.search("zap spider", available_mcps=set())

    mcp = build_category_tools_mcp(registry, "web", available_mcps=set())
    assert "zap" not in {tool["name"] for tool in call_tool(mcp, "list_tools")}
    assert call_tool(mcp, "get_tool", name="zap")["error"]

    search_mcp = build_tool_search_mcp(registry, available_mcps=set())
    assert not call_tool(search_mcp, "tool_search", query="zap spider")


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("rsa lattice factoring", "cado-nfs"),
        ("flask session cookie secret", "flask-pin"),
    ],
)
def test_tool_search_ranks_cross_category_tools(registry, query, expected):
    results = registry.search(query)
    assert expected in {tool.name for tool in results}


def test_tool_search_cache(registry):
    registry.search("memory forensics")
    cached = registry.cached_search("memory forensics")
    assert cached is not None
    assert "volatility3" in cached


def test_tool_search_mcp(registry):
    mcp = build_tool_search_mcp(registry)
    hits = call_tool(mcp, "tool_search", query="flask cookie secret")
    assert any(hit["name"] == "flask-pin" for hit in hits)


def test_category_tools_mcp(registry):
    mcp = build_category_tools_mcp(registry, "pwn")
    tools = call_tool(mcp, "list_tools")
    assert any(tool["name"] == "pwntools" for tool in tools)
    assert call_tool(mcp, "get_tool", name="gdb")["exec"] == "gdb"
    assert call_tool(mcp, "get_tool", name="nope")["error"]


def test_category_tools_mcp_returns_tool_contract(registry):
    mcp = build_category_tools_mcp(registry, "web")
    listed = call_tool(mcp, "list_tools")
    playwright = next(tool for tool in listed if tool["name"] == "playwright-cli")
    assert set(playwright) == {
        "name", "category", "description", "exec", "tags", "when_to_use",
    }
    detail = call_tool(mcp, "get_tool", name="playwright-cli")
    assert detail["exec"] == playwright["exec"]
    assert detail["when_to_use"] == playwright["when_to_use"]


def test_server_names_only_contain_supported_mcp_servers():
    assert SERVER_NAMES == ("memory", "tool_search", "tools")
    for removed in ("browser", "reverse", "ghidra"):
        assert removed not in SERVER_NAMES
        with pytest.raises(ValueError, match="unknown MCP server"):
            build_mcp_server(removed)


# --- the operator IPC MCP ---


class _Competition:
    def __init__(self):
        self.calls: list[tuple] = []
        self.store = self

    def preflight(self, workflow_id):
        self.calls.append(("preflight", workflow_id))
        return {
            "workflow_id": workflow_id,
            "identity_key": "fixture:team",
            "challenge_count": 10,
            "capabilities": {"submit": True, "instances": False},
        }

    def start(self, workflow_id, idempotency_key, select=None):
        self.calls.append(("start", workflow_id, idempotency_key, select))
        return {
            "run": {"id": "run-fixture", "status": "running"},
            "capacity": {"total": 10, "solving": 0, "idle": 10},
        }

    def run_snapshot(self, run_id):
        self.calls.append(("snapshot", run_id))
        return {"run": {"id": run_id, "status": "running"}, "capacity": {"total": 10}}

    def member_snapshot(self, run_id):
        self.calls.append(("members", run_id))
        return [{"member": "amber", "state": "idle", "assignment": None}]


def test_ipc_platform_allocation_tools_delegate_to_competition_service():
    competition = _Competition()
    state = SimpleNamespace(competition=competition)
    server = build_ipc_mcp(lambda: state)

    preflight = call_tool(server, "ipc_platform_preflight", workflow_id="wf_fixture")
    assert preflight["ok"] is True
    assert preflight["allocator"] == "ipc"
    assert preflight["challenge_count"] == 10

    started = call_tool(
        server,
        "ipc_start_platform",
        workflow_id="wf_fixture",
        idempotency_key="fixture-start-1",
    )
    assert started["ok"] is True
    assert started["run"]["id"] == "run-fixture"
    assert started["capacity"]["total"] == 10

    status = call_tool(server, "ipc_platform_status", run_id="run-fixture")
    assert status["ok"] is True
    assert status["members"][0]["member"] == "amber"
    assert competition.calls == [
        ("preflight", "wf_fixture"),
        ("start", "wf_fixture", "fixture-start-1", None),
        ("snapshot", "run-fixture"),
        ("members", "run-fixture"),
    ]


def test_ipc_start_platform_passes_challenge_selection():
    competition = _Competition()
    server = build_ipc_mcp(lambda: SimpleNamespace(competition=competition))

    started = call_tool(
        server,
        "ipc_start_platform",
        workflow_id="wf_fixture",
        idempotency_key="fixture-start-select",
        select=["1129", "1208"],
    )

    assert started["ok"] is True
    assert competition.calls == [
        ("start", "wf_fixture", "fixture-start-select", ["1129", "1208"])
    ]


def test_ipc_platform_start_rejects_short_idempotency_key_before_dispatch():
    competition = _Competition()
    server = build_ipc_mcp(lambda: SimpleNamespace(competition=competition))

    result = call_tool(
        server,
        "ipc_start_platform",
        workflow_id="wf_fixture",
        idempotency_key="short",
    )

    assert result == {
        "ok": False,
        "workflow_id": "wf_fixture",
        "error": "idempotency_key must contain at least 8 characters",
    }
    assert competition.calls == []


def test_ipc_mcp_exposes_question_probe_and_requires_valid_session_header():
    server = build_ipc_mcp(lambda: SimpleNamespace())
    names = {
        tool.name
        for tool in asyncio.run(_list_tools(server))
    }
    assert {"ipc_question", "ipc_question_result"} <= names
    assert {
        "ipc_gzctf_workflow",
        "ipc_tsecbench_workflow",
        "ipc_ret2shell_workflow",
    } <= names

    valid = SimpleNamespace(
        request_context=SimpleNamespace(
            request=SimpleNamespace(headers={"x-ipc-ops-session": "ops_0123456789abcdef"})
        )
    )
    invalid = SimpleNamespace(
        request_context=SimpleNamespace(
            request=SimpleNamespace(headers={"x-ipc-ops-session": "not-a-session"})
        )
    )
    assert _session_id_from_context(valid) == "ops_0123456789abcdef"
    assert _session_id_from_context(invalid) is None
