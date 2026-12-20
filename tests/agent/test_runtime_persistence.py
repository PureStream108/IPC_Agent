"""Durable transcript contracts for ``backend.agent.runtime``.

Covers content-addressed event keys, the incremental history cache, compaction
durability, writer adapters and the native message shape the runtime persists.
"""

from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from backend.agent.runtime import (
    AgentRuntime,
    AgentSessionWriter,
    AssignmentSessionWriter,
    SessionResult,
)
from backend.agent.session import SessionConflict, SessionNeedsRebuild
from backend.competition.conversation import ToolCall, Turn
from backend.core.config import LLMConfig
from backend.members.adapters import MemberAction
from backend.members.member_tools import (
    MEMBER_TOOLS,
    action_payload,
    is_parallel_safe,
    is_terminal,
    tool_call_for_action,
)
from backend.members.mock_adapter import MockAdapter
from tests.agent._fakes import (
    Adapter,
    AsyncExecutor,
    Executor,
    MemoryWriter,
    runtime,
)


def _compact_runtime(**kwargs) -> AgentRuntime:
    return AgentRuntime(
        MemoryWriter(),
        None,
        None,
        system="ipc",
        tools=[],
        compressor=lambda _messages: (
            {"facts": ["workflow confirmed"]},
            [{"role": "user", "content": "recent tail"}],
        ),
        **kwargs,
    )


def _long(content: str) -> list[dict]:
    return [{"role": "user", "content": content * 400}]


def _keys(runtime: AgentRuntime, kind: str) -> list[str]:
    return [item["event_key"] for item in runtime.writer.items if item["kind"] == kind]


def test_same_turn_recompaction_gets_distinct_keys():
    runtime = _compact_runtime(context_token_limit=100, compaction_trigger_ratio=0.1)

    runtime._compact(_long("a"), 67)
    runtime._compact(_long("b"), 67)

    keys = _keys(runtime, "context_compacted")
    assert len(keys) == 2
    assert keys[0] != keys[1]
    assert all(key.startswith("compact:1:67:") for key in keys)


def test_identical_recompaction_keeps_the_start_event_idempotent():
    runtime = _compact_runtime(context_token_limit=100, compaction_trigger_ratio=0.1)
    messages = _long("same")

    runtime._compact(messages, 67)
    runtime._compact(messages, 67)

    starts = [
        item["event_key"]
        for item in runtime.writer.items
        if isinstance(item.get("payload"), dict)
        and item["payload"].get("status") == "compaction.started"
    ]
    assert len(starts) == 1


def test_compaction_attempt_cap_stops_appending():
    runtime = _compact_runtime(
        context_token_limit=100,
        compaction_trigger_ratio=0.1,
        max_compactions_per_turn=2,
    )

    for index in range(5):
        runtime._compact([{"role": "user", "content": "z" * (5000 + index)}], 67)

    assert len(_keys(runtime, "context_compacted")) == 2
    skipped = [
        item for item in runtime.writer.items
        if isinstance(item.get("payload"), dict)
        and item["payload"].get("status") == "compaction.skipped"
    ]
    assert len(skipped) == 1


def test_manual_compaction_keeps_its_counter_key():
    runtime = _compact_runtime()
    history = [{"role": "user", "content": "q0"}]
    history.extend(
        {"role": "assistant", "content": f"step {index} " + "q" * 100}
        for index in range(12)
    )

    runtime._compact(history, 3, force=True)

    manual = [key for key in (item["event_key"] for item in runtime.writer.items) if ":manual:" in key]
    assert manual
    assert manual[0].startswith("compact-start:manual:1:")
    assert "compact:manual:1:1" in manual


def test_provider_key_is_content_addressed_but_keeps_the_turn_readable():
    runtime = _compact_runtime()

    first = runtime._content_key("provider", 7, {"text": "a"})
    repeat = runtime._content_key("provider", 7, {"text": "a"})
    different = runtime._content_key("provider", 7, {"text": "b"})

    assert first == repeat
    assert first != different
    # the resume path reads the completed turn from the segment after the prefix
    assert first.partition(":")[2].partition(":")[0] == "7"


