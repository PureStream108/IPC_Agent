"""Regression tests for the provider-native tool loop in ``backend.agent.runtime``."""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from backend.agent.runtime import AgentRuntime, SessionResult
from backend.agent.session import SessionNeedsRebuild
from backend.competition.conversation import ToolCall, Turn, TurnTruncated
from tests.agent._fakes import Adapter, AsyncExecutor, Executor, MemoryWriter, runtime


def test_run_returns_rotate_before_calling_the_provider_after_compaction_limit():
    """A compaction at the limit must hand the seat back, not burn a turn."""
    writer = MemoryWriter()
    adapter = Adapter([Turn([{"role": "assistant", "content": "unused"}], [], "unused")])

    result = runtime(
        writer,
        adapter,
        Executor(),
        max_compactions=1,
        context_bytes=16384,
    ).run("x" * 20000)

    assert result.status == "rotate"
    assert adapter.seen == []
    assert writer.checkpoints[-1]["status"] == "rotated"
    assert any(item["kind"] == "context_compacted" for item in writer.items)
    assert any(
        item["kind"] == "status" and item["payload"].get("status") == "session.rotation"
        for item in writer.items
    )


def test_publication_counts_as_progress_but_a_repeated_artifact_does_not():
    writer = MemoryWriter()
    subject = runtime(writer, Adapter([Turn([], [], "")]), Executor())

    assert subject._tool_progress("publish_fact", {}, {"graph_action": "fact"}) is True
    assert subject._tool_progress("bash", {}, {"ok": True}) is False

    artifact = {"process": {"artifacts": {"stdout": {"path": "/tmp/a", "sha256": "h1"}}}}
    assert subject._tool_progress("bash", {}, artifact) is True
    assert subject._tool_progress("bash", {}, artifact) is False


def test_there_is_no_step_budget_but_a_real_repeated_loop_is_detected():
    repeated = Turn(
        [{"role": "assistant", "tool_calls": [{"id": "call"}]}],
        [ToolCall("call", "shell", {"command": "pwd"})],
    )
    with pytest.raises(RuntimeError, match="identical tool batch"):
        runtime(
            MemoryWriter(), Adapter([repeated] * 4), repeated_batch_limit=3
        ).run("start")


def test_progress_over_many_turns_is_not_cut_off_by_default():
    """40 productive turns must run; only max_turns imposes a ceiling."""
    turns = [
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": f"c{index}"}]}],
            [ToolCall(f"c{index}", "shell", {"step": index})],
        )
        for index in range(40)
    ]
    turns.append(Turn([{"role": "assistant", "content": "done"}], [], "done"))
    result = runtime(MemoryWriter(), Adapter(turns)).run("start")
    assert result.status == "idle"
    assert result.turns == 41


def test_max_turns_stops_the_loop_only_when_configured():
    turns = [
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": f"c{index}"}]}],
            [ToolCall(f"c{index}", "shell", {"step": index})],
        )
        for index in range(5)
    ]
    result = runtime(MemoryWriter(), Adapter(turns), max_turns=2).run("start")
    assert result == SessionResult("turn_budget", 2, "")


def test_interrupted_side_effects_are_marked_unknown_after_a_restart():
    writer = MemoryWriter()
    call = ToolCall("crash-call", "shell", {"command": "touch /tmp/x"})

    class FailingExecutor(Executor):
        def execute(self, name, arguments, *, idempotency_key):
            self.calls.append((name, arguments, idempotency_key))
            raise RuntimeError("worker crashed after dispatch")

    first = runtime(
        writer,
        Adapter([Turn([{"role": "assistant", "tool_calls": [{"id": call.id}]}], [call])]),
        FailingExecutor(),
    )
    with pytest.raises(RuntimeError, match="crashed"):
        first.run("start")

    resumed = Adapter([Turn([{"role": "assistant", "content": "resume"}], [], "resume")])
    assert runtime(writer, resumed).run().status == "idle"

    replayed = resumed.seen[0]
    assert any(
        message.get("role") == "tool" and "unknown" in message.get("content", "")
        for message in replayed
    )
    assert sum(item["kind"] == "tool_result" for item in writer.items) == 1


def test_dangling_provider_tool_calls_are_repaired_so_history_stays_valid():
    writer = MemoryWriter()
    writer.append(
        "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "start"}]},
    )
    writer.append(
        "provider:1", "provider_messages",
        {"messages": [{
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "member_action"}},
                {"id": "c2", "type": "function", "function": {"name": "member_action"}},
            ],
        }]},
    )
    writer.append("tool-call:c1", "tool_call", {"id": "c1", "name": "member_action", "arguments": {}})
    writer.append(
        "tool-result:c1", "tool_result",
        {"id": "c1", "message": {"role": "tool", "tool_call_id": "c1", "content": "{}"}},
    )

    adapter = Adapter([Turn([{"role": "assistant", "content": "late"}], [], "late")])
    assert runtime(writer, adapter).run().status == "idle"

    tool_messages = [m for m in adapter.seen[0] if m.get("role") == "tool"]
    assert {m["tool_call_id"] for m in tool_messages} == {"c1", "c2"}
    assert "unknown" in str(tool_messages[-1])


