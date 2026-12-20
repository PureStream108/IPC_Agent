"""The provider-native turn loop of one Member attempt.

``NativeExecutionMixin`` turns provider tool calls into MemberActions and
decides what a failed round means: a retryable provider error, a session that
needs a rebuild, a lost work lease, a suspected loop, a pentest-guard block, a
spent turn budget or a rotation request. The tests drive the real
``_solve_with_native_session`` with a scripted runner, so each terminal
outcome is pinned without a provider or a database. The runner/executor
wiring against real sessions is covered by test_member_execution.py.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from backend.agent.runtime import AgentRuntime, SessionResult
from backend.agent.session import SessionConflict, SessionNeedsRebuild
from backend.core.config import LLMConfig
from backend.core.ipc import FlagConflictError
from backend.members.adapters import RetryableProviderError
from backend.members.execution.support import DispatchResult, SolveResult

class _NativeRunner:
    """Scripted stand-in for AgentRuntime/SessionRunner in the native loop."""

    def __init__(self, *, result=None, error=None, scenario=None, settling=False,
                 record_error=None, rotation=None):
        self.executor = None
        self.cancel = threading.Event()
        self.settling = settling
        self.rotation_requested = dict(rotation or {})
        self.recon_sequences = []
        self.initial = None
        self.recorded = []
        self.executed = []
        self._result = result or SessionResult(status="idle", turns=1)
        self._error = error
        self._scenario = scenario
        self._record_error = record_error

    def record_provider_message(self, message, event_key):
        self.recorded.append((message, event_key))

    def record_user_message(self, text, event_key):
        if self._record_error is not None:
            raise self._record_error
        self.recorded.append((text, event_key))

    async def run_async(self, initial):
        self.initial = initial
        if self._error is not None:
            raise self._error
        if self._scenario is not None:
            self.executed = await self._scenario(self.executor)
        return self._result


def _native_member(member_factory, runner, *, dispatch=None, **changes):
    solver, logger = member_factory(**changes)
    concluded = []
    solver._claim = lambda *args: True
    solver._release = lambda *args, **kwargs: None
    solver._restore_progress = lambda *args: None
    solver._seed_tool_inventory = lambda *args: None
    solver._prime_tool_context = lambda *args: None
    solver._build_context = lambda *args, **kwargs: {"goal": "solve"}
    solver._skill_catalog = lambda category: []
    solver._make_native_runner = lambda *args, **kwargs: runner
    solver._heartbeat = lambda *args: True
    solver._renew_session_writer = lambda native_runner=None: True
    solver._record_action_signature = lambda action: None
    solver._guard_check = lambda *args: []
    solver._observe = lambda text: solver.observations.append(text)
    solver._conclude_with_description = lambda *args: (
        concluded.append(args) or SolveResult(status="concluded", steps=0)
    )
    if dispatch is None:
        async def dispatch(*args, **kwargs):
            return DispatchResult()
    solver._dispatch = dispatch
    solver.concluded = concluded
    return solver, logger


def _run_native(solver, *, is_initial=False, category="web"):
    return asyncio.run(
        solver._solve_with_native_session(
            "proj", "intent", category, is_initial, SimpleNamespace()
        )
    )


def test_unknown_provider_tool_is_rejected_before_dispatch(member_factory):
    dispatched = []

    async def dispatch(*args, **kwargs):
        dispatched.append(args[3])
        return DispatchResult()

    async def scenario(executor):
        return [await executor.execute("rm_rf", {"command": "rm -rf /"}, idempotency_key="call-1")]

    runner = _NativeRunner(scenario=scenario)
    solver, _logger = _native_member(member_factory, runner, dispatch=dispatch)
    result = _run_native(solver)

    assert dispatched == []
    assert runner.executed[0]["status"] == "rejected"
    assert "unsupported provider tool: rm_rf" in runner.executed[0]["error"]
    assert result.status == "stalled"
    assert "unsupported provider tool: rm_rf" in (result.error or "")
    assert runner.cancel.is_set()


def test_deprecated_member_action_arguments_are_unwrapped(member_factory):
    dispatched = []

    async def dispatch(project_id, intent_id, category, action, step, session, *, allow_intent):
        dispatched.append((action, allow_intent))
        return DispatchResult(observation=f"ran {action.kind}")

    async def scenario(executor):
        return [
            await executor.execute(
                "member_action",
                {"action": "bash", "args": {"command": "echo hi"}},
                idempotency_key="call-1",
            ),
            await executor.execute(
                "member_action",
                {"action": "bash", "command": "echo plain"},
                idempotency_key="call-2",
            ),
        ]

    runner = _NativeRunner(scenario=scenario)
    solver, _logger = _native_member(member_factory, runner, dispatch=dispatch)
    result = _run_native(solver)

    assert [action.kind for action, _ in dispatched] == ["bash", "bash"]
    assert dispatched[0][0].args["command"] == "echo hi"
    assert dispatched[1][0].args["command"] == "echo plain"
    assert runner.executed[0]["status"] == "ok"
    assert result.status == "done"
    assert solver.concluded


def test_idle_round_with_a_recorded_result_does_not_fabricate_a_conclusion(member_factory):
    async def dispatch(project_id, intent_id, category, action, step, session, *, allow_intent):
        return DispatchResult(graph_action="fact", observation="recorded the claim")

    async def scenario(executor):
        return [
            await executor.execute(
                "publish_fact",
                {"description": "LFI proven", "evidence": "GET /read?file=/etc/hostname"},
                idempotency_key="call-1",
            )
        ]

    runner = _NativeRunner(scenario=scenario)
    solver, _logger = _native_member(member_factory, runner, dispatch=dispatch)
    result = _run_native(solver)

    assert runner.executed[0]["graph_action"] == "fact"
    assert result.status == "done"
    assert solver.concluded == []


def test_wrap_up_turn_may_only_record_results(member_factory):
    dispatched = []

    async def dispatch(project_id, intent_id, category, action, step, session, *, allow_intent):
        dispatched.append(action.kind)
        return DispatchResult()

    async def scenario(executor):
        return [
            await executor.execute("bash", {"command": "id"}, idempotency_key="call-1"),
            await executor.execute("conclude", {"description": "evidence is in"}, idempotency_key="call-2"),
        ]

    runner = _NativeRunner(scenario=scenario, settling=True)
    solver, _logger = _native_member(member_factory, runner, dispatch=dispatch)
    _run_native(solver)

    assert dispatched == ["conclude"]
    assert runner.executed[0]["status"] == "rejected"
    assert "wrap-up phase" in runner.executed[0]["error"]
    assert runner.executed[1]["status"] == "ok"


def test_lost_lease_ends_the_round_without_dispatching(member_factory):
    dispatched = []

    async def dispatch(*args, **kwargs):
        dispatched.append(1)
        return DispatchResult()

    async def scenario(executor):
        return [await executor.execute("bash", {"command": "id"}, idempotency_key="call-1")]

    runner = _NativeRunner(scenario=scenario)
    solver, _logger = _native_member(member_factory, runner, dispatch=dispatch)
    solver._heartbeat = lambda *args: False
    result = _run_native(solver)

    assert dispatched == []
    assert runner.executed[0] == {"status": "lease_lost"}
    assert result.status == "stalled"
    assert result.error == "intent lease lost"
    assert runner.cancel.is_set()


def test_repeated_native_actions_warn_then_break_the_loop(member_factory):
    statuses = iter(["warn", "break"])
    dispatched = []

    async def dispatch(*args, **kwargs):
        dispatched.append(1)
        return DispatchResult()

    async def scenario(executor):
        return [
            await executor.execute("bash", {"command": "cat /flag"}, idempotency_key="call-1"),
            await executor.execute("bash", {"command": "cat /flag2"}, idempotency_key="call-2"),
        ]

    runner = _NativeRunner(scenario=scenario)
    solver, logger = _native_member(member_factory, runner, dispatch=dispatch)
    solver._record_action_signature = lambda action: next(statuses)
    result = _run_native(solver)

    assert solver.observations == [
        "[stuckness] repeated native action; switch exploit class or evidence source"
    ]
    assert dispatched == [1]
    assert runner.executed[0]["status"] == "ok"
    assert runner.executed[1]["status"] == "loop_detected"
    assert result.status == "stalled"
    assert any(event[0] == "member_loop_detected" for event in logger.events)


def test_flag_conflict_is_a_terminal_stall(member_factory):
    async def dispatch(*args, **kwargs):
        raise FlagConflictError("flag already claimed by another member")

    async def scenario(executor):
        return [
            await executor.execute(
                "submit_flag",
                {"flag": "flag{x}", "description": "derived"},
                idempotency_key="call-1",
            )
        ]

    runner = _NativeRunner(scenario=scenario)
    solver, logger = _native_member(member_factory, runner, dispatch=dispatch)
    result = _run_native(solver)

    assert runner.executed[0]["status"] == "flag_conflict"
    assert result.status == "stalled"
    assert result.error_kind == "flag_conflict"
    assert result.retryable is False
    assert "already claimed" in (result.error or "")
    assert any(event[0] == "member_flag_conflict" for event in logger.events)


def test_pentest_guard_block_stops_the_action(member_factory):
    async def dispatch(*args, **kwargs):
        return DispatchResult()

    async def scenario(executor):
        return [await executor.execute("bash", {"command": "rm -rf /"}, idempotency_key="call-1")]

    runner = _NativeRunner(scenario=scenario)
    solver, logger = _native_member(member_factory, runner, dispatch=dispatch)
    solver._guard_check = lambda *args: [
        {"kind": "destructive", "match": "rm -rf /", "rule": "destructive-command"}
    ]
    result = _run_native(solver, category="pentest")

    assert runner.executed[0]["status"] == "guard_blocked"
    assert result.status == "stalled"
    assert result.error_kind == "guard_blocked"
    assert "guard blocked this action (destructive)" in (result.error or "")
    assert any(event[0] == "member_guard_blocked" for event in logger.events)


def test_pentest_guard_warning_does_not_stop_the_action(monkeypatch, member_factory):
    monkeypatch.delenv("IPC_GUARD_ANSWER_MODE", raising=False)
    async def dispatch(*args, **kwargs):
        return DispatchResult()

    async def scenario(executor):
        return [await executor.execute("bash", {"command": "search writeup"}, idempotency_key="call-1")]

    runner = _NativeRunner(scenario=scenario)
    solver, logger = _native_member(member_factory, runner, dispatch=dispatch)
    solver._guard_check = lambda *args: [
        {"kind": "answers", "match": "writeup", "rule": "answer-site"}
    ]
    result = _run_native(solver, category="pentest")

    assert runner.executed[0]["status"] == "ok"
    assert result.status == "done"
    assert solver.concluded
    warned = [event for event in logger.events if event[0] == "member_guard_warned"]
    assert warned and warned[0][2]["mode"] == "warn"


def test_non_initial_round_survives_a_conflicting_reassignment_record(member_factory):
    runner = _NativeRunner(
        record_error=SessionConflict("event key reused"),
        result=SessionResult(
            status="idle", turns=1, text="the conflicting record is ignored; continue the current work"
        ),
    )
    solver, _logger = _native_member(member_factory, runner)
    result = _run_native(solver, is_initial=False)

    assert result.status == "done"
    assert "Continue the web challenge" in runner.initial
    assert runner.recorded == []


def test_provider_error_is_reported_as_retryable(member_factory):
    runner = _NativeRunner(
        error=RetryableProviderError("gateway down", provider="openai", status_code=503)
    )
    solver, logger = _native_member(member_factory, runner)
    result = _run_native(solver)

    assert result.status == "failed"
    assert result.retryable is True
    assert result.error_kind == "provider"
    assert "gateway down" in (result.error or "")
    assert any(event[0] == "member_error" for event in logger.events)


def test_session_rebuild_signal_is_retryable(member_factory):
    runner = _NativeRunner(
        error=SessionNeedsRebuild("poisoned transcript", reason="tool_order")
    )
    solver, logger = _native_member(member_factory, runner)
    result = _run_native(solver)

    assert result.status == "stalled"
    assert result.retryable is True
    assert result.error_kind == "session_rebuild"
    events = [event for event in logger.events if event[0] == "member_session_rebuild_required"]
    assert events and events[0][2]["reason"] == "tool_order"


def test_rotation_request_is_reported_as_no_progress(member_factory):
    runner = _NativeRunner(
        result=SessionResult(status="rotate", turns=3),
        rotation={"reason": "no_progress", "compactions": 2, "without_progress": 2},
    )
    solver, logger = _native_member(member_factory, runner)
    result = _run_native(solver)

    assert result.status == "rotate"
    assert result.error_kind == "no_progress"
    assert result.retryable is True
    events = [
        event for event in logger.events
        if event[0] == "member_session_rotation_requested"
    ]
    assert events and events[0][2]["reason"] == "no_progress"
    assert events[0][2]["compactions"] == 2


def test_settled_wrap_up_without_evidence_is_exhausted(member_factory):
    runner = _NativeRunner(result=SessionResult(status="idle", turns=4, settled=True))
    solver, logger = _native_member(member_factory, runner)
    result = _run_native(solver)

    assert result.status == "exhausted"
    assert result.error_kind == "turn_budget"
    assert solver.concluded == []
    exhausted = [event for event in logger.events if event[0] == "member_task_exhausted"]
    assert exhausted and exhausted[0][2]["settled"] is True


def test_state_writer_passes_the_reason_and_absorbs_failures(member_factory):
    reasons = []
    solver, _logger = member_factory(on_state=reasons.append)
    writer = solver._state_writer()
    assert writer is not None
    writer({"reason": "token-ratio"})
    writer({})

    def boom(reason):
        raise RuntimeError("state write failed")

    solver.deps.on_state = boom
    solver._state_writer()({})

    assert reasons == ["token-ratio", "context-ratio"]
    assert member_factory()[0]._state_writer() is None


def test_compaction_cap_prefers_the_environment_override(monkeypatch, member_factory):
    solver, _logger = member_factory()
    solver.deps.runtime = SimpleNamespace(max_compactions=3)
    monkeypatch.delenv("IPC_MAX_COMPACTIONS_PER_ATTEMPT", raising=False)
    assert solver._max_compactions() == 3

    monkeypatch.setenv("IPC_MAX_COMPACTIONS_PER_ATTEMPT", "7")
    assert solver._max_compactions() == 7

    monkeypatch.setenv("IPC_MAX_COMPACTIONS_PER_ATTEMPT", "not-a-number")
    assert solver._max_compactions() == 3

    solver.deps.runtime = SimpleNamespace(max_compactions="bad")
    assert solver._max_compactions() == 0


def test_semantic_compressor_summarizes_with_the_member_endpoint(monkeypatch, member_factory):
    captured = {}

    class FakeTurn:
        usage = {"prompt_tokens": 10, "output_tokens": 2}
        text = "{}"

    class FakeConversation:
        def __init__(self, config, **kwargs):
            captured["config"] = config
            captured["kwargs"] = kwargs

        def turn(self, messages, system, tools, emit, cancel):
            captured["prompt"] = system
            captured["message_count"] = len(messages)
            return FakeTurn()

    monkeypatch.setattr(
        "backend.members.execution.native.ConversationAdapter", FakeConversation
    )
    solver, _logger = member_factory()
    solver.deps.runtime = SimpleNamespace(
        compaction_timeout=30, compaction_max_output_tokens=2048
    )
    solver.adapter = SimpleNamespace(
        config=LLMConfig(api_format="openai", model="m", reasoning_effort="max")
    )

    compressor = solver._semantic_compressor()
    messages = [{"role": "user", "content": f"step {index}"} for index in range(20)]
    summary, retained = compressor(messages)

    assert isinstance(summary, dict)
    assert retained
    assert captured["config"].reasoning_effort == "low"
    assert captured["kwargs"]["max_output_tokens"] == 2048
    assert captured["kwargs"]["read_timeout"] == 30
    assert captured["message_count"] == 1
    assert compressor.last_metadata["usage"] == {"prompt_tokens": 10, "output_tokens": 2}
    assert "degraded_reason" in compressor.last_metadata


def test_competition_conversation_factory_builds_the_native_runner(member_factory):
    configs = []
    adapter = SimpleNamespace(
        config=LLMConfig(api_format="openai", model="m"),
        turn=lambda *args: None,
        tool_result=lambda *args: {},
    )
    solver, _logger = member_factory(
        competition_conversation_factory=lambda config: configs.append(config) or adapter
    )
    solver.adapter = SimpleNamespace(config=LLMConfig(api_format="mock", model="m"))
    solver._make_standalone_writer = lambda project_id, intent_id: SimpleNamespace(
        session_id="s1"
    )

    runner = solver._make_native_runner([], "proj", "intent", category="web", skills=[])

    assert isinstance(runner, AgentRuntime)
    assert runner.adapter is adapter
    assert configs == [solver.adapter.config]


def test_pentest_runner_seeds_the_shared_board(monkeypatch, member_factory):
    seeded = []

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class FakeDatabase:
        def connect(self):
            return FakeConnection()

    class FakeSessionRunner:
        def __init__(self, store, adapter, executor, **kwargs):
            self.store = store
            self.adapter = adapter
            self.executor = executor
            self.assignment = kwargs.get("assignment")
            self.kwargs = kwargs

    monkeypatch.setattr(
        "backend.members.execution.native.SessionRunner", FakeSessionRunner
    )
    monkeypatch.setattr(
        "backend.competition.collaboration.seed_board",
        lambda conn, project_id, member_name: seeded.append(
            (type(conn).__name__, project_id, member_name)
        ),
    )
    assignment = {"challenge_id": "c1", "session_id": "session-1"}
    solver, _logger = member_factory(
        db=FakeDatabase(),
        competition_assignment=assignment,
        competition_store=object(),
    )
    solver.adapter = SimpleNamespace(
        config=LLMConfig(api_format="mock"),
        turn=lambda *args: None,
        tool_result=lambda *args: {},
    )

    runner = solver._make_native_runner([], "proj", "intent", category="pentest", skills=[])

    assert isinstance(runner, FakeSessionRunner)
    assert runner.assignment is assignment
    assert seeded == [("FakeConnection", "proj", "amber")]

    # Only a pentest seat seeds the shared board; a normal competition seat
    # reuses the same runner contract without touching it.
    web_runner = solver._make_native_runner([], "proj", "intent", category="web", skills=[])
    assert isinstance(web_runner, FakeSessionRunner)
    assert seeded == [("FakeConnection", "proj", "amber")]