def _history_runtime(writer, **kwargs):
    return AgentRuntime(
        writer,
        None,
        None,
        system="system",
        tools=[],
        context_bytes=1_000_000,
        **kwargs,
    )


def test_history_only_reads_the_increment():
    writer = MemoryWriter()
    runtime = _history_runtime(writer)

    writer.append("session:user:initial", "provider_messages", {"messages": [{"role": "user", "content": "hi"}]})
    assert [m["content"] for m in runtime._history()] == ["hi"]
    assert runtime.history_events_read == 1

    writer.append("provider:1", "provider_messages", {"messages": [{"role": "assistant", "content": "step 1"}]})
    writer.append("tool-call:1", "tool_call", {"id": "c1", "name": "bash", "arguments": {}})
    writer.append("tool-result:1", "tool_result", {"id": "c1", "message": {"role": "tool", "content": "out"}})

    messages = runtime._history()
    assert [m["content"] for m in messages] == ["hi", "step 1", "out"]
    assert runtime.history_events_read == 3

    runtime._history()
    assert runtime.history_events_read == 0


def test_history_applies_a_compaction_event_arriving_as_an_increment():
    writer = MemoryWriter()
    runtime = _history_runtime(writer)
    writer.append("session:user:initial", "provider_messages", {"messages": [{"role": "user", "content": "hi"}]})
    runtime._history()

    compacted = {
        "summary": {"text": "summary"},
        "messages": [{"role": "user", "content": "summary"}, {"role": "user", "content": "recent"}],
    }
    writer.append("compact:1:1", "context_compacted", compacted)
    messages = runtime._history()
    assert "compacted context summary" in messages[0]["content"]
    assert messages[-1]["content"] == "recent"
    assert [m["content"] for m in messages[1:]] == ["summary", "recent"]
    assert runtime.history_events_read == 1


def test_call_state_uses_an_index_and_stays_current():
    writer = MemoryWriter()
    runtime = _history_runtime(writer)
    call = ToolCall(id="call-1", name="bash", arguments={})
    runtime.record_tool_call(call)
    assert runtime.call_state("call-1") == "pending"
    runtime.record_tool_result(call, {"role": "tool", "content": "ok"})
    assert runtime.call_state("call-1") == "done"
    assert runtime.call_state("unknown") is None


def _compaction_runtime(tokens, state_writer, ratio=0.85):
    writer = MemoryWriter()
    runtime = _history_runtime(
        writer,
        context_token_limit=1000,
        compaction_trigger_ratio=0.75,
        state_write_ratio=ratio,
        state_writer=state_writer,
    )
    messages = [{"role": "user", "content": "x" * 100}]
    runtime._needs_compaction = lambda _messages: (True, {"reason": "token budget", "tokens": tokens})
    return runtime, messages


def test_state_writer_fires_above_the_ratio():
    seen = []
    runtime, messages = _compaction_runtime(900, seen.append)
    runtime._compact(messages, turn=1)
    assert seen and seen[0]["reason"] == "context-ratio"
    assert seen[0]["ratio"] == pytest.approx(0.9)


def test_state_writer_is_silent_below_the_ratio():
    seen = []
    runtime, messages = _compaction_runtime(500, seen.append)
    runtime._compact(messages, turn=1)
    assert seen == []


def test_state_writer_does_not_repeat_within_a_cycle():
    seen = []
    runtime, _messages = _compaction_runtime(950, seen.append)
    runtime._maybe_write_state({"tokens": 950})
    runtime._maybe_write_state({"tokens": 950})
    assert len(seen) == 1


class RecordingExecutor:
    def __init__(self):
        self.calls = []

    def execute(self, name, arguments, *, idempotency_key):
        del idempotency_key
        self.calls.append((name, arguments))
        return {"status": "ok", "tool": name}