def test_tool_results_are_reattached_to_their_declaring_turn():
    writer = MemoryWriter()
    writer.append(
        "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "start"}]},
    )
    writer.append(
        "provider:1", "provider_messages",
        {"messages": [{
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "member_action"}},
                {"id": "c2", "type": "function", "function": {"name": "member_action"}},
            ],
        }]},
    )
    writer.append(
        "tool-result:c1", "tool_result",
        {"id": "c1", "message": {"role": "tool", "tool_call_id": "c1", "content": "{}"}},
    )
    writer.append(
        "session:user:i001", "provider_messages",
        {"messages": [{"role": "user", "content": "New assigned intent i001"}]},
    )
    writer.append(
        "tool-result:c2", "tool_result",
        {"id": "c2", "message": {"role": "tool", "tool_call_id": "c2", "content": "{}"}},
    )

    adapter = Adapter([Turn([{"role": "assistant", "content": "resume"}], [], "resume")])
    assert runtime(writer, adapter).run().status == "idle"

    replayed = adapter.seen[0]
    assistant_at = next(
        index for index, message in enumerate(replayed)
        if message.get("role") == "assistant" and message.get("tool_calls")
    )
    assert [
        message.get("tool_call_id") for message in replayed[assistant_at + 1:assistant_at + 3]
    ] == ["c1", "c2"]
    assert replayed[assistant_at + 3]["role"] == "user"


def test_a_live_compaction_hands_the_summary_to_the_next_turn():
    writer = MemoryWriter()
    adapter = Adapter([Turn([{"role": "assistant", "content": "done"}], [], "done")])
    result = runtime(
        writer, adapter, context_bytes=16_384,
        compressor=lambda _m: (
            "verified: the flag lives in /flag.txt",
            [{"role": "user", "content": "tail"}],
        ),
    ).run("x" * 20_000)

    assert result.status == "idle"
    assert any(item["kind"] == "context_compacted" for item in writer.items)
    assert "verified: the flag lives in /flag.txt" in adapter.seen[0][0]["content"]


def test_compaction_without_a_compressor_degrades_instead_of_failing():
    """Compaction is an optimisation; losing it must not end the task."""
    writer = MemoryWriter()
    adapter = Adapter([Turn([{"role": "assistant", "content": "done"}], [], "done")])
    result = runtime(writer, adapter, context_bytes=16_384).run("x" * 20_000)

    assert result.status == "idle"
    degraded = [item for item in writer.items if item["kind"] == "error"]
    assert degraded and degraded[0]["payload"]["status"] == "no_compressor"
    assert any(item["kind"] == "context_compacted" for item in writer.items)


def test_a_failing_semantic_compressor_degrades_and_keeps_running():
    writer = MemoryWriter()

    def broken(_messages):
        raise RuntimeError("summarizer endpoint is down")

    adapter = Adapter([Turn([{"role": "assistant", "content": "done"}], [], "done")])
    result = runtime(
        writer, adapter, context_bytes=16_384, compressor=broken
    ).run("y" * 20_000)

    assert result.status == "idle"
    degraded = [item for item in writer.items if item["kind"] == "error"]
    assert degraded[0]["payload"]["status"] == "compressor_failed"
    assert "summarizer endpoint is down" in degraded[0]["payload"]["error"]


def test_compaction_triggers_on_the_token_budget_not_only_bytes():
    writer = MemoryWriter()
    adapter = Adapter([Turn([{"role": "assistant", "content": "ok"}], [], "ok")])
    result = runtime(
        writer, adapter,
        context_bytes=10_000_000,
        context_token_limit=200,
        compaction_trigger_ratio=0.75,
        compressor=lambda _m: ({"verified_facts": []}, [{"role": "user", "content": "tail"}]),
    ).run("z" * 4_000)

    assert result.status == "idle"
    compacted = [item for item in writer.items if item["kind"] == "context_compacted"]
    assert compacted
    checkpoint = writer.checkpoints[0]
    assert checkpoint["reason"] == "token budget"
    assert checkpoint["limit"] == 200


