"""SessionRunner: provider turns, tool results, compaction and truncation.

The runner persists native messages and tool results, degrades when no
compressor is available, and continues a truncated turn instead of failing the
session; byte- or token-driven compaction hands the summary to the next turn.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.agent.compaction import deterministic_summary, fit_history
from backend.competition.conversation import ToolCall, Turn, TurnTruncated
from backend.competition.runtime import SessionRunner


class MemoryStore:
    def __init__(self):
        self.items = []
        self.checkpoints = []
        self.turns = {}
        self.renewals = 0
        self.token_budget = {}

    def append_event(self, session_id, event_key, kind, payload, **lease):
        existing = next((item for item in self.items if item["event_key"] == event_key), None)
        if existing:
            return existing
        item = {
            "session_id": session_id,
            "sequence": len(self.items) + 1,
            "event_key": event_key,
            "kind": kind,
            "payload": payload,
        }
        self.items.append(item)
        return item

    def events(self, session_id, after=0, limit=500):
        return [
            item for item in self.items
            if item["session_id"] == session_id and item["sequence"] > after
        ][:limit]

    def save_checkpoint(self, assignment, checkpoint):
        self.checkpoints.append(checkpoint)

    def record_turn(self, assignment, turn, status, *, usage=None):
        row = self.turns.setdefault(
            turn, {"turn": turn, "owner": assignment["lease_owner"]}
        )
        row["status"] = status
        for key, value in (usage or {}).items():
            if value is not None:
                row[key] = value
        return row

    def renew_assignment_writer(self, assignment, *, seconds=60):
        self.renewals += 1
        return True

    def session(self, session_id):
        return {"id": session_id, "token_budget": dict(self.token_budget)}

    def save_token_budget(self, session_id, budget):
        self.token_budget = dict(budget)


class Adapter:
    def __init__(self, turns):
        self.turns = list(turns)

    def turn(self, messages, system, tools, emit, cancel):
        turn = self.turns.pop(0)
        emit(turn.text)
        return turn

    def tool_result(self, call, output):
        return {"role": "tool", "tool_call_id": call.id, "content": str(output)}


class Executor:
    def __init__(self):
        self.calls = []

    def execute(self, name, arguments, *, idempotency_key):
        self.calls.append((name, arguments, idempotency_key))
        return {"ok": True}


class AsyncExecutor(Executor):
    async def execute_async(self, name, arguments, *, idempotency_key):
        self.calls.append((name, arguments, idempotency_key))
        await asyncio.sleep(0)
        return {"ok": True, "async": True}


def assignment():
    return {
        "id": "a1",
        "session_id": "s1",
        "lease_owner": "worker",
        "epoch": 1,
    }


def test_provider_progress_records_start_first_response_and_completion_once():
    store = MemoryStore()
    store.provider_progress_events = True

    class Streaming(Adapter):
        emits_reasoning = True

        def turn(self, messages, system, tools, emit, cancel, emit_reasoning=None):
            assert store.turns[1]["status"] == "running"
            emit_reasoning("checking")
            emit("first")
            emit("second")
            return Turn([{"role": "assistant", "content": "firstsecond"}], text="firstsecond")

    runner = SessionRunner(store, Streaming([]), Executor(), assignment=assignment(), system="solve", tools=[])
    result = runner.run("start")
    assert result.status == "idle"
    progress = [row["payload"] for row in store.items if row["kind"] == "status"]
    assert [row["status"] for row in progress] == ["provider.started", "provider.first_response", "provider.completed"]
    assert progress[2]["latency_seconds"] >= progress[1]["latency_seconds"] >= 0
    assert store.turns[1]["status"] == "completed"


def test_session_runner_persists_native_messages_and_tool_results():
    store = MemoryStore()
    executor = Executor()
    adapter = Adapter([
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": "c1"}]}],
            [ToolCall("c1", "shell", {"command": "id"})],
            "working",
        ),
        Turn([{"role": "assistant", "content": "done"}], [], "done"),
    ])
    result = SessionRunner(
        store, adapter, executor, assignment=assignment(), system="solve",
        tools=[],
    ).run("start")

    assert result.status == "idle"
    assert result.turns == 2
    assert executor.calls == [("shell", {"command": "id"}, "s1:c1")]
    assert [item["kind"] for item in store.items] == [
        "provider_messages", "provider_messages", "tool_call", "tool_result",
        "provider_messages",
    ]
    assert store.checkpoints[-1]["status"] == "idle"


def test_competition_turns_are_recorded_and_renew_worker_liveness():
    """Each provider response writes a turn row and proves the worker alive (P5a).

    Before this, ``agent_turns`` was empty for competition seats: token
    calibration had no provider counts to learn from and the watchdog had no
    per-turn timestamp to distinguish a slow turn from a stopped one.
    """
    store = MemoryStore()
    adapter = Adapter([
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": "c1"}]}],
            [ToolCall("c1", "shell", {"command": "id"})],
            "working",
            usage={"prompt_tokens": 900, "output_tokens": 120},
        ),
        Turn([{"role": "assistant", "content": "done"}], [], "done"),
    ])
    runner = SessionRunner(
        store, adapter, Executor(), assignment=assignment(), system="solve",
        tools=[],
    )
    runner.run("start")

    assert [row["status"] for row in store.turns.values()] == ["completed", "completed"]
    assert store.turns[1]["prompt_tokens"] == 900
    assert store.renewals == 2
    assert store.token_budget.get("calibration_ratio")


def test_session_runner_has_no_step_budget_but_detects_real_repeated_loop():
    repeated = Turn(
        [{"role": "assistant", "tool_calls": [{"id": "call"}]}],
        [ToolCall("call", "shell", {"command": "pwd"})],
    )
    runner = SessionRunner(
        MemoryStore(), Adapter([repeated] * 4), Executor(),
        assignment=assignment(), system="solve", tools=[], repeated_batch_limit=3,
    )
    with pytest.raises(RuntimeError, match="identical tool batch"):
        runner.run("start")


def test_conversation_adapter_tolerates_null_stream_fields():
    import threading

    from backend.competition.conversation import ConversationAdapter
    from backend.core.config import LLMConfig

    payloads = [
        '{"choices":[{"index":0,"delta":{"role":"assistant","content":"working","tool_calls":null},"finish_reason":null}]}',
        ('{"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function",'
        '"function":{"name":"member_action","arguments":"{\\"action\\": \\"done\\"}"}}]},"finish_reason":"tool_calls"}]}'),
    ]

    class FakeResponse:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self):
            return None

        def iter_lines(self):
            for payload in payloads:
                yield ("data: " + payload).encode()
                yield b""
            yield b"data: [DONE]"
            yield b""

    adapter = ConversationAdapter(
        LLMConfig(
            api_format="openai", api_key="k",
            base_url="https://opencode.ai/zen/go/v1", model="mimo-v2.6-flash",
        ),
        request=lambda *args, **kwargs: FakeResponse(),
    )
    turn = adapter.turn(
        [{"role": "user", "content": "go"}], "system", [],
        lambda _text: None, threading.Event(),
    )

    assert turn.text == "working"
    assert [(call.id, call.name, call.arguments) for call in turn.tools] == [
        ("call_1", "member_action", {"action": "done"})
    ]


def test_session_runner_default_context_budget_is_one_megabyte():
    runner = SessionRunner(
        MemoryStore(), Adapter([]), Executor(), assignment=assignment(),
        system="solve", tools=[],
    )
    assert runner.context_bytes == 1_000_000

def test_deterministic_compaction_keeps_tool_pairing_and_shrinks_transcript():
    """The no-model fallback must still produce a transcript providers accept."""
    from backend.agent.compaction import deterministic_summary

    messages = [{"role": "user", "content": "start"}]
    for index in range(100):
        call_id = f"call-{index}"
        messages.append(
            {
                "role": "assistant",
                "content": "digging",
                "tool_calls": [
                    {"id": call_id, "type": "function", "function": {"name": "member_action"}}
                ],
            }
        )
        messages.append(
            {"role": "tool", "tool_call_id": call_id, "content": "A" * 30_000}
        )
    summary, compacted = deterministic_summary(messages)

    assert len(compacted) < len(messages)
    assert compacted[0] == {"role": "user", "content": "start"}
    assert "member_action" in summary["verified_facts"][0]["claim"]
    assert summary["open_questions"]
    assistant_ids = {
        call["id"]
        for message in compacted
        if message.get("role") == "assistant"
        for call in message.get("tool_calls") or []
    }
    assert all(
        message["tool_call_id"] in assistant_ids
        for message in compacted
        if message.get("role") == "tool"
    )


def test_session_runner_repairs_dangling_provider_tool_calls():
    store = MemoryStore()
    store.append_event(
        "s1", "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "start"}]},
    )
    store.append_event(
        "s1", "provider:1", "provider_messages",
        {"messages": [{
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "member_action"}},
                {"id": "c2", "type": "function", "function": {"name": "member_action"}},
            ],
        }]},
    )
    store.append_event(
        "s1", "tool-call:c1", "tool_call",
        {"id": "c1", "name": "member_action", "arguments": {}},
    )
    store.append_event(
        "s1", "tool-result:c1", "tool_result",
        {"id": "c1", "message": {"role": "tool", "tool_call_id": "c1", "content": "{}"}},
    )

    captured: dict = {}

    class CapturingAdapter(Adapter):
        def turn(self, messages, system, tools, emit, cancel):
            captured["messages"] = list(messages)
            turn = self.turns.pop(0)
            emit(turn.text)
            return turn

    runner = SessionRunner(
        store, CapturingAdapter([Turn([{"role": "assistant", "content": "late"}], [], "late")]),
        Executor(), assignment=assignment(), system="solve", tools=[],
    )
    result = runner.run()

    assert result.status == "idle"
    tool_messages = [
        message for message in captured["messages"] if message.get("role") == "tool"
    ]
    assert {message["tool_call_id"] for message in tool_messages} == {"c1", "c2"}
    assert "unknown" in str(tool_messages[-1])
    assert any(
        item["kind"] == "tool_result" and item["payload"]["id"] == "c2"
        for item in store.items
    )

def test_session_runner_restores_history_without_readding_initial_prompt():
    store = MemoryStore()
    first = SessionRunner(
        store, Adapter([Turn([{"role": "assistant", "content": "pause"}], [], "pause")]),
        Executor(), assignment=assignment(), system="solve", tools=[],
    )
    first.run("original")
    second = SessionRunner(
        store, Adapter([Turn([{"role": "assistant", "content": "resume"}], [], "resume")]),
        Executor(), assignment=assignment(), system="solve", tools=[],
    )
    second.run()
    initial = [item for item in store.items if item["event_key"] == "session:user:initial"]
    assert len(initial) == 1
    # provider events are content-addressed: prefix:epoch:turn:digest
    assert any(
        item["event_key"].startswith("provider:")
        and ":2:" in item["event_key"]
        for item in store.items
    )


def test_session_runner_marks_interrupted_side_effect_unknown_after_restart():
    store = MemoryStore()
    first_call = ToolCall("crash-call", "shell", {"command": "touch /tmp/x"})

    class FailingExecutor(Executor):
        def execute(self, name, arguments, *, idempotency_key):
            self.calls.append((name, arguments, idempotency_key))
            raise RuntimeError("worker crashed after dispatch")

    first = SessionRunner(
        store,
        Adapter([Turn([{"role": "assistant", "tool_calls": [{"id": first_call.id}]}], [first_call])]),
        FailingExecutor(), assignment=assignment(), system="solve", tools=[],
    )
    with pytest.raises(RuntimeError, match="crashed"):
        first.run("start")

    class InspectingAdapter(Adapter):
        def turn(self, messages, system, tools, emit, cancel):
            assert any(
                item.get("role") == "tool" and "unknown" in item.get("content", "")
                for item in messages if isinstance(item, dict)
            )
            return Turn([{"role": "assistant", "content": "resume"}], [], "resume")

    second = SessionRunner(
        store, InspectingAdapter([]), Executor(), assignment=assignment(),
        system="solve", tools=[],
    )
    result = second.run()
    assert result.status == "idle"
    assert sum(item["kind"] == "tool_result" for item in store.items) == 1
    assert store.checkpoints[-1]["status"] == "idle"


def test_session_runner_degrades_when_compaction_is_unavailable():
    """Context pressure must not end a task that is still making progress."""
    store = MemoryStore()
    runner = SessionRunner(
        store, Adapter([Turn([{"role": "assistant", "content": "done"}], [], "done")]),
        Executor(), assignment=assignment(), system="solve", tools=[], context_bytes=16_384,
    )
    assert runner.run("x" * 20_000).status == "idle"
    degraded = [item for item in store.items if item["kind"] == "error"]
    assert degraded and degraded[0]["payload"]["status"] == "no_compressor"


def test_restored_history_injects_the_stored_compaction_summary():
    store = MemoryStore()
    store.append_event(
        "s1", "session:user:initial", "provider_messages",
        {"messages": [{"role": "user", "content": "start"}]},
    )
    store.append_event(
        "s1", "compact:4", "context_compacted",
        {
            "summary": "verified: /admin accepts a forged token; do not retry SQLi",
            "messages": [{"role": "user", "content": "recent tail"}],
        },
    )
    captured: dict = {}

    class CapturingAdapter(Adapter):
        def turn(self, messages, system, tools, emit, cancel):
            captured["messages"] = list(messages)
            return self.turns.pop(0)

    runner = SessionRunner(
        store, CapturingAdapter([Turn([{"role": "assistant", "content": "ok"}], [], "ok")]),
        Executor(), assignment=assignment(), system="solve", tools=[],
    )
    assert runner.run().status == "idle"

    first = captured["messages"][0]
    assert first["role"] == "user"
    assert "[compacted context summary]" in first["content"]
    assert "do not retry SQLi" in first["content"]
    assert captured["messages"][1] == {"role": "user", "content": "recent tail"}


def test_live_compaction_hands_the_summary_to_the_next_turn():
    store = MemoryStore()
    captured: list[list[dict]] = []

    class CapturingAdapter(Adapter):
        def turn(self, messages, system, tools, emit, cancel):
            captured.append(list(messages))
            return self.turns.pop(0)

    runner = SessionRunner(
        store,
        CapturingAdapter([Turn([{"role": "assistant", "content": "done"}], [], "done")]),
        Executor(), assignment=assignment(), system="solve", tools=[],
        context_bytes=16_384,
        compressor=lambda _messages: (
            "verified: the flag lives in /flag.txt",
            [{"role": "user", "content": "tail"}],
        ),
    )
    assert runner.run("x" * 20_000).status == "idle"

    assert any(item["kind"] == "context_compacted" for item in store.items)
    assert "verified: the flag lives in /flag.txt" in captured[0][0]["content"]


def test_history_without_a_summary_is_left_unchanged():
    store = MemoryStore()
    store.append_event(
        "s1", "compact:2", "context_compacted",
        {"summary": "", "messages": [{"role": "user", "content": "tail"}]},
    )
    captured: dict = {}

    class CapturingAdapter(Adapter):
        def turn(self, messages, system, tools, emit, cancel):
            captured["messages"] = list(messages)
            return self.turns.pop(0)

    SessionRunner(
        store, CapturingAdapter([Turn([{"role": "assistant", "content": "ok"}], [], "ok")]),
        Executor(), assignment=assignment(), system="solve", tools=[],
    ).run()
    assert captured["messages"] == [{"role": "user", "content": "tail"}]


def test_truncated_turn_is_continued_instead_of_failing_the_session():
    store = MemoryStore()
    partial = Turn([{"role": "assistant", "content": "I was cut off mid-"}], [], "I was cut off mid-")
    captured: list[list[dict]] = []

    class TruncatingAdapter(Adapter):
        def __init__(self):
            super().__init__([Turn([{"role": "assistant", "content": "finished"}], [], "finished")])
            self.raised = False

        def turn(self, messages, system, tools, emit, cancel):
            captured.append(list(messages))
            if not self.raised:
                self.raised = True
                raise TurnTruncated(partial, "max_tokens")
            return self.turns.pop(0)

    result = SessionRunner(
        store, TruncatingAdapter(), Executor(), assignment=assignment(),
        system="solve", tools=[],
    ).run("start")

    assert result.status == "idle"
    truncated = [
        item for item in store.items
        if item["payload"].get("truncated") == "max_tokens"
    ]
    assert len(truncated) == 1
    assert truncated[0]["payload"]["messages"][0] == partial.messages[0]
    assert captured[1][-2] == partial.messages[0]
    assert "stopped at the provider output limit" in captured[1][-1]["content"]


def test_repeated_truncation_eventually_fails_the_turn():
    store = MemoryStore()

    class AlwaysTruncating(Adapter):
        def turn(self, messages, system, tools, emit, cancel):
            raise TurnTruncated(
                Turn([{"role": "assistant", "content": "partial"}], [], "partial"),
                "max_tokens",
            )

    runner = SessionRunner(
        store, AlwaysTruncating([]), Executor(), assignment=assignment(),
        system="solve", tools=[], truncation_retry_limit=2,
    )
    with pytest.raises(RuntimeError, match="kept truncating"):
        runner.run("start")
    assert store.checkpoints[-1]["status"] == "truncation_exhausted"


def test_anthropic_output_limit_yields_a_continuable_partial_turn():
    import threading

    from backend.competition.conversation import ConversationAdapter
    from backend.core.config import LLMConfig

    payloads = [
        '{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
        '{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"analysing"}}',
        ('{"type":"content_block_start","index":1,"content_block":'
        '{"type":"tool_use","id":"cut","name":"member_action"}}'),
        ('{"type":"content_block_delta","index":1,"delta":'
        '{"type":"input_json_delta","partial_json":"{\\"action\\": \\"ba"}}'),
        '{"type":"message_delta","delta":{"stop_reason":"max_tokens"}}',
    ]

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self):
            return None

        def iter_lines(self):
            for payload in payloads:
                yield ("data: " + payload).encode()
                yield b""

    adapter = ConversationAdapter(
        LLMConfig(api_format="anthropic", api_key="k", base_url="https://api.anthropic.com", model="m"),
        request=lambda *args, **kwargs: FakeResponse(),
    )
    with pytest.raises(TurnTruncated) as caught:
        adapter.turn([{"role": "user", "content": "go"}], "system", [], lambda _t: None, threading.Event())

    turn = caught.value.turn
    assert caught.value.reason == "max_tokens"
    assert turn.tools == []
    content = turn.messages[0]["content"]
    assert [block["type"] for block in content] == ["text"]
    assert content[0]["text"] == "analysing"


def test_chat_completions_length_finish_is_truncation_not_failure():
    import threading

    from backend.competition.conversation import ConversationAdapter
    from backend.core.config import LLMConfig

    payloads = [
        '{"choices":[{"index":0,"delta":{"content":"partial answer"},"finish_reason":null}]}',
        '{"choices":[{"index":0,"delta":{},"finish_reason":"length"}]}',
    ]

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self):
            return None

        def iter_lines(self):
            for payload in payloads:
                yield ("data: " + payload).encode()
                yield b""
            yield b"data: [DONE]"
            yield b""

    adapter = ConversationAdapter(
        LLMConfig(api_format="openai", api_key="k", base_url="https://example.invalid/v1", model="m"),
        request=lambda *args, **kwargs: FakeResponse(),
    )
    with pytest.raises(TurnTruncated) as caught:
        adapter.turn([{"role": "user", "content": "go"}], "system", [], lambda _t: None, threading.Event())

    assert caught.value.reason == "length"
    assert caught.value.turn.messages[0]["content"] == "partial answer"


def test_anthropic_refusal_still_fails_the_turn():
    import threading

    from backend.competition.conversation import ConversationAdapter
    from backend.core.config import LLMConfig

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self):
            return None

        def iter_lines(self):
            yield b'data: {"type":"message_delta","delta":{"stop_reason":"refusal"}}'
            yield b""

    adapter = ConversationAdapter(
        LLMConfig(api_format="anthropic", api_key="k", base_url="https://api.anthropic.com", model="m"),
        request=lambda *args, **kwargs: FakeResponse(),
    )
    with pytest.raises(RuntimeError, match="refused"):
        adapter.turn([{"role": "user", "content": "go"}], "system", [], lambda _t: None, threading.Event())


def test_session_runner_async_bridge_persists_the_same_native_contract():
    store = MemoryStore()
    executor = AsyncExecutor()
    result = asyncio.run(
        SessionRunner(
            store,
            Adapter([
                Turn(
                    [{"role": "assistant", "tool_calls": [{"id": "async-call"}]}],
                    [ToolCall("async-call", "member_action", {"action": "done"})],
                    "working",
                ),
                Turn([{"role": "assistant", "content": "complete"}], [], "complete"),
            ]),
            executor,
            assignment=assignment(),
            system="solve",
            tools=[{"name": "member_action"}],
        ).run_async("start")
    )
    assert result.status == "idle"
    assert executor.calls == [("member_action", {"action": "done"}, "s1:async-call")]
    assert [item["kind"] for item in store.items] == [
        "provider_messages", "provider_messages", "tool_call", "tool_result",
        "provider_messages",
    ]

def _compact_runtime(**attrs):
    from backend.agent.runtime import AgentRuntime

    runtime = AgentRuntime.__new__(AgentRuntime)
    runtime.max_compactions = 0
    runtime.max_compactions_per_turn = 3
    runtime.compactions = 0
    runtime.compactions_without_progress = 0
    runtime.rotate_after_compactions_without_progress = 2
    runtime._progress_since_last_compaction = False
    runtime._turn_compactions = {}
    runtime.rotation_requested = None
    runtime._last_progress_reason = ""
    runtime.progress_probe = None
    runtime._writer_epoch = lambda: "e1"
    append = []
    runtime._append = lambda key, kind, payload: append.append((kind, payload))
    runtime._needs_compaction = lambda messages: (True, {"tokens": 1})
    runtime._maybe_write_state = lambda detail: None
    runtime.compressor = None
    runtime.keep_recent_messages = 2
    runtime.context_bytes = 4096
    runtime.context_token_limit = 0
    runtime.calibration = 1.0
    runtime.writer = SimpleNamespace(
        record_compaction=lambda *a, **k: None,
        save_checkpoint=lambda *a, **k: None,
    )
    runtime._state_written_ratio = 0.0
    for key, value in attrs.items():
        setattr(runtime, key, value)
    return runtime, append


def test_compaction_limit_requests_rotation_instead_of_raising():
    """The old limit raised; now it asks the scheduler to rotate the seat."""
    runtime, append = _compact_runtime(
        max_compactions=1,
        compactions=1,
        compactions_without_progress=0,
        _progress_since_last_compaction=False,
    )

    runtime._compact([{"role": "user", "content": "x"}], turn=3)

    assert runtime.compactions == 2
    assert runtime.rotation_requested["reason"] == "max_compactions"
    assert any(kind == "context_compacted" for kind, _ in append)
    assert any(
        kind == "status" and payload.get("status") == "compaction.rotation_requested"
        for kind, payload in append
    )


def test_progress_resets_the_no_progress_counter():
    """A fact/flag/artifact between compactions keeps the session alive."""
    runtime, _append = _compact_runtime(
        rotate_after_compactions_without_progress=2,
        compactions_without_progress=1,
        _progress_since_last_compaction=True,
    )

    runtime._compact([{"role": "user", "content": "x"}], turn=4)

    assert runtime.compactions_without_progress == 0
    assert runtime.rotation_requested is None


def test_two_compactions_without_progress_request_rotation():
    """The f2-05 dead end still gets a seat change, just not on the first pass."""
    runtime, _append = _compact_runtime(
        rotate_after_compactions_without_progress=2,
        compactions_without_progress=1,
        _progress_since_last_compaction=False,
    )

    runtime._compact([{"role": "user", "content": "x"}], turn=5)

    assert runtime.compactions_without_progress == 2
    assert runtime.rotation_requested["reason"] == "no_progress"


def test_pending_rotation_returns_before_the_next_provider_call():
    runtime, append = _compact_runtime()
    runtime.rotation_requested = {"reason": "no_progress"}

    result = runtime._rotation_result(7, "last")

    assert result is not None
    assert result.status == "rotate"
    assert result.turns == 6
    assert any(
        kind == "status" and payload.get("status") == "session.rotation"
        for kind, payload in append
    )


def test_state_handoff_still_fires_when_only_bytes_are_configured():
    """Byte-driven compaction must still write the STATE handoff.

    context_token_limit defaults to 0, and the old gate returned early on that,
    so an operator who only set context_bytes lost every compaction handoff
    without any log line.
    """

    from backend.agent.runtime import AgentRuntime

    runtime = AgentRuntime.__new__(AgentRuntime)
    written = []
    runtime.state_writer = written.append
    runtime.context_token_limit = 0
    runtime.context_bytes = 1_000_000
    runtime.state_write_ratio = 0.85
    runtime._last_estimate = 0
    runtime._state_written_ratio = 0.0

    runtime._maybe_write_state({"reason": "byte ceiling", "bytes": 900_000, "tokens": 220_000})
    assert written, "the handoff did not fire for a byte-triggered compaction"
    assert written[0]["ratio"] >= 0.85
    assert written[0]["limit"] == 1_000_000

    runtime._state_written_ratio = 0.0
    runtime._maybe_write_state({"reason": "byte ceiling", "bytes": 500_000, "tokens": 120_000})
    assert len(written) == 1, "a below-threshold ratio must not write again"

def test_degraded_summary_carries_prior_facts_and_artifacts():
    artifact = {"path": "/workspace/shared/amber/task/out", "sha256": "b" * 64}
    messages = [
        {"role": "user", "content": "task"},
        {"role": "user", "content": "[compacted context summary]\n" + json.dumps({
            "verified_facts": [{"claim": "port open", "evidence": "scan"}],
            "artifacts": [artifact],
        })},
        {"role": "assistant", "content": "old"},
    ]
    summary, _tail = deterministic_summary(messages, keep_recent=1)
    assert summary["verified_facts"][0]["claim"] == "port open"
    assert artifact in summary["artifacts"]


def test_deterministic_summary_handles_malformed_and_anthropic_tool_blocks():
    messages = [
        {"role": "user", "content": "task"},
        "not a message",
        {"role": "assistant", "content": [{"type": "tool_use", "name": "artifact_read"}]},
        {"role": "user", "content": "[compacted context summary]\nnot-json"},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1"}]},
    ]
    summary, _tail = deterministic_summary(messages, keep_recent=1)
    assert "artifact_read" in summary["verified_facts"][0]["claim"]


def test_fit_history_bounds_structured_blocks_and_rejects_unshrinkable_message():
    history = [{"role": "user", "content": "task"}, {"role": "user", "content": [
        {"type": "text", "text": "x" * 100_000}, {"type": "tool_result", "content": "y" * 100_000},
        "plain",
    ]}]
    bounded = fit_history(history, max_bytes=4096)
    assert len(json.dumps(bounded).encode()) <= 4096
    with pytest.raises(ValueError, match="opening context"):
        fit_history([{"role": "user", "content": "x" * 1000, "meta": "z" * 1000}], max_bytes=1024)


def test_fit_history_bounds_single_oversized_opening_message():
    history = [{"role": "user", "content": "x" * 100_000}]
    bounded = fit_history(history, max_bytes=4096)
    assert len(json.dumps(bounded).encode()) <= 4096