def _mock_runtime(adapter, executor, writer):
    return AgentRuntime(
        writer, adapter, executor, system="solve", tools=list(MEMBER_TOOLS),
        parallel_safe=is_parallel_safe, is_terminal=is_terminal,
    )


def test_script_produces_one_native_tool_call_per_action():
    script = [
        {"action": "bash", "command": "echo recon", "thought": "look around"},
        {"action": "memory", "query": "web sqli"},
        {"action": "done", "reason": "finished"},
    ]
    adapter = MockAdapter(LLMConfig(api_format="mock"), script=script)
    executor = RecordingExecutor()
    writer = MemoryWriter()
    result = asyncio.run(_mock_runtime(adapter, executor, writer).run_async("start"))

    assert result.status == "idle"
    expected = [tool_call_for_action(action) for action in script]
    assert [(name, args) for name, args in executor.calls] == [
        (name, arguments) for name, arguments in expected
    ]
    for (name, arguments), scripted in zip(executor.calls, script):
        action = MemberAction.from_obj(action_payload(name, arguments))
        assert action.kind == scripted["action"]
    calls = [item for item in writer.items if item["kind"] == "tool_call"]
    results = [item for item in writer.items if item["kind"] == "tool_result"]
    assert len(calls) == len(results) == len(script)
    assert [item["payload"]["name"] for item in calls] == [
        name for name, _ in executor.calls
    ]


def test_assistant_messages_carry_the_provider_tool_calls_shape():
    script = [{"action": "bash", "command": "id", "thought": "who am i"}]
    adapter = MockAdapter(LLMConfig(api_format="mock"), script=script)
    executor = RecordingExecutor()
    writer = MemoryWriter()
    asyncio.run(_mock_runtime(adapter, executor, writer).run_async("start"))

    provider_events = [
        item for item in writer.items if item["kind"] == "provider_messages"
    ]
    messages = [
        message
        for event in provider_events
        for message in event["payload"]["messages"]
    ]
    assistant = next(m for m in messages if m["role"] == "assistant")
    assert assistant["role"] == "assistant"
    tool_calls = assistant["tool_calls"]
    assert len(tool_calls) == 1
    assert tool_calls[0]["function"]["name"] == "bash"
    assert tool_calls[0]["id"].startswith("mock-")
    assert tool_calls[0]["id"] != "mock-"
    assert len(tool_calls[0]["id"]) > len("mock-")

def test_fresh_mock_adapters_do_not_reuse_tool_call_ids():
    script = [{"action": "bash", "command": "id"}]
    first = MockAdapter(LLMConfig(api_format="mock"), script=script).turn(
        [], "sys", [], lambda _text: None, lambda: None
    )
    second = MockAdapter(LLMConfig(api_format="mock"), script=script).turn(
        [], "sys", [], lambda _text: None, lambda: None
    )

    assert first.tools and second.tools
    assert first.tools[0].id != second.tools[0].id
    assert first.tools[0].id.startswith("mock-")
    assert second.tools[0].id.startswith("mock-")


def test_script_exhaustion_finishes_idle_without_inventing_actions():
    script = [{"action": "bash", "command": "echo once"}]
    adapter = MockAdapter(LLMConfig(api_format="mock"), script=script)
    executor = RecordingExecutor()
    writer = MemoryWriter()
    result = asyncio.run(_mock_runtime(adapter, executor, writer).run_async("start"))

    assert result.status == "idle"
    assert [name for name, _ in executor.calls] == ["bash"]
    provider_events = [
        item for item in writer.items if item["kind"] == "provider_messages"
    ]
    last = provider_events[-1]["payload"]["messages"][-1]
    assert last["role"] == "assistant"
    assert not last.get("tool_calls")