def test_an_unset_token_limit_is_inferred_from_the_adapter_model():
    """The default config value is 0; it must not mean "no token budget"."""
    class Configured(Adapter):
        max_output_tokens = 32_768

        class config:
            model = "claude-opus-4-8"

    writer = MemoryWriter()
    adapter = Configured([Turn([{"role": "assistant", "content": "ok"}], [], "ok")])
    instance = runtime(writer, adapter)
    assert instance.context_token_limit > 100_000

    class Unknown(Adapter):
        class config:
            model = "bespoke-internal-llm"

    assert runtime(
        MemoryWriter(), Unknown([Turn([{"role": "assistant", "content": "ok"}], [], "ok")])
    ).context_token_limit == 0


class _Status400Error(Exception):
    """Stand-in for a strict provider rejecting an invalid tool-order turn."""

    def __init__(self, status_code: int = 400) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


def test_async_tool_order_repair_continues_without_replaying_an_interrupted_call():
    writer = MemoryWriter()
    executor = AsyncExecutor()
    queued = [[{"role": "assistant", "tool_calls": [{
        "id": "interrupted-call", "function": {"name": "shell", "arguments": "{}"},
    }]}]]

    def deliver_after_bootstrap(_runtime):
        return queued.pop(0) if queued else []

    class RecoveringAdapter(Adapter):
        emits_reasoning = True

        def turn(self, messages, system, tools, emit, cancel, emit_reasoning):
            self.seen.append(list(messages))
            emit_reasoning("checking recovered history")
            if len(self.seen) == 1:
                raise _Status400Error()
            if len(self.seen) == 3:
                return Turn([{"role": "assistant", "content": "complete"}], [], "complete")
            return Turn(
                [{"role": "assistant", "tool_calls": [{"id": "recovery-check"}]}],
                [ToolCall("recovery-check", "shell", {"command": "pwd"})],
                "recovered",
            )

    adapter = RecoveringAdapter([])
    result = asyncio.run(runtime(
        writer, adapter, executor, before_turn=deliver_after_bootstrap,
        max_turns=2,
    ).run_async("continue"))

    assert result.status == "idle" and result.turns == 2
    assert len(adapter.seen) == 3
    assert any(message.get("tool_call_id") == "interrupted-call" for message in adapter.seen[1])
    assert executor.calls == [("shell", {"command": "pwd"}, "s1:recovery-check")]
    assert any(item["kind"] == "status" and item["payload"].get("status") == "tool_order_repaired" for item in writer.items)
    assert writer.epoch == 1


def test_an_invalid_tool_order_turn_is_repaired_in_place_before_a_retry():
    """A 400 whose repair changes the projection retries over the fixed history.

    The handler is exercised directly: bootstrap already pre-repairs durable
    poison, so the realistic path for a healable 400 reaching the loop is a
    projection that still carries a fenceable dangling call. ``_handle_turn_failure``
    must return the repaired projection (not raise) so the loop retries.
    """
    writer = MemoryWriter()
    writer.append(
        "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "go"}]},
    )
    inst = runtime(writer, Adapter([]))
    poisoned = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "shell"}}]},
    ]
    repaired = inst._handle_turn_failure(_Status400Error(), poisoned, turn_number=5, repaired_turn=-1)
    assert repaired != poisoned
    assert any(m.get("role") == "tool" for m in repaired)
    healed = [i for i in writer.items if i["kind"] == "status"
              and i["payload"].get("status") == "tool_order_repaired"]
    assert healed


def test_a_second_400_on_an_already_repaired_turn_escalates_to_rebuild():
    """One repair per turn: a persistent 400 after repair must rebuild, not loop."""
    writer = MemoryWriter()
    inst = runtime(writer, Adapter([]))
    clean = [{"role": "user", "content": "go"}]
    with pytest.raises(SessionNeedsRebuild) as caught:
        inst._handle_turn_failure(_Status400Error(), clean, turn_number=5, repaired_turn=5)
    assert caught.value.reason == "invalid_tool_order"


def test_a_400_that_repair_cannot_fix_escalates_to_a_rebuild_without_looping():
    """If repair changes nothing and the 400 persists, rebuild once - no loop."""
    writer = MemoryWriter()
    writer.append(
        "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "go"}]},
    )

    class AlwaysRejects:
        def __init__(self):
            self.calls = 0

        def turn(self, messages, system, tools, emit, cancel):
            self.calls += 1
            raise _Status400Error()

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": str(output)}

    adapter = AlwaysRejects()
    with pytest.raises(SessionNeedsRebuild) as caught:
        runtime(writer, adapter).run(None)
    assert caught.value.reason == "invalid_tool_order"
    assert adapter.calls == 1


def test_a_non_400_provider_error_still_propagates_unchanged():
    """Transient 429/5xx must keep their existing retry path, not self-heal."""
    writer = MemoryWriter()
    writer.append(
        "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "go"}]},
    )

    class RateLimited:
        def turn(self, messages, system, tools, emit, cancel):
            raise _Status400Error(status_code=429)

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": str(output)}

    with pytest.raises(_Status400Error):
        runtime(writer, RateLimited()).run(None)


