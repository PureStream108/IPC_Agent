"""The Ops chat stream and the provider turn adapter behind it.

The endpoint must deliver increments as they are produced, keep them
replayable by id, redact secrets that straddle a flush boundary and never put
tool payloads in the answer; the SDK adapter must produce the same Turn as the
Python adapter for the same provider stream.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from backend.competition.conversation import ConversationAdapter, ToolCall, Turn
from backend.ops.sdk_adapter import SdkConversationAdapter


# --- The chat stream ------------------------------------------------------


def _configure(client, **extra):
    payload = {
        "api_format": "openai",
        "api_key": "openai-secret-key",
        "base_url": "https://api.openai.invalid/v1",
        "model": "openai-model",
    }
    payload.update(extra)
    assert client.put("/api/ops/config", json=payload).status_code == 200
    return client.app.state.ipc.ops_agent_service


class _Tools:
    def catalog(self):
        return [
            {
                "name": "task_sandbox_health",
                "description": "probe",
                "parameters": {"type": "object", "properties": {}},
            }
        ]

    def execute(self, name, arguments, **_kwargs):
        return {"ok": True}


def _reasoning_adapter(turns):
    """A ConversationAdapter stand-in that streams reasoning and text."""

    class FakeAdapter:
        emits_reasoning = True

        def __init__(self, *args, **kwargs):
            FakeAdapter.instances.append(self)

        def turn(self, messages, system, tools, emit, cancel, emit_reasoning=None):
            reasoning, chunks, turn = turns.pop(0)
            for piece in reasoning:
                assert emit_reasoning is not None
                emit_reasoning(piece)
            for piece in chunks:
                emit(piece)
            return turn

        def tool_result(self, call, output):
            return {
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(output, ensure_ascii=False),
            }

    FakeAdapter.instances = []
    return FakeAdapter


def _events(response):
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


@pytest.mark.postgres
def test_stream_carries_reasoning_and_text_increments(client, monkeypatch):
    """The reply must arrive as it is produced, not only inside ``complete``.

    Every provider increment reaches the page through the emit callback; the
    original Ops runtime dropped them at the source, so the page could only
    refresh after the run finished.
    """
    service = _configure(client)
    adapter = _reasoning_adapter(
        [
            (
                ["thinking about ", "the sandbox"],
                ["Hello", " operator"],
                Turn([{"role": "assistant", "content": "Hello operator"}], [], "Hello operator"),
            )
        ]
    )
    monkeypatch.setattr("backend.ops.agent_bridge.ConversationAdapter", adapter)
    service.tools = _Tools()

    streamed = client.post("/api/ops/chat/stream", json={"message": "hi"})
    assert streamed.status_code == 200
    events = _events(streamed)

    kinds = [event["type"] for event in events]
    assert kinds[0] == "session"
    assert kinds[1] == "run"
    assert kinds[-1] == "complete"
    assert kinds.index("thinking") < kinds.index("delta") < kinds.index("complete")

    assert "".join(e["text"] for e in events if e["type"] == "thinking") == (
        "thinking about the sandbox"
    )
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Hello operator"
    complete = next(e["response"] for e in events if e["type"] == "complete")
    assert complete["reply"] == "Hello operator"


@pytest.mark.postgres
def test_increments_are_durable_and_resume_by_id(client, monkeypatch):
    """A reconnecting page re-reads increments by id without duplication."""
    service = _configure(client)
    adapter = _reasoning_adapter(
        [
            (
                ["why not"],
                ["partial ", "answer"],
                Turn([{"role": "assistant", "content": "partial answer"}], [], "partial answer"),
            )
        ]
    )
    monkeypatch.setattr("backend.ops.agent_bridge.ConversationAdapter", adapter)
    service.tools = _Tools()

    events = _events(client.post("/api/ops/chat/stream", json={"message": "hi"}))
    run_id = next(e["run_id"] for e in events if e["type"] == "run")
    session_id = next(e["session_id"] for e in events if e["type"] == "session")

    increments = [e for e in events if e["type"] in ("delta", "thinking")]
    assert increments, "the run produced no increments"
    ids = [e["id"] for e in increments]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)

    replay = service.store.run_stream_text(run_id)
    assert replay == {"text": "partial answer", "reasoning": "why not"}

    history = client.get(f"/api/ops/sessions/{session_id}").json()
    assert all(item["kind"] not in ("delta", "thinking") for item in history["events"])


@pytest.mark.postgres
def test_tool_payloads_never_reach_the_answer_stream(client, monkeypatch):
    """Commands and their output stay in the log, never in the reply bubble."""
    service = _configure(client)
    adapter = _reasoning_adapter(
        [
            (
                [],
                [],
                Turn(
                    [{"role": "assistant", "tool_calls": [{"id": "call-1"}]}],
                    [ToolCall("call-1", "task_sandbox_health", {"project_id": "p1"})],
                    "",
                ),
            ),
            (
                [],
                ["checked"],
                Turn([{"role": "assistant", "content": "checked"}], [], "checked"),
            ),
        ]
    )
    monkeypatch.setattr("backend.ops.agent_bridge.ConversationAdapter", adapter)
    service.tools = _Tools()

    events = _events(client.post("/api/ops/chat/stream", json={"message": "probe"}))

    answer = "".join(e["text"] for e in events if e["type"] == "delta")
    assert answer == "checked"
    assert "task_sandbox_health" not in answer
    logs = [e["event"] for e in events if e["type"] == "log"]
    assert any(item["label"] == "Tool · task_sandbox_health" for item in logs)
    assert any(item["label"] == "Tool result · task_sandbox_health" for item in logs)


@pytest.mark.postgres
def test_secret_values_are_redacted_across_increment_boundaries(client, monkeypatch):
    """A secret split over two increments must still be masked.

    Each increment is redacted on its own, so a flush boundary falling inside
    the secret would let the raw value through. The sink holds back a tail as
    long as the longest secret to make that impossible.
    """
    service = _configure(client)
    adapter = _reasoning_adapter(
        [
            (
                [],
                ["the token is sup", "er-secret-value done"],
                Turn(
                    [{"role": "assistant", "content": "the token is super-secret-value done"}],
                    [],
                    "the token is super-secret-value done",
                ),
            )
        ]
    )
    monkeypatch.setattr("backend.ops.agent_bridge.ConversationAdapter", adapter)
    service.tools = _Tools()

    streamed = client.post(
        "/api/ops/chat/stream",
        json={"message": "echo it", "secrets": {"api_token": "super-secret-value"}},
    )
    events = _events(streamed)
    answer = "".join(e["text"] for e in events if e["type"] == "delta")
    assert "super-secret-value" not in answer
    assert "{{secret.api_token}}" in answer


@pytest.mark.postgres
def test_mock_format_keeps_the_synchronous_shape(client):
    """The offline mock has no streaming surface and must stay unchanged."""
    assert client.put(
        "/api/ops/config",
        json={
            "api_format": "mock",
            "api_key": "k",
            "base_url": "https://llm.invalid/v1",
            "model": "m",
        },
    ).status_code == 200

    events = _events(client.post("/api/ops/chat/stream", json={"message": "ping"}))
    assert [event["type"] for event in events] == ["session", "complete"]


@pytest.mark.postgres
def test_adapters_without_a_reasoning_channel_still_run(client, monkeypatch):
    """Five-argument adapters must keep working, reasoning or not."""
    service = _configure(client)
    calls: list[int] = []

    class FiveArgAdapter:
        def __init__(self, *args, **kwargs):
            pass

        def turn(self, messages, system, tools, emit, cancel):
            calls.append(len(messages))
            emit("plain")
            return Turn([{"role": "assistant", "content": "plain"}], [], "plain")

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": "{}"}

    monkeypatch.setattr("backend.ops.agent_bridge.ConversationAdapter", FiveArgAdapter)
    service.tools = _Tools()

    events = _events(client.post("/api/ops/chat/stream", json={"message": "hi"}))
    assert calls
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "plain"
    assert not [e for e in events if e["type"] == "thinking"]


# --- The provider turn adapter --------------------------------------------


STREAM = [
    {"choices": [{"delta": {"content": "thinking"}}]},
    {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "function": {"name": "create_project", "arguments": "{\"name\": "},
                        }
                    ]
                }
            }
        ]
    },
    {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"demo\"}"}}]}}]},
    {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 7, "completion_tokens": 3}},
    "[DONE]",
]


class _Provider(BaseHTTPRequestHandler):
    seen: list[dict] = []
    seen_headers: list[dict] = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Provider.seen.append(body)
        _Provider.seen_headers.append({k.lower(): v for k, v in self.headers.items()})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for item in STREAM:
            data = item if isinstance(item, str) else json.dumps(item)
            self.wfile.write(f"data: {data}\n\n".encode())


def _config(port: int) -> SimpleNamespace:
    return SimpleNamespace(
        api_format="openai",
        api_surface="chat_completions",
        base_url=f"http://127.0.0.1:{port}/v1",
        api_key="local-test",
        model="local",
        reasoning_effort="max",
    )


def _normalized(messages: list[dict]) -> list[dict]:
    out = []
    for message in messages:
        copy = json.loads(json.dumps(message))
        for call in copy.get("tool_calls") or []:
            arguments = call.get("function", {}).get("arguments")
            if isinstance(arguments, str):
                call["function"]["arguments"] = json.loads(arguments)
        out.append(copy)
    return out


TOOLS = [
    {
        "name": "create_project",
        "description": "create a project",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}},
    }
]


def test_sdk_turn_matches_the_python_adapter():
    with ThreadingHTTPServer(("127.0.0.1", 0), _Provider) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            messages = [{"role": "user", "content": "make a project"}]
            cancel = threading.Event()
            texts: list[str] = []

            reference = ConversationAdapter(_config(server.server_port))
            expected = reference.turn(messages, "system", TOOLS, texts.append, cancel)

            _Provider.seen.clear()
            text_events: list[str] = []
            reasoning: list[str] = []
            adapter = SdkConversationAdapter(_config(server.server_port))
            actual = adapter.turn(
                messages, "system", TOOLS, text_events.append, cancel, reasoning.append
            )

            assert actual.text == expected.text == "thinking"
            assert [call.name for call in actual.tools] == [call.name for call in expected.tools]
            assert [call.id for call in actual.tools] == [call.id for call in expected.tools]
            assert [call.arguments for call in actual.tools] == [
                call.arguments for call in expected.tools
            ]
            # The SDK re-serializes tool arguments compactly. Providers parse
            # JSON, so only the parsed value has to match, not the whitespace.
            assert _normalized(actual.messages) == _normalized(expected.messages)
            assert actual.usage == expected.usage
            assert "".join(text_events) == "thinking"
            payload = _Provider.seen[0]
            assert payload["messages"][0] == {"role": "system", "content": "system"}
            assert payload["tools"][0]["function"]["name"] == "create_project"
        finally:
            server.shutdown()
            thread.join()


def test_sdk_turn_passes_opencode_headers_to_sdk(monkeypatch):
    """OpenCode's gateway rejects requests without x-opencode-session; the
    SDK turn path must forward the routing headers when the SDK supports them."""
    import backend.ops.sdk_adapter as sdk_adapter

    captured = {}

    async def fake_turn_wire(config, messages, tools, **kwargs):
        captured["headers"] = kwargs.get("headers")
        captured["system"] = kwargs.get("system")
        return SimpleNamespace(
            text="ok",
            usage=SimpleNamespace(input_tokens=3, output_tokens=2),
            messages=[{"role": "assistant", "content": "ok"}],
            tool_calls=[],
            truncated=False,
        )

    monkeypatch.setattr(sdk_adapter, "turn_wire", fake_turn_wire)
    monkeypatch.setattr(
        sdk_adapter,
        "opencode_provider_headers",
        lambda _base_url, session_id: {
            "x-opencode-session": session_id,
            "User-Agent": "IPC_CTFAgent/1.0",
        },
    )
    adapter = SdkConversationAdapter(_config(1), provider_session_id="sess-test-123")
    turn = adapter.turn(
        [{"role": "user", "content": "make a project"}],
        "system",
        TOOLS,
        lambda _chunk: None,
        threading.Event(),
    )

    assert turn.text == "ok"
    assert captured["headers"] == {
        "x-opencode-session": "sess-test-123",
        "User-Agent": "IPC_CTFAgent/1.0",
    }
    assert captured["system"] == "system"


def test_sdk_turn_tolerates_older_ipc_sdk_without_headers(monkeypatch):
    """Hosts with an ipc_sdk build that predates per-request headers must keep
    running the SDK turn path (headers are simply omitted)."""
    import backend.ops.sdk_adapter as sdk_adapter

    captured = {}

    async def old_turn_wire(config, messages, tools=(), *, system=None, callback=None, max_output_tokens=None):
        captured["called"] = True
        return SimpleNamespace(
            text="ok",
            usage=SimpleNamespace(input_tokens=1, output_tokens=1),
            messages=[{"role": "assistant", "content": "ok"}],
            tool_calls=[],
            truncated=False,
        )

    monkeypatch.setattr(sdk_adapter, "turn_wire", old_turn_wire)
    monkeypatch.setattr(
        sdk_adapter,
        "opencode_provider_headers",
        lambda _base_url, session_id: {"x-opencode-session": session_id},
    )
    adapter = SdkConversationAdapter(_config(1), provider_session_id="sess-old-sdk")
    turn = adapter.turn(
        [{"role": "user", "content": "hi"}],
        "system",
        TOOLS,
        lambda _chunk: None,
        threading.Event(),
    )

    assert turn.text == "ok"
    assert captured["called"] is True