def test_no_script_echoes_and_produces_no_tool_calls():
    adapter = MockAdapter(LLMConfig(api_format="mock"))
    executor = RecordingExecutor()
    writer = MemoryWriter()
    result = asyncio.run(_mock_runtime(adapter, executor, writer).run_async("hello mock"))

    assert result.status == "idle"
    assert executor.calls == []
    assert "hello mock" in result.text


def test_decide_surface_still_maps_a_scripted_action():
    """``decide`` stays the single-step surface; it must not consume the stream script."""
    script = [{"action": "bash", "command": "id"}]
    adapter = MockAdapter(LLMConfig(api_format="mock"), script=script)
    action = adapter.decide({"step": 1})
    assert action.kind == "bash"
    assert action.args["command"] == "id"
    assert adapter._stream_script == script
    assert adapter.provider_session_id == "mock-session"


def test_native_messages_and_tool_results_are_persisted_in_order():
    writer = MemoryWriter()
    executor = Executor()
    adapter = Adapter([
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": "c1"}]}],
            [ToolCall("c1", "shell", {"command": "id"})],
            "working",
        ),
        Turn([{"role": "assistant", "content": "done"}], [], "done"),
    ])
    result = runtime(writer, adapter, executor).run("start")

    assert result == SessionResult("idle", 2, "done")
    assert executor.calls == [("shell", {"command": "id"}, "s1:c1")]
    assert [item["kind"] for item in writer.items] == [
        "provider_messages", "provider_messages", "tool_call", "tool_result",
        "provider_messages",
    ]
    assert writer.checkpoints[-1]["status"] == "idle"


def test_restored_history_does_not_re_add_the_bootstrap_prompt():
    writer = MemoryWriter()
    runtime(
        writer, Adapter([Turn([{"role": "assistant", "content": "pause"}], [], "pause")])
    ).run("original")
    runtime(
        writer, Adapter([Turn([{"role": "assistant", "content": "resume"}], [], "resume")])
    ).run()

    initial = [item for item in writer.items if item["event_key"] == "session:user:initial"]
    assert len(initial) == 1
    # provider events are content-addressed: provider:{turn}:{digest}
    assert any(
        item["event_key"].startswith("provider:")
        and ":2:" in item["event_key"]
        for item in writer.items
    )


def test_a_compaction_summary_leads_the_rebuilt_projection():
    writer = MemoryWriter()
    writer.append(
        "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "start"}]},
    )
    writer.append(
        "compact:4", "context_compacted",
        {
            "summary": "verified: /admin accepts a forged token; do not retry SQLi",
            "messages": [{"role": "user", "content": "recent tail"}],
        },
    )
    adapter = Adapter([Turn([{"role": "assistant", "content": "ok"}], [], "ok")])
    assert runtime(writer, adapter).run().status == "idle"

    first = adapter.seen[0][0]
    assert "[compacted context summary]" in first["content"]
    assert "do not retry SQLi" in first["content"]
    assert adapter.seen[0][1] == {"role": "user", "content": "recent tail"}


def test_a_follow_up_message_reaches_the_provider_instead_of_replaying_the_first():
    """A second operator message in a live session must be recorded.

    Without this, the loop rebuilds the old transcript, never sees the new
    question and answers the previous one again - the conversation silently
    stops responding to input.
    """
    writer = MemoryWriter()

    class Echo:
        """Mimics a provider: answers whatever the newest user message says."""

        def __init__(self):
            self.prompts: list[str] = []

        def turn(self, messages, system, tools, emit, cancel):
            latest = next(
                message["content"] for message in reversed(messages)
                if message.get("role") == "user"
            )
            self.prompts.append(latest)
            return Turn([{"role": "assistant", "content": f"re: {latest}"}], [], f"re: {latest}")

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": str(output)}

    adapter = Echo()
    assert runtime(writer, adapter).run("first question").text == "re: first question"
    assert runtime(writer, adapter).run("second question").text == "re: second question"
    assert runtime(writer, adapter).run("third question").text == "re: third question"
    assert adapter.prompts == ["first question", "second question", "third question"]

    recorded = [
        message["content"]
        for item in writer.items
        if item["kind"] in ("provider_messages", "user_message")
        for message in item["payload"]["messages"]
        if message.get("role") == "user"
    ]
    assert recorded == ["first question", "second question", "third question"]