def test_an_explicit_token_limit_overrides_the_inferred_window():
    class Configured(Adapter):
        class config:
            model = "claude-opus-4-8"

    instance = runtime(
        MemoryWriter(),
        Configured([Turn([{"role": "assistant", "content": "ok"}], [], "ok")]),
        context_token_limit=4_096,
    )
    assert instance.context_token_limit == 4_096


def test_calibration_follows_the_real_prompt_token_count():
    writer = MemoryWriter()
    turn = Turn([{"role": "assistant", "content": "done"}], [], "done")
    turn.usage = {"prompt_tokens": 10_000, "output_tokens": 10}
    instance = runtime(writer, Adapter([turn]), context_token_limit=100_000)
    instance.run("hello world, this is a modest prompt")

    assert instance.calibration > 1.0
    assert writer.calibrations and writer.calibrations[-1] == instance.calibration


def test_a_truncated_turn_is_continued_instead_of_failing_the_session():
    writer = MemoryWriter()
    partial = Turn([{"role": "assistant", "content": "cut off mid-"}], [], "cut off mid-")

    class TruncatingAdapter(Adapter):
        def __init__(self):
            super().__init__([Turn([{"role": "assistant", "content": "finished"}], [], "finished")])
            self.raised = False

        def turn(self, messages, system, tools, emit, cancel):
            self.seen.append(list(messages))
            if not self.raised:
                self.raised = True
                raise TurnTruncated(partial, "max_tokens")
            return self.turns.pop(0)

    adapter = TruncatingAdapter()
    assert runtime(writer, adapter).run("start").status == "idle"

    truncated = [i for i in writer.items if i["payload"].get("truncated") == "max_tokens"]
    assert len(truncated) == 1
    assert truncated[0]["payload"]["messages"][0] == partial.messages[0]
    assert adapter.seen[1][-2] == partial.messages[0]
    assert "stopped at the provider output limit" in adapter.seen[1][-1]["content"]
    assert ("truncated" in [status for _turn, status, _usage in writer.usage])


def test_repeated_truncation_eventually_fails_the_turn():
    writer = MemoryWriter()

    class AlwaysTruncating(Adapter):
        def turn(self, messages, system, tools, emit, cancel):
            raise TurnTruncated(
                Turn([{"role": "assistant", "content": "partial"}], [], "partial"),
                "max_tokens",
            )

    with pytest.raises(RuntimeError, match="kept truncating"):
        runtime(writer, AlwaysTruncating([]), truncation_retry_limit=2).run("start")
    assert writer.checkpoints[-1]["status"] == "truncation_exhausted"


def test_turn_usage_is_reported_to_the_writer_for_calibration():
    writer = MemoryWriter()
    turn = Turn([{"role": "assistant", "content": "done"}], [], "done")
    turn.usage = {"prompt_tokens": 900, "output_tokens": 120}
    runtime(writer, Adapter([turn])).run("start")
    assert writer.usage == [(1, "completed", {"prompt_tokens": 900, "output_tokens": 120})]


def test_a_reused_tool_call_id_with_different_arguments_is_rejected():
    writer = MemoryWriter()
    writer.append("tool-call:c1", "tool_call", {"id": "c1", "name": "shell", "arguments": {"a": 1}})
    writer.append("tool-call:dup", "tool_call", {"id": "c1", "name": "shell", "arguments": {"a": 2}})
    with pytest.raises(RuntimeError, match="reused with different arguments"):
        runtime(writer, Adapter([])).run("start")


def test_async_truncation_continues_and_preserves_partial_evidence():
    class TruncatedAdapter(Adapter):
        def __init__(self):
            super().__init__([])
            self.calls = 0

        def turn(self, messages, system, tools, emit, cancel):
            self.calls += 1
            if self.calls == 1:
                raise TurnTruncated(Turn([{"role": "assistant", "content": "partial evidence"}], text="partial evidence"), "length")
            assert "partial evidence" in str(messages)
            return Turn([{"role": "assistant", "content": "continued"}], text="continued")

    writer = MemoryWriter()
    result = asyncio.run(runtime(writer, TruncatedAdapter()).run_async("start"))
    assert result.status == "idle" and result.text == "continued"
    assert writer.usage[0][1] == "truncated"


def test_async_repeated_tool_batches_are_bounded_with_distinct_call_ids():
    turns = [Turn([{"role": "assistant", "content": "check"}],
                  [ToolCall(f"call-{index}", "shell", {"command": "pwd"})]) for index in range(3)]
    writer = MemoryWriter()
    with pytest.raises(RuntimeError, match="identical tool batch"):
        asyncio.run(runtime(writer, Adapter(turns), repeated_batch_limit=3).run_async("start"))
    assert writer.items[-1]["kind"] == "loop_detected"


