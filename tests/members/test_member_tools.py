"""The Member tool surface: provider schemas, action mapping and tool dispatch.

Two layers live here because they are the same contract seen from opposite
sides. ``backend.members.member_tools`` gives every Member action its own
provider tool schema; the tests pin that mapping and the runtime scheduling
predicates (parallel-safe reads, ordered side effects, terminal stops).
``backend.members.execution.tools`` answers the actions that need no round
trip (skill reads, list_tools/get_tool, pentest repair); those are driven
through the ``member_factory`` fixture (a BaseMember over fake deps), so they
stay fast and still exercise the real dispatch code. The detached-job actions
live with the other execution seams in test_member_seams.py.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.agent.runtime import AgentRuntime
from backend.competition.conversation import ToolCall, Turn
from backend.members.adapters import ACTION_KINDS, MemberAction
from backend.members.execution.support import DispatchResult
from backend.members.member_tools import (
    MEMBER_TOOL_NAMES,
    MEMBER_TOOLS,
    TOOL_ACTIONS,
    action_payload,
    is_parallel_safe,
    is_terminal,
    tools_for_category,
)
from backend.sandbox.sandbox import ExecResult
from backend.tools.tool_registry import Tool


class Writer:
    def __init__(self):
        self.items = []

    @property
    def session_id(self):
        return "s1"

    def append(self, event_key, kind, payload):
        item = {
            "sequence": len(self.items) + 1,
            "session_id": "s1",
            "event_key": event_key,
            "kind": kind,
            "payload": payload,
        }
        self.items.append(item)
        return item

    def events(self, after, limit):
        return [item for item in self.items if item["sequence"] > after][:limit]

    def save_checkpoint(self, checkpoint):
        return None


class Adapter:
    def __init__(self, turns):
        self.turns = list(turns)

    def turn(self, messages, system, tools, emit, cancel):
        turn = self.turns.pop(0)
        emit(turn.text)
        return turn

    def tool_result(self, call, output):
        return {"role": "tool", "tool_call_id": call.id, "content": str(output)}


class RecordingExecutor:
    """Tracks overlap so concurrency is observed, not assumed."""

    def __init__(self, delays=None):
        self.delays = delays or {}
        self.started = []
        self.finished = []
        self.peak_concurrency = 0
        self._active = 0

    async def execute_async(self, name, arguments, *, idempotency_key):
        del idempotency_key
        self.started.append(name)
        self._active += 1
        self.peak_concurrency = max(self.peak_concurrency, self._active)
        await asyncio.sleep(self.delays.get(name, 0))
        self._active -= 1
        self.finished.append(name)
        return {"ok": True, "tool": name}


def runtime(turns, executor, **kwargs):
    return AgentRuntime(
        Writer(), Adapter(turns), executor, system="solve", tools=[],
        parallel_safe=is_parallel_safe, is_terminal=is_terminal, **kwargs,
    )


def test_every_action_kind_has_exactly_one_tool():
    """The split must not quietly drop a capability.

    The retired central plan_work action is gone, so no member tool claims it:
    the Member action surface is exactly the tool surface.
    """
    assert set(TOOL_ACTIONS.values()) == set(ACTION_KINDS)
    assert "pentest_plan_work" not in TOOL_ACTIONS.values()
    assert "pentest_plan_work" not in MEMBER_TOOL_NAMES
    assert len(MEMBER_TOOLS) == len(MEMBER_TOOL_NAMES) == len(set(MEMBER_TOOL_NAMES))
    for tool in MEMBER_TOOLS:
        assert tool["name"] in TOOL_ACTIONS
        assert tool["parameters"]["type"] == "object"


def test_each_tool_payload_builds_a_valid_member_action():
    """The dispatcher is keyed on MemberAction kinds, so the map must hold."""
    samples = {
        "publish_fact": {"description": "LFI verified", "evidence": "GET /read?file=/etc/hostname returned hostname"},
        "send_message": {"receiver": "jade", "content": "Verify the shared solver"},
        "artifact_read": {"path": "/workspace/shared/solver.log", "offset": 0},
        "job_wait": {"job_id": "j1", "timeout": 1},
        "bash": {"command": "id"},
        "install": {"packages": ["jq"]},
        "tool_search": {"query": "pyjail"},
        "list_tools": {},
        "get_tool": {"name": "nmap"},
        "skill_read": {"name": "ctf-web"},
        "declare_intent": {"description": "probe the admin panel"},
        "conclude": {"description": "confirmed LFI"},
        "submit_flag": {"flag": "flag{x}", "description": "derived from LFI"},
        "give_up": {"reason": "exhausted"},
        "job_start": {"command": "hashcat -a0 hash wordlist"},
        "job_status": {"job_id": "j1"},
        "job_logs": {"job_id": "j1", "stream": "stdout"},
        "job_cancel": {"job_id": "j1"},
    }
    assert set(samples) == set(MEMBER_TOOL_NAMES)
    for name, arguments in samples.items():
        action = MemberAction.from_obj(action_payload(name, arguments))
        assert action.kind == TOOL_ACTIONS[name]


def test_an_unknown_tool_name_is_rejected_rather_than_guessed():
    with pytest.raises(ValueError, match="unsupported provider tool"):
        action_payload("rm_rf", {"command": "rm -rf /"})


def test_nested_arguments_are_still_unwrapped():
    """Models trained on the single-tool shape keep nesting under ``args``."""
    action = MemberAction.from_obj(action_payload("bash", {"args": {"command": "ls"}}))
    assert action.kind == "bash"
    assert action.args["command"] == "ls"


def test_mcp_tool_keeps_its_own_args_object():
    """``mcp_tool`` genuinely has an ``args`` field; unwrapping it would lose it.

    The tool is no longer advertised to the provider (it is behind
    IPC_ENABLE_MCP_TOOL), but the action mapping still has to round-trip so a
    replayed action keeps working.
    """
    action = MemberAction.from_obj(
        action_payload("mcp_tool", {"server": "web", "tool": "fetch",
                                    "args": {"url": "http://x"}})
    )
    assert action.args["args"] == {"url": "http://x"}


def test_skill_read_is_a_provider_tool_and_a_member_action():
    names = {tool["name"] for tool in tools_for_category("web")}
    assert "skill_read" in names
    assert TOOL_ACTIONS["skill_read"] == "skill_read"
    assert "skill_read" in ACTION_KINDS

    action = MemberAction.from_obj(
        {"action": "skill_read", "name": "web-expert", "path": "SKILL.md"}
    )
    assert action.kind == "skill_read"
    assert action.args["name"] == "web-expert"


def test_side_effecting_tools_are_never_parallel_safe():
    for name in ("bash", "install", "mcp_tool", "job_start", "job_cancel"):
        assert is_parallel_safe(name) is False, name
    for name in ("memory_search", "memory_get", "tool_search", "job_status", "job_logs", "skill_read"):
        assert is_parallel_safe(name) is True, name
    for name in ("submit_flag", "conclude", "give_up"):
        assert is_terminal(name) is True, name


def test_adjacent_read_only_calls_run_concurrently():
    executor = RecordingExecutor(
        delays={"memory_search": 0.05, "tool_search": 0.05}
    )
    turns = [
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": "a"}, {"id": "b"}]}],
            [
                ToolCall("a", "memory_search", {"query": "one"}),
                ToolCall("b", "tool_search", {"query": "two"}),
            ],
            "reads",
        ),
        Turn([{"role": "assistant", "content": "done"}], [], "done"),
    ]
    runner = runtime(turns, executor)
    asyncio.run(runner.run_async("start"))
    assert executor.peak_concurrency == 2


def test_a_write_between_reads_is_not_reordered():
    """Grouping only adjacent reads.

    Hoisting a read across a write would let the model observe state from
    before a change it had already requested.
    """
    executor = RecordingExecutor()
    turns = [
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}],
            [
                ToolCall("a", "memory_search", {"query": "before"}),
                ToolCall("b", "bash", {"command": "rm notes.txt"}),
                ToolCall("c", "memory_search", {"query": "after"}),
            ],
            "mixed",
        ),
        Turn([{"role": "assistant", "content": "done"}], [], "done"),
    ]
    runner = runtime(turns, executor)
    asyncio.run(runner.run_async("start"))
    assert executor.started == ["memory_search", "bash", "memory_search"]
    assert executor.peak_concurrency == 1


def test_a_terminal_action_stops_the_rest_of_its_batch():
    """Side effects must not land after the decision that ended the task."""
    executor = RecordingExecutor()
    turns = [
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": "a"}, {"id": "b"}]}],
            [
                ToolCall("a", "submit_flag", {"flag": "flag{x}", "description": "e"}),
                ToolCall("b", "bash", {"command": "rm -rf evidence"}),
            ],
            "terminal",
        ),
        Turn([{"role": "assistant", "content": "done"}], [], "done"),
    ]
    runner = runtime(turns, executor)
    asyncio.run(runner.run_async("start"))
    assert executor.started == ["submit_flag"]
    keys = [item["event_key"] for item in runner.writer.items]
    assert "tool-call:b" not in keys
    assert "tool-result:b" not in keys


def test_terminal_action_also_stops_the_batch_in_the_sync_loop():
    class SyncExecutor:
        def __init__(self):
            self.calls = []

        def execute(self, name, arguments, *, idempotency_key):
            del idempotency_key
            self.calls.append(name)
            return {"ok": True}

    executor = SyncExecutor()
    turns = [
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": "a"}, {"id": "b"}]}],
            [
                ToolCall("a", "conclude", {"description": "done"}),
                ToolCall("b", "bash", {"command": "echo late"}),
            ],
            "terminal",
        ),
        Turn([{"role": "assistant", "content": "done"}], [], "done"),
    ]
    runner = runtime(turns, executor)
    runner.run("start")
    assert executor.calls == ["conclude"]


def test_concurrent_results_stay_paired_and_in_provider_order():
    """The transcript must match the tool_calls array, not completion order.

    This caught a real defect: appending each call/result pair from inside its
    own coroutine ordered the event log by completion, so a fast read landed
    ahead of a slow one the provider had listed first. History is rebuilt from
    that log, so the rebuilt array no longer lined up with its results.
    """
    executor = RecordingExecutor(
        delays={"memory_search": 0.08, "tool_search": 0.0}
    )
    turns = [
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": "slow"}, {"id": "fast"}]}],
            [
                ToolCall("slow", "memory_search", {"query": "slow"}),
                ToolCall("fast", "tool_search", {"query": "fast"}),
            ],
            "reads",
        ),
        Turn([{"role": "assistant", "content": "done"}], [], "done"),
    ]
    runner = runtime(turns, executor)
    asyncio.run(runner.run_async("start"))

    assert executor.finished == ["tool_search", "memory_search"]
    calls = [
        item["payload"]["id"] for item in runner.writer.items
        if item["kind"] == "tool_call"
    ]
    results = [
        item["payload"]["id"] for item in runner.writer.items
        if item["kind"] == "tool_result"
    ]
    assert calls == ["slow", "fast"]
    assert results == ["slow", "fast"]
    assert len(results) == len(set(results))


def test_sequential_execution_is_the_default_without_the_predicates():
    """Existing callers that pass no predicates keep serial behaviour."""
    executor = RecordingExecutor(delays={"memory_search": 0.05, "tool_search": 0.05})
    turns = [
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": "a"}, {"id": "b"}]}],
            [
                ToolCall("a", "memory_search", {"query": "one"}),
                ToolCall("b", "tool_search", {"query": "two"}),
            ],
            "reads",
        ),
        Turn([{"role": "assistant", "content": "done"}], [], "done"),
    ]
    runner = AgentRuntime(
        Writer(), Adapter(turns), executor, system="solve", tools=[],
    )
    asyncio.run(runner.run_async("start"))
    assert executor.peak_concurrency == 1


def test_parallel_fan_out_is_capped():
    """Fan-out is provider-controlled, so it needs a ceiling.

    Each concurrent call takes a database connection and possibly a sandbox
    exec. A model emitting a dozen reads in one batch would exhaust the
    connection pool and stall the session rather than going faster.
    """
    executor = RecordingExecutor(delays={"memory_search": 0.03})
    reads = [ToolCall(f"r{i}", "memory_search", {"query": str(i)}) for i in range(9)]
    turns = [
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": call.id} for call in reads]}],
            reads,
            "many reads",
        ),
        Turn([{"role": "assistant", "content": "done"}], [], "done"),
    ]
    runner = runtime(turns, executor, max_parallel_tools=3)
    asyncio.run(runner.run_async("start"))

    assert runner._tool_groups(reads) == [reads[0:3], reads[3:6], reads[6:9]]
    assert executor.peak_concurrency == 3
    assert len(executor.finished) == 9
    results = [
        item["payload"]["id"] for item in runner.writer.items
        if item["kind"] == "tool_result"
    ]
    assert results == [call.id for call in reads]


def test_one_failing_tool_does_not_discard_its_siblings_results():
    """A raise in a parallel group must not erase results that were known.

    The repair path turns a *missing* tool result into ``unknown`` on the next
    turn. So dropping a result the executor actually returned does not fail
    safe: it throws away real evidence and tells the model the call's outcome
    is unknown when it is not. The sequential path keeps every result up to
    the failure, and the parallel path has to match.
    """
    class Boom:
        def __init__(self):
            self.calls = []

        async def execute_async(self, name, arguments, *, idempotency_key):
            del idempotency_key
            self.calls.append(name)
            if name == "tool_search":
                raise RuntimeError("tool blew up")
            return {"ok": True, "tool": name}

    executor = Boom()
    turns = [
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": "ok"}, {"id": "bad"}]}],
            [
                ToolCall("ok", "memory_search", {"query": "keep me"}),
                ToolCall("bad", "tool_search", {"query": "boom"}),
            ],
            "reads",
        ),
        Turn([{"role": "assistant", "content": "done"}], [], "done"),
    ]
    runner = runtime(turns, executor)
    with pytest.raises(RuntimeError, match="tool blew up"):
        asyncio.run(runner.run_async("start"))

    calls = [
        item["payload"]["id"] for item in runner.writer.items
        if item["kind"] == "tool_call"
    ]
    results = [
        item["payload"]["id"] for item in runner.writer.items
        if item["kind"] == "tool_result"
    ]
    assert calls == ["ok", "bad"]
    assert results == ["ok"]


def _tool(name, **overrides):
    values = {
        "category": "web",
        "description": f"{name} description",
        "path": f"/usr/local/bin/{name}",
        "exec": f"{name} --help",
        "tags": ["web"],
        "when_to_use": "probe the target",
    }
    values.update(overrides)
    return Tool(name=name, **values)


def _registry(tools):
    class Registry:
        def exposed_for(self, category, available_mcps=None):
            del category, available_mcps
            return list(tools)

        def get(self, name, available_mcps=None):
            del available_mcps
            return next((tool for tool in tools if tool.name == name), None)

    return Registry()


# --- dispatch of the tools that need no MCP round trip -----------------------


def test_tool_lookup_pages_the_catalogue_and_reports_a_missing_tool(member_factory):
    tools = [_tool(f"tool-{index:02d}") for index in range(3)]
    solver, logger = member_factory(registry=_registry(tools))

    first = json.loads(
        solver._dispatch_tool_lookup(
            "proj", "web", MemberAction(kind="list_tools", args={"limit": 2})
        ).observation
    )
    assert first["total"] == 3
    assert [item["name"] for item in first["items"]] == ["tool-00", "tool-01"]
    assert first["next_offset"] == 2

    second = json.loads(
        solver._dispatch_tool_lookup(
            "proj", "web", MemberAction(kind="list_tools", args={"offset": 2})
        ).observation
    )
    assert second["next_offset"] is None
    assert any(event[0] == "list_tools" for event in logger.events)

    found = json.loads(
        solver._dispatch_tool_lookup(
            "proj", "web", MemberAction(kind="get_tool", args={"name": "tool-01"})
        ).observation
    )
    assert found["name"] == "tool-01"
    assert found["exec"] == "tool-01 --help"
    assert found["path"] == "/usr/local/bin/tool-01"

    missing = json.loads(
        solver._dispatch_tool_lookup(
            "proj", "web", MemberAction(kind="get_tool", args={"name": "nope"})
        ).observation
    )
    assert missing["error"] == "no tool named nope"


def test_tool_lookup_coerces_paging_arguments_and_shrinks_an_oversized_page(member_factory):
    huge = "x" * 8000
    tools = [
        _tool("big-1", when_to_use=huge),
        _tool("big-2", when_to_use=huge),
    ]
    solver, _logger = member_factory(registry=_registry(tools))

    page = json.loads(
        solver._dispatch_tool_lookup(
            "proj", "web", MemberAction(kind="list_tools", args={"offset": "x", "limit": "y"})
        ).observation
    )

    # The page stays valid JSON: one oversized record is dropped to fit the
    # budget instead of cutting the serialized document.
    assert page["total"] == 2
    assert [item["name"] for item in page["items"]] == ["big-1"]
    assert page["next_offset"] == 1


def test_skill_read_tolerates_bad_paging_and_announces_more_headings(member_factory):
    headings = "".join(f"# Heading {index}\n" for index in range(130))

    class Store:
        def read_skill(self, name, relative, category=None):
            del relative, category
            return {"name": name, "path": "ctf-web/SKILL.md", "content": headings}

    solver, _logger = member_factory(skills=Store())
    result = solver._dispatch_skill_read(
        "proj",
        "intent",
        "web",
        MemberAction(
            kind="skill_read",
            args={"name": "web-expert", "offset": "not-a-number", "limit": "nope"},
        ),
    )

    assert result.invalid_action is False
    assert result.observation.startswith("[skill:web-expert] ctf-web/SKILL.md (chars 0-")
    assert "more headings" in result.observation

    # A body without headings keeps the plain header and skips the table of
    # contents instead of printing an empty section.
    class PlainStore:
        def read_skill(self, name, relative, category=None):
            del relative, category
            return {"name": name, "path": "ctf-web/SKILL.md", "content": "just prose"}

    plain, _logger = member_factory(skills=PlainStore())
    flat = plain._dispatch_skill_read(
        "proj", "intent", "web", MemberAction(kind="skill_read", args={"name": "web-expert"})
    )
    assert "Table of contents" not in flat.observation
    assert "just prose" in flat.observation


class _RepairSandbox:
    workdir = "/workspace/shared"

    def __init__(self, *, stage_error=None, smoke_output=None, exec_error=None):
        self.stage_error = stage_error
        self.smoke_output = smoke_output or "IPC_REPAIR_ROLLED_BACK before=old after=new"
        self.exec_error = exec_error
        self.execs = []
        self.staged = None

    def write_file(self, path, content):
        if self.stage_error is not None:
            raise RuntimeError(self.stage_error)
        self.staged = (path, content)

    def exec(self, command, timeout=60):
        self.execs.append((command, timeout))
        if self.exec_error is not None and "IPC_REPAIR_STAGE_FAILED" in command:
            raise self.exec_error
        if command.startswith("cat "):
            return ExecResult(0, "#!/bin/sh\necho old\n", "")
        if "smoke=" in command:
            return ExecResult(0, self.smoke_output + "\n", "")
        return ExecResult(0, "", "")


def test_tool_repair_is_pentest_only_and_validated(member_factory):
    solver, _logger = member_factory()
    action = MemberAction(kind="pentest_repair_tool", args={"path": "bin/x", "content": "echo x", "smoke": "true"})

    other_category = solver._dispatch_repair("proj", "intent", "web", action, 1)
    assert other_category.invalid_action is True
    assert "pentest-only" in other_category.observation

    no_smoke = MemberAction(
        kind="pentest_repair_tool", args={"path": "bin/x", "content": "echo x", "smoke": "  "}
    )
    assert solver._dispatch_repair("proj", "intent", "pentest", no_smoke, 1).observation == (
        "a smoke command is required"
    )

    outside = MemberAction(
        kind="pentest_repair_tool", args={"path": "/etc/passwd", "content": "echo x", "smoke": "true"}
    )
    rejected = solver._dispatch_repair("proj", "intent", "pentest", outside, 1)
    assert rejected.invalid_action is True
    assert "limited to /opt/ipc-toolchain/overlay" in rejected.observation

    empty = MemberAction(
        kind="pentest_repair_tool", args={"path": "bin/x", "content": "   ", "smoke": "true"}
    )
    assert "replacement content is empty" in solver._dispatch_repair(
        "proj", "intent", "pentest", empty, 1
    ).observation


def test_tool_repair_rolls_back_and_audits_both_outcomes(member_factory):
    sandbox = _RepairSandbox()
    solver, logger = member_factory(sandbox=sandbox)
    action = MemberAction(
        kind="pentest_repair_tool",
        args={"path": "bin/tool", "content": "echo new", "smoke": "true"},
    )

    rolled_back = solver._dispatch_repair("proj", "intent", "pentest", action, 1)
    assert rolled_back.invalid_action is True
    assert "smoke test failed; the overlay was restored" in rolled_back.observation
    assert sandbox.staged[0].startswith(".ipc-repair/")

    sandbox.smoke_output = "IPC_REPAIR_OK before=old after=new"
    repaired = solver._dispatch_repair("proj", "intent", "pentest", action, 1)
    assert repaired.graph_action == "tool_repair"
    assert "repaired /opt/ipc-toolchain/overlay/bin/tool" in repaired.observation

    repair_events = [event for event in logger.events if event[0] == "member_tool_repair"]
    assert [event[2]["rolled_back"] for event in repair_events] == [True, False]
    assert all(event[2]["smoke"] == "true" for event in repair_events)

    staging = _RepairSandbox(stage_error="no space left")
    failing, _ = member_factory(sandbox=staging)
    staged = failing._dispatch_repair("proj", "intent", "pentest", action, 1)
    assert staged.invalid_action is True
    assert "staging the repair failed: no space left" in staged.observation

    crashing = _RepairSandbox(exec_error=RuntimeError("sandbox died"))
    broken, _ = member_factory(sandbox=crashing)
    crashed = broken._dispatch_repair("proj", "intent", "pentest", action, 1)
    assert crashed.invalid_action is True
    assert "repair did not run: sandbox died" in crashed.observation


def test_pentest_guard_flags_destructive_commands_and_reads_project_context(
    member_factory,
):
    solver, _logger = member_factory()
    hits = solver._guard_check(
        "pentest",
        "proj",
        MemberAction(kind="bash", args={"command": "rm -rf /"}),
        DispatchResult(),
    )
    assert [hit["kind"] for hit in hits] == ["destructive"]
    assert solver._guard_check(
        "web",
        "proj",
        MemberAction(kind="bash", args={"command": "rm -rf /"}),
        DispatchResult(),
    ) == []
    error = solver._guard_error(hits)
    assert error.startswith("guard blocked this action (destructive)")
    assert "rm -rf /" in error
    assert solver._guard_check(
        "pentest",
        "proj",
        SimpleNamespace(kind="pentest_board", args=None),
        DispatchResult(),
    ) == []

    class _Cursor:
        def __init__(self, row):
            self._row = row

        def fetchone(self):
            return self._row

    class _Connection:
        def __init__(self, row):
            self._row = row

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, *_args, **_kwargs):
            return _Cursor(self._row)

    class _Database:
        def __init__(self, row):
            self._row = row

        def connect(self):
            return _Connection(self._row)

    denylist = json.dumps({"denylist": ["172.19.0.1", " ", "internal.example", ""]})
    project_member, _logger = member_factory(db=_Database({"data": denylist}))
    assert project_member._pentest_denylist("proj_001") == ["172.19.0.1", "internal.example"]