def test_resuming_without_new_input_does_not_duplicate_the_last_message():
    """A watchdog takeover or restart resumes the same session with no input."""
    writer = MemoryWriter()
    adapter = Adapter([
        Turn([{"role": "assistant", "content": "a"}], [], "a"),
        Turn([{"role": "assistant", "content": "b"}], [], "b"),
        Turn([{"role": "assistant", "content": "c"}], [], "c"),
    ])
    runtime(writer, adapter).run("only question")
    runtime(writer, adapter).run(None)
    runtime(writer, adapter).run("only question")

    users = [
        message
        for item in writer.items
        if item["kind"] in ("provider_messages", "user_message")
        for message in item["payload"]["messages"]
        if message.get("role") == "user"
    ]
    assert users == [{"role": "user", "content": "only question"}]


def test_a_recorded_user_message_event_is_projected_into_the_history():
    """``user_message`` is how Ops seeds pre-runtime history; it must project."""
    writer = MemoryWriter()
    writer.append(
        "session:bootstrap", "user_message",
        {"messages": [{"role": "user", "content": "history from before"}]},
    )
    adapter = Adapter([Turn([{"role": "assistant", "content": "ok"}], [], "ok")])
    runtime(writer, adapter).run("now this")

    assert adapter.seen[0] == [
        {"role": "user", "content": "history from before"},
        {"role": "user", "content": "now this"},
    ]


def test_continuation_message_uses_a_stable_epoch_scoped_key_not_a_position():
    """A resumed-session follow-up must key on (epoch, content), not length.

    A position key (`session:user:{len(events)}`) drifts the moment the event
    count changes, so a replay re-appends the same message or a new one reuses
    an old slot. The stable key keeps replay idempotent and distinct messages
    distinct, with the epoch rooting out cross-generation collisions.
    """
    writer = MemoryWriter(epoch=7)
    adapter = Adapter([
        Turn([{"role": "assistant", "content": "a"}], [], "a"),
        Turn([{"role": "assistant", "content": "b"}], [], "b"),
    ])
    runtime(writer, adapter).run("first")
    runtime(writer, adapter).run("second")

    follow_ups = [item for item in writer.items if item["kind"] == "user_message"]
    assert len(follow_ups) == 1
    key = follow_ups[0]["event_key"]
    assert key.startswith("session:user:continue:7:")

    expected = (
        "session:user:continue:7:"
        + hashlib.sha256(b"second").hexdigest()[:16]
    )
    assert key == expected


def test_replaying_the_same_continuation_is_idempotent_under_the_stable_key():
    """Re-running the identical resume must not double the follow-up event."""
    writer = MemoryWriter(epoch=2)
    runtime(writer, Adapter([Turn([{"role": "assistant", "content": "x"}], [], "x")])).run("start")

    def resume():
        adapter = Adapter([Turn([{"role": "assistant", "content": "y"}], [], "y")])
        runtime(writer, adapter).run("please continue the work")

    resume()
    before = len([i for i in writer.items if i["kind"] == "user_message"])
    resume()
    resume()
    after = len([i for i in writer.items if i["kind"] == "user_message"])
    assert before == after == 1


def test_watchdog_resume_without_new_input_never_triggers_a_rebuild():
    """Resuming with no input must stay a plain replay, not a rebuild signal."""
    writer = MemoryWriter(epoch=3)
    adapter = Adapter([
        Turn([{"role": "assistant", "content": "a"}], [], "a"),
        Turn([{"role": "assistant", "content": "b"}], [], "b"),
    ])
    runtime(writer, adapter).run("only question")
    result = runtime(writer, adapter).run(None)
    assert result.status == "idle"
    assert not [i for i in writer.items if i["kind"] == "user_message"]