def _one_call_turn(call_id: str) -> Turn:
    return Turn(
        [{"role": "assistant", "tool_calls": [{"id": call_id}]}],
        [ToolCall(call_id, "bash", {"command": "id"})],
        "work",
    )


def test_turn_budget_wraps_up_instead_of_stopping():
    """Hitting the turn cap spends a bounded wrap-up, not a hard stop."""
    adapter = Adapter([_one_call_turn(f"c{i}") for i in range(6)])
    runtime = AgentRuntime(
        MemoryWriter(), adapter, Executor(),
        system="s", tools=[], max_turns=2, settle_turns=1,
        settle_instruction="WRAP UP NOW",
    )

    result = runtime.run("go")

    assert result.status == "turn_budget"
    assert result.settled is True
    assert len(adapter.seen) == 3, "two budget turns plus exactly one wrap-up turn"
    assert sum(
        1 for messages in adapter.seen for message in messages
        if message.get("content") == "WRAP UP NOW"
    ) == 1


def test_turn_budget_without_settle_turns_stops_immediately():
    adapter = Adapter([_one_call_turn(f"c{i}") for i in range(6)])
    runtime = AgentRuntime(MemoryWriter(), adapter, Executor(), system="s", tools=[], max_turns=2)

    result = runtime.run("go")

    assert result.status == "turn_budget"
    assert result.settled is False
    assert len(adapter.seen) == 2


def test_event_recording_only_runtime_cannot_run_and_a_new_session_needs_input():
    """Recording-only writers and empty bootstrap messages must fail loudly."""
    recording_only = AgentRuntime(MemoryWriter(), None, None, system="solve", tools=[])
    with pytest.raises(RuntimeError, match="event recording only"):
        recording_only.run("hello")

    empty = AgentRuntime(MemoryWriter(), Adapter([]), Executor(), system="solve", tools=[])
    with pytest.raises(ValueError, match="initial message"):
        empty.run("   ")


def test_progress_probe_replaces_the_builtin_checks_and_a_failure_means_no_progress():
    probed = []

    def probe(name, arguments, output):
        probed.append((name, arguments, output))
        if name == "explodes":
            raise RuntimeError("probe unavailable")
        return name == "fact"

    instance = runtime(MemoryWriter(), Adapter([]), progress_probe=probe)
    assert instance._tool_progress("fact", {"claim": "x"}, {"ok": True}) is True
    assert instance._tool_progress("explodes", {}, {}) is False
    assert probed == [
        ("fact", {"claim": "x"}, {"ok": True}),
        ("explodes", {}, {}),
    ]


def test_builtin_progress_evidence_covers_pentest_terminals_artifacts_and_junk():
    instance = runtime(MemoryWriter(), Adapter([]))

    assert instance._tool_progress("bash", {}, "plain text") is False
    assert instance._tool_progress("record", {}, {"graph_action": "pentest"}) is True
    assert instance._tool_progress("pentest_board", {}, {"graph_action": "pentest"}) is False
    assert instance._tool_progress("done", {}, {"terminal": "solved"}) is True
    assert instance._tool_progress(
        "bash", {}, {"process": {"artifacts": {"stdout": "not-an-entry"}}}
    ) is False
    assert instance._tool_progress(
        "bash",
        {},
        {"process": {"artifacts": {"stdout": {"path": "/tmp/a", "sha256": "h"}}}},
    ) is True

    instance._note_tool_progress(ToolCall("c1", "done", {}), {"terminal": "flag"})
    assert instance._progress_since_last_compaction is True
    assert instance._last_progress_reason == "done"


def test_before_turn_and_reasoning_are_wired_into_the_sync_loop():
    writer = MemoryWriter()
    injected = [{"role": "user", "content": "fresh evidence"}]
    reasoning = []

    class ReasoningAdapter(Adapter):
        emits_reasoning = True

        def turn(self, messages, system, tools, emit, cancel, emit_reasoning):
            self.seen.append(list(messages))
            emit_reasoning("checking the scoreboard")
            emit("done")
            return Turn([{"role": "assistant", "content": "done"}], [], "done")

    adapter = ReasoningAdapter([])
    result = runtime(
        writer, adapter, before_turn=lambda _runtime: injected,
        emit_reasoning=reasoning.append,
    ).run("start")

    assert result.status == "idle"
    assert adapter.seen[0][-1] == {"role": "user", "content": "fresh evidence"}
    assert reasoning == ["checking the scoreboard"]


def test_the_sync_loop_retries_over_a_repaired_projection_after_a_tool_order_400():
    writer = MemoryWriter()
    writer.append(
        "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "go"}]},
    )
    pending = {"inject": True}

    def before_turn(_runtime):
        if not pending["inject"]:
            return []
        pending["inject"] = False
        writer.append(
            "tool-call:late", "tool_call",
            {"id": "late", "name": "shell", "arguments": {}},
        )
        return [{"role": "assistant", "tool_calls": [
            {"id": "late", "function": {"name": "shell"}},
        ]}]

    class RejectingOnce(Adapter):
        def __init__(self):
            super().__init__([Turn([{"role": "assistant", "content": "healed"}], [], "healed")])
            self.calls = 0

        def turn(self, messages, system, tools, emit, cancel):
            self.calls += 1
            self.seen.append(list(messages))
            if self.calls == 1:
                raise _Status400Error()
            emit("healed")
            return self.turns.pop(0)

    adapter = RejectingOnce()
    result = runtime(writer, adapter, before_turn=before_turn).run(None)

    assert result.status == "idle"
    assert adapter.calls == 2
    assert any(
        message.get("role") == "tool" and "unknown" in message.get("content", "")
        for message in adapter.seen[1]
    )
    statuses = [
        item["payload"].get("status")
        for item in writer.items if item["kind"] == "status"
    ]
    assert "tool_order_repaired" in statuses


def test_cancellation_stops_the_loop_before_the_provider_or_the_first_tool():
    pre_cancelled = threading.Event()
    pre_cancelled.set()
    adapter = Adapter([])
    result = runtime(MemoryWriter(), adapter, cancel=pre_cancelled).run("start")
    assert result.status == "cancelled"
    assert result.turns == 0
    assert adapter.seen == []
    async_result = asyncio.run(
        runtime(MemoryWriter(), Adapter([]), cancel=pre_cancelled).run_async("start")
    )
    assert async_result.status == "cancelled"

    cancel = threading.Event()

    class CancellingAfterTurn(Adapter):
        def turn(self, messages, system, tools, emit, cancel_event):
            self.seen.append(list(messages))
            turn = self.turns.pop(0)
            emit(turn.text)
            cancel.set()
            return turn

    call = ToolCall("c1", "shell", {"command": "id"})
    turn = Turn([{"role": "assistant", "tool_calls": [{"id": call.id}]}], [call], "working")
    writer = MemoryWriter()
    result = runtime(writer, CancellingAfterTurn([turn]), cancel=cancel).run("start")
    assert result.status == "cancelled"
    assert not [item for item in writer.items if item["kind"] == "tool_call"]
    closed = [item for item in writer.items if item["kind"] == "tool_result"]
    assert [item["payload"]["id"] for item in closed] == ["c1"]
    assert "cancelled before this call was executed" in str(closed[0]["payload"]["message"])

    cancel.clear()
    async_writer = MemoryWriter()
    async_result = asyncio.run(
        runtime(
            async_writer, CancellingAfterTurn([turn]), cancel=cancel,
        ).run_async("start")
    )
    assert async_result.status == "cancelled"
    assert not [item for item in async_writer.items if item["kind"] == "tool_call"]
    closed = [item for item in async_writer.items if item["kind"] == "tool_result"]
    assert [item["payload"]["id"] for item in closed] == ["c1"]
    assert "cancelled before this call was executed" in str(closed[0]["payload"]["message"])


class ImmediateExecutor(Executor):
    """Executor whose async surface is a plain function, not a coroutine."""

    def execute_async(self, name, arguments, *, idempotency_key):
        self.calls.append((name, arguments, idempotency_key))
        return {"ok": True}


def test_parallel_safe_calls_run_in_one_group_and_keep_provider_order():
    writer = MemoryWriter()
    executor = AsyncExecutor()
    read_a = ToolCall("p1", "read_a", {"n": 1})
    read_b = ToolCall("p2", "read_b", {"n": 2})
    write = ToolCall("s1", "write", {"n": 3})
    turn = Turn(
        [{"role": "assistant", "tool_calls": [
            {"id": call.id} for call in (read_a, read_b, write)
        ]}],
        [read_a, read_b, write],
        "working",
    )
    final = Turn([{"role": "assistant", "content": "done"}], [], "done")
    instance = runtime(
        writer, Adapter([turn, final]), executor,
        parallel_safe=lambda name: name.startswith("read"),
    )

    result = asyncio.run(instance.run_async("start"))

    assert result.status == "idle"
    assert [name for name, _arguments, _key in executor.calls] == [
        "read_a", "read_b", "write",
    ]
    assert [
        item["payload"]["id"]
        for item in writer.items if item["kind"] == "tool_call"
    ] == ["p1", "p2", "s1"]
    assert [
        item["payload"]["id"]
        for item in writer.items if item["kind"] == "tool_result"
    ] == ["p1", "p2", "s1"]