def test_a_reused_continuation_key_with_different_content_needs_a_rebuild():
    """A durable collision under a reused key is classified as needs-rebuild."""
    writer = MemoryWriter(epoch=1)
    writer.append(
        "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "go"}]},
    )

    text = "resume please"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    writer.append(
        f"session:user:continue:1:{digest}", "user_message",
        {"messages": [{"role": "user", "content": "a DIFFERENT stored message"}]},
    )
    adapter = Adapter([Turn([{"role": "assistant", "content": "ok"}], [], "ok")])
    with pytest.raises(SessionNeedsRebuild) as caught:
        runtime(writer, adapter).run(text)
    assert caught.value.reason == "event_key_conflict"


def test_the_async_bridge_persists_the_same_contract():
    writer = MemoryWriter()
    executor = AsyncExecutor()
    result = asyncio.run(
        runtime(
            writer,
            Adapter([
                Turn(
                    [{"role": "assistant", "tool_calls": [{"id": "async-call"}]}],
                    [ToolCall("async-call", "member_action", {"action": "done"})],
                    "working",
                ),
                Turn([{"role": "assistant", "content": "complete"}], [], "complete"),
            ]),
            executor,
        ).run_async("start")
    )
    assert result.status == "idle"
    assert executor.calls == [("member_action", {"action": "done"}, "s1:async-call")]
    assert [item["kind"] for item in writer.items] == [
        "provider_messages", "provider_messages", "tool_call", "tool_result",
        "provider_messages",
    ]


def test_call_state_reports_pending_and_done_from_durable_events():
    writer = MemoryWriter()
    instance = runtime(writer, Adapter([]))
    assert instance.call_state("c1") is None
    writer.append("tool-call:c1", "tool_call", {"id": "c1", "name": "shell", "arguments": {}})
    assert instance.call_state("c1") == "pending"
    writer.append("tool-result:c1", "tool_result", {"id": "c1", "message": {}})
    assert instance.call_state("c1") == "done"


def test_durable_writer_adapters_forward_fences_and_calibration():
    class Store:
        def __init__(self):
            self.calls = []
            self.page = 0

        def append_event(self, *args, **kwargs):
            self.calls.append(("append", args, kwargs))
            return {"kind": args[2]}

        def events(self, session_id, *, after=0, limit=500):
            self.calls.append(("events", session_id, after, limit))
            if after == 0 and self.page == 0:
                self.page += 1
                return [{"sequence": index} for index in range(1, 501)]
            return [{"sequence": 501}] if after == 500 else []

        def save_checkpoint(self, *args):
            self.calls.append(("checkpoint", args))

        def record_compaction(self, *args, **kwargs):
            self.calls.append(("compaction", args, kwargs))

        def session(self, _session_id):
            return {"token_budget": {"old": 1}}

        def save_token_budget(self, *args):
            self.calls.append(("budget", args))

        def handoff(self, _session_id, new_owner, *, reason):
            self.calls.append(("handoff", new_owner, reason))
            return {"owner": new_owner, "epoch": 4}

        def record_turn(self, assignment, turn, status, *, usage=None):
            self.calls.append(("turn", assignment, turn, status, usage))

        def renew_assignment_writer(self, assignment):
            self.calls.append(("renew", assignment))
            return True

    store = Store()
    writer = AgentSessionWriter(store, "s1", "owner-a", 3)
    assert writer.session_id == "s1"
    writer.append("e", "status", {"ok": True})
    assert len(writer.events(0, 10)) == 500
    writer.save_checkpoint({"status": "ok"})
    store.page = 0
    writer.record_compaction({"facts": []}, token_estimate=12)
    writer.save_calibration(1.25)
    assert writer.handoff("owner-b", reason="resume") == {"owner": "owner-b", "epoch": 4}
    assert writer.owner == "owner-b" and writer.epoch == 4
    assert any(item[0] == "compaction" for item in store.calls)

    assignment = {"id": "a1", "session_id": "s1", "lease_owner": "owner", "epoch": 2}
    seat = AssignmentSessionWriter(store, assignment)
    assert seat.session_id == "s1"
    seat.append("e2", "status", {})
    seat.save_checkpoint({"status": "running"})
    seat.record_usage(2, "completed", {"prompt_tokens": 10})
    assert seat.renew() is True
    seat.save_calibration(0.9)
    assert any(item[0] == "turn" for item in store.calls)


def test_recording_helpers_keep_event_keys_and_the_call_state_index_current():
    writer = MemoryWriter()
    instance = runtime(writer, Adapter([]))
    assert instance.call_state("c9") is None

    instance.record_user_message("hello")
    instance.record_provider_message(
        {"role": "assistant", "content": "hi"}, event_key="provider:0", text="hi"
    )
    call = ToolCall("c9", "shell", {"command": "id"})
    instance.record_tool_call(call)
    assert instance.call_state("c9") == "pending"
    instance.record_tool_result(
        call, {"role": "tool", "tool_call_id": "c9", "content": "ok"}
    )
    instance.record_checkpoint({"status": "ok"})

    assert [item["kind"] for item in writer.items] == [
        "provider_messages",
        "provider_messages",
        "tool_call",
        "tool_result",
    ]
    assert writer.items[0]["event_key"] == "session:user:initial"
    assert instance.call_state("c9") == "done"
    assert writer.checkpoints[-1] == {"status": "ok"}


def test_content_keys_fall_back_when_a_payload_cannot_be_json_encoded():
    instance = runtime(MemoryWriter(), Adapter([]))
    payload: dict = {}
    payload["self"] = payload

    first = instance._content_key("provider", 1, payload)
    assert first.startswith("provider:1:")
    assert first == instance._content_key("provider", 1, payload)


def test_an_append_failure_that_is_not_key_reuse_is_not_reported_as_a_rebuild():
    class FencedWriter(MemoryWriter):
        def append(self, event_key, kind, payload):
            raise SessionConflict("session writer lost its lease")

    instance = runtime(FencedWriter(), Adapter([]))
    with pytest.raises(SessionConflict, match="lease"):
        instance.record_provider_message({"role": "assistant"}, event_key="provider:0")


def test_writer_epoch_prefers_the_writer_and_falls_back_to_an_assignment():
    assignment_only = SimpleNamespace(session_id="s9", assignment={"epoch": 4})
    assert runtime(assignment_only, Adapter([]))._writer_epoch() == 4

    broken = MemoryWriter(epoch="not-a-number")
    assert runtime(broken, Adapter([]))._writer_epoch() == 0


def _seed_long_history(writer, count=12):
    writer.append(
        "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "start"}]},
    )
    for index in range(count):
        writer.append(
            f"provider:{index}:x", "provider_messages",
            {"messages": [{"role": "assistant", "content": f"step {index} " + "x" * 200}]},
        )


def test_manual_compaction_reports_metrics_and_degrades_when_the_compressor_returns_nothing():
    writer = MemoryWriter()
    _seed_long_history(writer)
    instance = runtime(
        writer, Adapter([]), context_bytes=16_384,
        compressor=lambda _messages: ({"verified_facts": []}, []),
    )

    report = instance.compact()

    assert report["compacted"] is True
    assert report["messages_before"] == 13
    assert report["messages_after"] >= 1
    assert report["tokens_before"] > 0
    assert report["degraded"] is True
    degraded = [item for item in writer.items if item["kind"] == "error"]
    assert degraded[-1]["payload"]["status"] == "compressor_failed"
    assert writer.checkpoints[-1]["status"] == "compacted"

    short = runtime(
        MemoryWriter(), Adapter([]),
        compressor=lambda _messages: (
            {"verified_facts": []},
            [{"role": "user", "content": "tail"}],
        ),
    )
    empty_report = short.compact()
    assert empty_report["compacted"] is False
    assert empty_report["messages_before"] == 0