def test_a_failing_parallel_tool_keeps_its_successful_siblings_results():
    class ExplodingExecutor(AsyncExecutor):
        async def execute_async(self, name, arguments, *, idempotency_key):
            self.calls.append((name, arguments, idempotency_key))
            await asyncio.sleep(0)
            if name == "boom":
                raise RuntimeError("tool exploded")
            return {"ok": True}

    writer = MemoryWriter()
    turn = Turn(
        [{"role": "assistant", "tool_calls": [{"id": "a"}, {"id": "b"}]}],
        [ToolCall("a", "read", {}), ToolCall("b", "boom", {})],
        "working",
    )
    instance = runtime(
        writer, Adapter([turn]), ExplodingExecutor(),
        parallel_safe=lambda _name: True,
    )

    with pytest.raises(RuntimeError, match="tool exploded"):
        asyncio.run(instance.run_async("start"))

    assert [
        item["payload"]["id"]
        for item in writer.items if item["kind"] == "tool_result"
    ] == ["a"]


def test_a_synchronous_execute_async_result_does_not_need_awaiting():
    writer = MemoryWriter()
    call = ToolCall("i1", "read", {})
    turn = Turn(
        [{"role": "assistant", "tool_calls": [{"id": "i1"}]}], [call], "working",
    )
    final = Turn([{"role": "assistant", "content": "done"}], [], "done")
    executor = ImmediateExecutor()

    result = asyncio.run(
        runtime(writer, Adapter([turn, final]), executor).run_async("start")
    )

    assert result.status == "idle"
    assert executor.calls == [("read", {}, "s1:i1")]


def test_async_turn_budget_settles_instead_of_stopping():
    turns = [
        _one_call_turn("c1"),
        Turn([{"role": "assistant", "content": "wrapped up"}], [], "wrapped up"),
    ]
    instance = AgentRuntime(
        MemoryWriter(), Adapter(turns), Executor(),
        system="solve", tools=[], max_turns=1, settle_turns=1,
        settle_instruction="WRAP UP NOW",
    )

    result = asyncio.run(instance.run_async("go"))

    assert result.status == "idle"
    assert result.settled is True
    assert result.turns == 2


def test_provider_progress_callbacks_report_lifecycle_and_recon_context():
    class ProgressWriter(MemoryWriter):
        def __init__(self):
            super().__init__()
            self.progress = []

        def record_provider_progress(self, turn, status, seconds):
            self.progress.append((turn, status, round(seconds, 6)))

    class HookedAdapter(Adapter):
        on_first_response = None
        on_first_content = None
        on_progress = None

        def turn(self, messages, system, tools, emit, cancel):
            self.seen.append(list(messages))
            emit("hello")
            self.on_first_content()
            self.on_progress()
            return Turn([{"role": "assistant", "content": "done"}], [], "done")

    writer = ProgressWriter()
    adapter = HookedAdapter([])
    instance = runtime(writer, adapter)
    instance.recon_sequences = ["nmap -p- target"]

    assert instance.run("go").status == "idle"

    assert [status for _turn, status, _seconds in writer.progress] == [
        "provider.started",
        "provider.first_response",
        "provider.first_content",
        "provider.progress",
        "provider.completed",
    ]
    recon = [
        item["payload"] for item in writer.items
        if item["kind"] == "status"
        and item["payload"].get("status") == "recon.in_provider_context"
    ]
    assert recon == [{
        "status": "recon.in_provider_context",
        "turn": 1,
        "sequences": ["nmap -p- target"],
    }]


def test_a_400_is_detected_through_a_response_object_and_other_errors_are_left_alone():
    class Response:
        status_code = 400

    class WrappedError(Exception):
        response = Response()

    instance = runtime(MemoryWriter(), Adapter([]))
    assert instance._is_invalid_tool_order_turn(WrappedError()) is True
    assert instance._is_invalid_tool_order_turn(_Status400Error(status_code=429)) is False
    assert instance._is_invalid_tool_order_turn(RuntimeError("boom")) is False


class _ResponsesAdapter(Adapter):
    """Fake adapter whose wire messages and tool results use Responses items."""

    def tool_result(self, call, output):
        return {"type": "function_call_output", "call_id": call.id, "output": str(output)}


def _responses_call(call_id: str, command: str = "id") -> dict:
    return {
        "type": "function_call",
        "call_id": call_id,
        "name": "bash",
        "arguments": json.dumps({"command": command}),
    }