def test_an_oversized_compaction_summary_is_clipped_before_it_is_stored():
    writer = MemoryWriter()
    _seed_long_history(writer)
    huge = {"verified_facts": [{"claim": "y" * 8000, "evidence": "seen"}]}
    instance = runtime(
        writer, Adapter([]), context_bytes=16_384,
        compressor=lambda _messages: (
            huge, [{"role": "user", "content": "tail"}],
        ),
    )

    instance.compact()

    stored = [
        item for item in writer.items if item["kind"] == "context_compacted"
    ][-1]["payload"]["summary"]
    assert len(str(stored)) < 8000


def test_a_compaction_without_progress_requests_a_rotation_and_progress_resets_it():
    writer = MemoryWriter()
    instance = runtime(
        writer, Adapter([]),
        context_token_limit=100,
        compaction_trigger_ratio=0.1,
        rotate_after_compactions_without_progress=1,
        compressor=lambda _messages: (
            {"verified_facts": []},
            [{"role": "user", "content": "tail"}],
        ),
    )

    assert instance._compact([{"role": "user", "content": "q" * 400}], 1)
    assert instance.compactions_without_progress == 1
    assert instance.rotation_requested["reason"] == "no_progress"
    assert any(
        item["payload"].get("status") == "compaction.rotation_requested"
        for item in writer.items if item["kind"] == "status"
    )

    instance.mark_progress("new fact")
    instance._compact([{"role": "user", "content": "q" * 400}], 2)
    assert instance.compactions_without_progress == 0


def test_history_reads_every_page_of_a_long_transcript_and_skips_undated_keys():
    writer = MemoryWriter()
    instance = runtime(writer, Adapter([]))
    for index in range(501):
        writer.append(
            f"provider:{index}:x", "provider_messages",
            {"messages": [{"role": "assistant", "content": str(index)}]},
        )
    writer.append(
        "provider:undated", "provider_messages",
        {"messages": [{"role": "assistant", "content": "late"}]},
    )

    messages = instance._history()

    assert len(messages) == 502
    assert messages[-1]["content"] == "late"
    assert instance.history_events_read == 502
    assert instance._completed_turns == 500


def test_a_follow_up_is_appended_when_history_has_no_user_message_yet():
    writer = MemoryWriter()
    writer.append(
        "provider:1:x", "provider_messages",
        {"messages": [{"role": "assistant", "content": "earlier turn"}]},
    )
    adapter = Adapter([Turn([{"role": "assistant", "content": "ok"}], [], "ok")])

    runtime(writer, adapter).run("now this")

    assert adapter.seen[0][-1] == {"role": "user", "content": "now this"}
    assert any(item["kind"] == "user_message" for item in writer.items)


def test_state_writer_uses_the_byte_ratio_and_swallows_a_failure():
    seen = []
    instance = AgentRuntime(
        MemoryWriter(), None, None, system="solve", tools=[],
        context_bytes=16_384, state_writer=seen.append,
    )
    instance._maybe_write_state({"bytes": 15_000})
    assert seen[0]["reason"] == "context-ratio"
    assert seen[0]["ratio"] == pytest.approx(15_000 / 16_384, abs=1e-4)
    assert seen[0]["limit"] == 16_384

    def broken(_payload):
        raise RuntimeError("state writer unavailable")

    AgentRuntime(
        MemoryWriter(), None, None, system="solve", tools=[],
        context_bytes=16_384, state_writer=broken,
    )._maybe_write_state({"bytes": 15_000})

    quiet = []
    AgentRuntime(
        MemoryWriter(), None, None, system="solve", tools=[],
        state_writer=quiet.append,
    )._maybe_write_state({})
    assert quiet == []