def test_guard_cancel_closes_the_remaining_responses_function_call():
    writer = MemoryWriter()
    first = ToolCall("call_00_first", "bash", {"command": "blocked"})
    second = ToolCall("call_01_second", "bash", {"command": "ls"})
    turn = Turn(
        [_responses_call(first.id, "blocked"), _responses_call(second.id, "ls")],
        [first, second],
        "working",
    )

    class GuardCancellingExecutor(Executor):
        def __init__(self):
            super().__init__()
            self.subject = None

        async def execute_async(self, name, arguments, *, idempotency_key):
            self.calls.append((name, arguments, idempotency_key))
            self.subject.cancel.set()
            return {"status": "guard_blocked"}

    executor = GuardCancellingExecutor()
    instance = runtime(writer, _ResponsesAdapter([turn]), executor)
    executor.subject = instance

    result = asyncio.run(instance.run_async("start"))

    assert result.status == "cancelled"
    assert executor.calls == [("bash", {"command": "blocked"}, "s1:" + first.id)]
    assert [
        item["payload"]["id"] for item in writer.items if item["kind"] == "tool_call"
    ] == [first.id]
    outputs = [
        item["payload"]["message"] for item in writer.items
        if item["kind"] == "tool_result"
    ]
    assert [item["call_id"] for item in outputs] == [first.id, second.id]
    assert all(item["type"] == "function_call_output" for item in outputs)
    assert "unknown" in outputs[-1]["output"]
    replay = instance._history()
    assert [item.get("type") for item in replay] == [
        None, "function_call", "function_call", "function_call_output", "function_call_output",
    ]


def test_responses_dangling_function_call_is_fenced_on_bootstrap():
    writer = MemoryWriter()
    first = _responses_call("call_00_first")
    second = _responses_call("call_01_second")
    first_output = {"type": "function_call_output", "call_id": "call_00_first", "output": "{}"}
    writer.append(
        "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "start"}]},
    )
    writer.append("provider:1", "provider_messages", {"messages": [first, second]})
    writer.append(
        "tool-result:call_00_first", "tool_result",
        {"id": "call_00_first", "message": first_output},
    )
    adapter = _ResponsesAdapter([Turn([{"role": "assistant", "content": "late"}], [], "late")])

    assert runtime(writer, adapter).run().status == "idle"

    replayed = adapter.seen[0]
    assert replayed[0] == {"role": "user", "content": "start"}
    assert replayed[1:3] == [first, second]
    assert replayed[3] == first_output
    assert replayed[4]["type"] == "function_call_output"
    assert replayed[4]["call_id"] == "call_01_second"
    assert "unknown" in replayed[4]["output"]
    assert not any(item.get("role") == "user" for item in replayed[1:])


def test_responses_tool_results_are_reattached_before_a_later_user_message():
    writer = MemoryWriter()
    first = _responses_call("call_00_first")
    second = _responses_call("call_01_second")
    first_output = {"type": "function_call_output", "call_id": "call_00_first", "output": "one"}
    second_output = {"type": "function_call_output", "call_id": "call_01_second", "output": "two"}
    writer.append(
        "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "start"}]},
    )
    writer.append("provider:1", "provider_messages", {"messages": [first, second]})
    writer.append(
        "tool-result:call_00_first", "tool_result",
        {"id": "call_00_first", "message": first_output},
    )
    writer.append(
        "session:user:continue", "user_message",
        {"messages": [{"role": "user", "content": "Continue"}]},
    )
    writer.append(
        "tool-result:call_01_second", "tool_result",
        {"id": "call_01_second", "message": second_output},
    )
    adapter = _ResponsesAdapter([Turn([{"role": "assistant", "content": "done"}], [], "done")])

    assert runtime(writer, adapter).run().status == "idle"

    replayed = adapter.seen[0]
    assert [item.get("role") or item.get("type") for item in replayed] == [
        "user", "function_call", "function_call", "function_call_output",
        "function_call_output", "user",
    ]
    assert replayed[3] == first_output
    assert replayed[4] == second_output
    assert replayed[5] == {"role": "user", "content": "Continue"}


def test_a_400_on_responses_dangling_calls_is_repaired_in_place():
    writer = MemoryWriter()
    writer.append(
        "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "start"}]},
    )
    instance = runtime(writer, _ResponsesAdapter([]))
    poisoned = [
        {"role": "user", "content": "go"},
        _responses_call("call_00_first"),
        _responses_call("call_01_second"),
    ]

    repaired = instance._handle_turn_failure(
        _Status400Error(), poisoned, turn_number=5, repaired_turn=-1,
    )

    assert repaired[:3] == poisoned
    assert [item["call_id"] for item in repaired[3:]] == [
        "call_00_first", "call_01_second",
    ]
    assert all("unknown" in item["output"] for item in repaired[3:])
    assert any(
        item["kind"] == "status" and item["payload"].get("status") == "tool_order_repaired"
        for item in writer.items
    )
