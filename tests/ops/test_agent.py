from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import pytest
import requests
from fastapi.testclient import TestClient

from backend.projects import store as project_store
from backend.core.config import LLMConfig
from backend.mcp.mcp_client import MCPClient
from backend.members.adapters import (
    ClaudeAdapter,
    DecisionOutputError,
    NonRetryableProviderError,
    OpenAICompatibleAdapter,
)

from backend.ops.ipc_mcp import build_ipc_mcp
from backend.ops.network import NetworkPolicyError, WorkflowHttpClient
from backend.ops.store import OpsStore
from backend.ops.tools import OpsToolError, OpsToolExecutor

pytestmark = pytest.mark.postgres


def _configure_mock(client: TestClient):
    response = client.put(
        "/api/ops/config",
        json={
            "api_format": "mock",
            "api_key": "ops-secret-key",
            "base_url": "https://llm.invalid/v1",
            "model": "ops-model",
        },
    )
    assert response.status_code == 200
    return response


def _streaming_adapter(turns):
    """Build a ConversationAdapter stand-in that replays scripted turns."""

    class FakeConversationAdapter:
        def __init__(self, *args, **kwargs):
            self.turns = list(turns)
            self.seen = []
            self.tool_names = []
            FakeConversationAdapter.instances.append(self)

        def turn(self, messages, system, tools, emit, cancel):
            self.seen.append(list(messages))
            self.tool_names = [tool["name"] for tool in tools]
            turn = self.turns.pop(0)
            emit(turn.text)
            return turn

        def tool_result(self, call, output):
            return {
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(output, ensure_ascii=False),
            }

    FakeConversationAdapter.instances = []
    return FakeConversationAdapter


def _configure_openai(client, **extra):
    payload = {
        "api_format": "openai",
        "api_key": "openai-secret-key",
        "base_url": "https://api.openai.invalid/v1",
        "model": "openai-model",
    }
    payload.update(extra)
    response = client.put("/api/ops/config", json=payload)
    assert response.status_code == 200
    return client.app.state.ipc.ops_agent_service


class _HealthTools:
    def catalog(self):
        return [
            {
                "name": "task_sandbox_health",
                "description": "probe",
                "parameters": {"type": "object", "properties": {}},
            }
        ]

    def execute(self, name, arguments, **_kwargs):
        return {"ok": True, "status": "running"}


def test_ops_tool_transcript_is_durable_and_visible_to_the_next_turn(client, monkeypatch):
    """The intermediate tool call and its result must survive into context.

    The legacy JSON-in-prose protocol stored only the final reply, so a later
    turn could not see what had already run. Tool rounds are now part of the
    durable transcript.
    """
    from backend.competition.conversation import ToolCall, Turn

    service = _configure_openai(client, api_surface="responses")
    adapter_class = _streaming_adapter(
        [
            Turn(
                [{"role": "assistant", "tool_calls": [{"id": "call-1"}]}],
                [ToolCall("call-1", "task_sandbox_health", {"project_id": "proj_openai"})],
                "",
            ),
            Turn(
                [{"role": "assistant", "content": "OpenAI action completed"}],
                [],
                "OpenAI action completed",
            ),
        ]
    )
    monkeypatch.setattr("backend.ops.agent_bridge.ConversationAdapter", adapter_class)
    service.tools = _HealthTools()

    streamed = client.post("/api/ops/chat/stream", json={"message": "inspect the sandbox"})

    assert streamed.status_code == 200
    events = [json.loads(line) for line in streamed.text.splitlines() if line.strip()]
    assert events[0]["type"] == "session"
    assert events[1]["type"] == "run"
    assert events[1]["run_id"].startswith("run_")
    logs = [item["event"] for item in events if item["type"] == "log"]
    assert any(item["text"] == "OpenAI-compatible IPC started" for item in logs)
    assert any(item["label"] == "Tool · task_sandbox_health" for item in logs)
    assert any(item["label"] == "Tool result · task_sandbox_health" for item in logs)
    completed = next(item["response"] for item in events if item["type"] == "complete")
    assert completed["reply"] == "OpenAI action completed"
    assert completed["tool_calls"] == [
        {"name": "task_sandbox_health", "project_id": "proj_openai", "ok": True}
    ]

    adapter = adapter_class.instances[0]
    assert "task_sandbox_health" in adapter.tool_names
    assert "propose_platform_workflow" not in adapter.tool_names

    second_turn = adapter.seen[1]
    assert any(m.get("role") == "assistant" and m.get("tool_calls") for m in second_turn)
    tool_messages = [m for m in second_turn if m.get("role") == "tool"]
    assert tool_messages
    assert "running" in tool_messages[-1]["content"]

    session_id = completed["session_id"]
    agent_session_id = service.store.agent_session_id(session_id)
    assert agent_session_id
    kinds = [event["kind"] for event in service.agent_store.events(agent_session_id)]
    assert kinds == [
        "provider_messages",
        "provider_messages",
        "tool_call",
        "tool_result",
        "provider_messages",
    ]

    history = client.get(f"/api/ops/sessions/{session_id}").json()
    assert history["active_run"] is None
    assert history["context_mode"] == "agent_session"
    assert history["agent_context_ready"] is True
    assert history["agent_session_id"] == agent_session_id
    assert [item["content"] for item in history["messages"]] == [
        "inspect the sandbox",
        "OpenAI action completed",
    ]


def test_ops_has_no_fixed_tool_round_ceiling(client, monkeypatch):
    """A long investigation is ordinary work, not a condition to abort on."""
    from backend.competition.conversation import ToolCall, Turn

    service = _configure_openai(client)
    turns = [
        Turn(
            [{"role": "assistant", "tool_calls": [{"id": f"call-{index}"}]}],
            [ToolCall(f"call-{index}", "task_sandbox_health", {"round": index})],
            "",
        )
        for index in range(20)
    ]
    turns.append(
        Turn([{"role": "assistant", "content": "done after 20"}], [], "done after 20")
    )
    adapter_class = _streaming_adapter(turns)
    monkeypatch.setattr("backend.ops.agent_bridge.ConversationAdapter", adapter_class)
    service.tools = _HealthTools()

    result = service.chat(message="keep digging")

    assert result["reply"] == "done after 20"
    assert len(result["tool_calls"]) == 20


def test_openai_chat_stream_can_be_interrupted(client, monkeypatch):
    """Cancellation must land at a safe boundary and discard the late answer."""
    from backend.competition.conversation import Turn

    service = _configure_openai(client)
    entered = threading.Event()
    release = threading.Event()

    class BlockingAdapter:
        def __init__(self, *args, **kwargs):
            pass

        def turn(self, messages, system, tools, emit, cancel):
            entered.set()
            assert release.wait(timeout=5)
            if cancel.is_set():
                raise InterruptedError("session cancelled")
            return Turn(
                [{"role": "assistant", "content": "must be discarded"}],
                [],
                "must be discarded",
            )

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": "{}"}

    monkeypatch.setattr("backend.ops.agent_bridge.ConversationAdapter", BlockingAdapter)
    follower = service.chat_stream(message="start an OpenAI action")
    session_event = next(follower)
    run_event = next(follower)
    assert entered.wait(timeout=5)

    interrupted = client.post(
        "/api/ops/chat/interrupt",
        json={
            "session_id": session_event["session_id"],
            "run_id": run_event["run_id"],
        },
    )
    assert interrupted.status_code == 200
    assert interrupted.json() == {
        "ok": True,
        "run_id": run_event["run_id"],
        "status": "interrupting",
    }
    release.set()
    remaining = list(follower)
    completed = next(item["response"] for item in remaining if item["type"] == "complete")
    assert completed["interrupted"] is True
    assert "OpenAI 运行日志已保存" in completed["reply"]
    history = client.get(f"/api/ops/sessions/{session_event['session_id']}").json()
    assert history["active_run"] is None
    assert "must be discarded" not in json.dumps(history, ensure_ascii=False)


def test_interrupt_chat_requests_cancellation_and_persists_status(client):
    client.put(
        "/api/ops/config",
        json={
            "api_format": "anthropic",
            "api_key": "ops-secret-key",
            "base_url": "https://api.anthropic.com",
            "model": "claude-opus-4-8",
        },
    )
    service = client.app.state.ipc.ops_agent_service
    session_id = service.store.create_session("interrupt")["id"]
    service.store.link_session_project(session_id, "proj_interrupt")
    service.store.create_run(session_id, "run_0123456789abcdef")
    response = client.post(
        "/api/ops/chat/interrupt",
        json={"session_id": session_id, "run_id": "run_0123456789abcdef"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "interrupting"
    active = client.get(f"/api/ops/sessions/{session_id}").json()["active_run"]
    assert active["id"] == "run_0123456789abcdef"
    assert active["cancel_requested"] is True
    events = client.get(f"/api/ops/sessions/{session_id}").json()["events"]
    assert events[-1]["text"] == "Operator requested interruption"


def test_active_ipc_conversation_cannot_be_deleted(client):
    assert client.get("/api/ops/config").status_code == 200
    service = client.app.state.ipc.ops_agent_service
    session_id = service.store.create_session("active")["id"]
    service.store.create_run(session_id, "run_abcdef0123456789")

    response = client.delete(f"/api/ops/sessions/{session_id}")

    assert response.status_code == 409
    assert "interrupt" in response.json()["detail"]
    assert service.store.get_session(session_id)["id"] == session_id


def test_ops_store_reuses_the_application_database(client):
    state = client.app.state.ipc
    store = OpsStore(state.root, state.db)
    with state.db.connect() as connection:
        tables = {
            row["table_name"]
            for row in connection.execute(
                """
                SELECT table_name FROM information_schema.tables
                WHERE table_schema = current_schema()
                  AND table_name IN ('sessions', 'events', 'runs', 'workflows')
                """
            )
        }
    assert tables == {"sessions", "events", "runs", "workflows"}
    assert store.db is state.db


def test_ipc_mcp_finalizes_project_with_real_writeup(client):
    server = build_ipc_mcp(lambda: client.app.state.ipc)

    async def run():
        async with MCPClient.in_process(server) as mcp:
            created = await mcp.call_tool(
                "ipc_start_challenge",
                {
                    "title": "MCP archived challenge",
                    "category": "web",
                    "origin": "http://challenge.invalid",
                },
            )
            return await mcp.call_tool(
                "ipc_finalize_challenge",
                {
                    "project_id": created["project_id"],
                    "flag": "flag{archive}",
                    "markdown": """# MCP archived challenge

## Summary

The IPC action agent recorded a deterministic, reproducible demonstration solve.

## Solution

```python
import re


def main() -> None:
    output = "service returned flag{archive}"
    match = re.search(r"flag\\{[^}]+\\}", output)
    if not match:
        raise SystemExit("flag not found")
    print(match.group(0))


if __name__ == "__main__":
    main()
```

## Flag

`flag{archive}`
""",
                },
            )

    completed = asyncio.run(run())
    assert completed["ok"] is True
    state = client.app.state.ipc
    assert completed["status"] == "solved"
    assert completed["postprocess_status"] in {"pending", "running", "completed"}
    assert completed["wp_path"]
    assert "archive" not in completed
    assert Path(completed["wp_path"]).is_file()

    deadline = time.monotonic() + 8
    postprocess = None
    while time.monotonic() < deadline:
        with state.db.connect() as connection:
            postprocess = connection.execute(
                "SELECT postprocess_status FROM projects WHERE id = %s",
                (completed["project_id"],),
            ).fetchone()
        if postprocess and postprocess["postprocess_status"] == "completed":
            break
        time.sleep(0.05)
    assert postprocess is not None
    assert postprocess["postprocess_status"] == "completed"
    writeups = client.get("/wp/completed").json()["writeups"]
    assert any(item["project_id"] == completed["project_id"] for item in writeups)

    with state.db.connect() as connection:
        connection.execute("DELETE FROM projects WHERE id = %s", (completed["project_id"],))
    archived_wp = client.get("/wp/completed").json()["writeups"]
    assert any(
        item.get("archived") is True
        and item.get("source_project_id") == completed["project_id"]
        for item in archived_wp
    )
    archived_logs = client.get("/logs/projects").json()["logs"]
    assert any(
        item.get("archived") is True
        and item.get("source_project_id") == completed["project_id"]
        for item in archived_logs
    )


def test_ipc_mcp_flag_conflict_does_not_overwrite_existing_writeup(client):
    state = client.app.state.ipc
    server = build_ipc_mcp(lambda: state)
    first_markdown = """# MCP conflict test

## Summary

This fixture preserves the first verified writeup when a conflicting finalizer loses.

## Solution

```python
import re


def main() -> None:
    output = "service returned flag{first}"
    match = re.search(r"flag\\{[^}]+\\}", output)
    if not match:
        raise SystemExit("flag not found")
    print(match.group(0))


if __name__ == "__main__":
    main()
```

## Flag

`flag{first}`
"""
    conflicting_markdown = first_markdown.replace("flag{first}", "flag{second}")

    async def run():
        async with MCPClient.in_process(server) as mcp:
            created = await mcp.call_tool(
                "ipc_start_challenge",
                {
                    "title": "MCP conflict test",
                    "category": "web",
                    "origin": "http://challenge.invalid",
                },
            )
            project_id = created["project_id"]
            first = await mcp.call_tool(
                "ipc_finalize_challenge",
                {"project_id": project_id, "flag": "flag{first}", "markdown": first_markdown},
            )
            conflict = await mcp.call_tool(
                "ipc_finalize_challenge",
                {
                    "project_id": project_id,
                    "flag": "flag{second}",
                    "markdown": conflicting_markdown,
                },
            )
            return project_id, first, conflict

    project_id, first, conflict = asyncio.run(run())
    assert first["ok"] is True
    assert conflict["ok"] is False
    assert conflict["conflict"] is True
    path = Path(first["wp_path"])
    assert path.read_text(encoding="utf-8") == first_markdown.rstrip() + "\n"
    with state.db.connect() as connection:
        project = connection.execute(
            "SELECT flag, wp_path FROM projects WHERE id = %s", (project_id,)
        ).fetchone()
    assert project == {"flag": "flag{first}", "wp_path": str(path)}


def test_ops_config_is_independent_persistent_and_redacted(client):
    response = _configure_mock(client)
    body = response.json()
    assert body["configured"] is True
    assert body["api_key_set"] is True
    assert "ops-secret-key" not in response.text

    root = client.app.state.ipc.root / "data" / "ops-agent"
    assert "ops-secret-key" not in (root / "config.json").read_text(encoding="utf-8")
    assert "ops-secret-key" in (root / "secrets.json").read_text(encoding="utf-8")

    service = client.app.state.ipc.ops_agent_service
    reloaded = type(service)(client.app.state.ipc)
    assert reloaded.config_view()["model"] == "ops-model"
    assert "ops-secret-key" not in str(reloaded.config_view())


def test_chat_is_multi_turn_and_structured_secrets_never_enter_history(client):
    _configure_mock(client)
    first = client.post(
        "/api/ops/chat",
        json={
            "message": "Use abcdefghijklmnop as the platform credential",
            "secrets": {"platform_token": "abcdefghijklmnop"},
        },
    )
    assert first.status_code == 200
    assert "abcdefghijklmnop" not in first.text
    assert "{{secret.platform_token}}" in first.json()["reply"]
    session_id = first.json()["session_id"]

    second = client.post(
        "/api/ops/chat",
        json={"session_id": session_id, "message": "What did I ask you to configure?"},
    )
    assert second.status_code == 200
    history = client.get(f"/api/ops/sessions/{session_id}")
    assert history.status_code == 200
    assert len(history.json()["messages"]) == 4
    assert "abcdefghijklmnop" not in history.text

    with client.app.state.ipc.db.connect() as connection:
        stored = " ".join(
            str(value)
            for row in connection.execute(
                "SELECT content FROM messages WHERE session_id = %s", (session_id,)
            )
            for value in row.values()
        )
    assert "abcdefghijklmnop" not in stored
    secret_file = client.app.state.ipc.root / "data" / "ops-agent" / "secrets.json"
    assert "abcdefghijklmnop" in secret_file.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "message",
    [
        "platform token: abcdefghijklmnop",
        "platform token abcdefghijklmnop",
        "平台 token是abcdefghijklmnop",
        "Cookie: session=abcdefghijklmnop",
        "Authorization: Bearer abcdefghijklmnop",
    ],
)
def test_chat_accepts_direct_credentials(client, message):
    _configure_mock(client)
    response = client.post(
        "/api/ops/chat",
        json={"message": message},
    )
    assert response.status_code == 200
    session_id = response.json()["session_id"]
    history = client.get(f"/api/ops/sessions/{session_id}").json()
    assert message in [item["content"] for item in history["messages"]]


def test_ops_tools_are_exposed_and_chat_runs_a_tool_loop(client, monkeypatch):
    from backend.competition.conversation import ToolCall, Turn

    _configure_mock(client)
    tools_response = client.get("/api/ops/tools")
    assert tools_response.status_code == 200
    definitions = {item["name"]: item for item in tools_response.json()["tools"]}
    assert {"list_task_sandboxes", "task_sandbox_health", "task_sandbox_exec"} <= set(definitions)
    assert "host_exec" not in definitions

    service = client.app.state.ipc.ops_agent_service
    executed = []

    class FakeTools:
        def catalog(self):
            return [
                {
                    "name": "list_task_sandboxes",
                    "description": "List active sandboxes",
                    "parameters": {"type": "object", "properties": {}},
                }
            ]

        def execute(self, name, arguments, **_kwargs):
            executed.append((name, arguments))
            return {"ok": True, "privilege": "application", "stdout": "No active sandboxes"}

    service.tools = FakeTools()
    adapter_class = _streaming_adapter(
        [
            Turn(
                [{"role": "assistant", "tool_calls": [{"id": "list-1"}]}],
                [ToolCall("list-1", "list_task_sandboxes", {})],
                "",
            ),
            Turn(
                [{"role": "assistant", "content": "No active sandboxes"}],
                [],
                "No active sandboxes",
            ),
        ]
    )
    monkeypatch.setattr("backend.ops.agent_bridge.ConversationAdapter", adapter_class)
    response = client.post("/api/ops/chat", json={"message": "List active sandboxes"})

    assert response.status_code == 200
    assert executed == [("list_task_sandboxes", {})]
    assert response.json()["tool_calls"] == [{"name": "list_task_sandboxes", "project_id": None, "ok": True}]
    tool_messages = [
        message
        for message in adapter_class.instances[0].seen[1]
        if message.get("role") == "tool"
    ]
    assert tool_messages and "No active sandboxes" in tool_messages[-1]["content"]
    assert "No active sandboxes" in response.json()["reply"]


def test_host_access_is_not_available(client):
    executor = OpsToolExecutor(client.app.state.ipc)
    assert not hasattr(executor, "host_exec")
    with pytest.raises(OpsToolError, match="unknown IPC tool"):
        executor.execute("host_exec", {})
    server = build_ipc_mcp(lambda: client.app.state.ipc)
    assert "ipc_host_exec" not in {tool.name for tool in asyncio.run(server.list_tools())}


def test_dns_rebinding_to_private_address_is_blocked_before_transport(monkeypatch):
    answers = ["93.184.216.34", "127.0.0.1"]

    def resolver(host, port, **kwargs):
        address = answers.pop(0)
        return [(2, 1, 6, "", (address, port))]

    called = False

    def transport(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("transport must not receive a rebound private address")

    monkeypatch.setattr("backend.ops.network._pinned_request", transport)
    http = WorkflowHttpClient(["https://example.test/api"], resolver=resolver)
    with pytest.raises(NetworkPolicyError, match="non-public"):
        http.get("https://example.test/api")
    assert called is False


# --- Provider adapters used by the IPC turn layer --------------------------


def test_existing_openai_decide_does_not_gain_chat_only_max_tokens(monkeypatch):
    captured = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": '{"action":"done","reason":"ok"}'}}]}

    def fake_post(url, **kwargs):
        captured.update(kwargs["json"])
        return FakeResponse()

    monkeypatch.setattr("requests.post", fake_post)
    adapter = OpenAICompatibleAdapter(
        LLMConfig(
            api_format="openai",
            api_key="key",
            base_url="https://llm.invalid/v1",
            model="model",
        )
    )
    assert adapter.decide({"step": 1}).kind == "done"
    assert "max_tokens" not in captured
    assert "thinking" not in captured


def test_gpt_56_auto_uses_responses_structured_output(monkeypatch):
    calls = []

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "status": "completed",
                "output": [
                    {"type": "reasoning", "summary": []},
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": '{"action":"bash","command":"id"}',
                            }
                        ],
                    },
                ],
                "usage": {
                    "output_tokens": 42,
                    "output_tokens_details": {"reasoning_tokens": 3},
                },
            }

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResponse()

    monkeypatch.setattr("requests.post", fake_post)
    adapter = OpenAICompatibleAdapter(
        LLMConfig(
            api_format="openai",
            api_key="key",
            base_url="https://api.openai.com",
            model="gpt-5.6",
        )
    )

    action = adapter.decide({"step": 1})

    assert action.kind == "bash"
    assert calls[0][0] == "https://api.openai.com/v1/responses"
    body = calls[0][1]["json"]
    assert "input" in body and "messages" not in body
    assert "max_output_tokens" not in body
    assert body["reasoning"] == {"effort": "high"}
    assert body["text"]["format"]["type"] == "json_schema"
    assert "temperature" not in body
    assert adapter._last_response_meta["surface"] == "responses"
    assert adapter._last_response_meta["reasoning_tokens"] == 3


def test_gpt_56_auto_falls_back_to_chat_and_caches_surface(monkeypatch):
    calls = []

    class FakeResponse:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self.payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

        def json(self):
            return self.payload

    def fake_post(url, **kwargs):
        calls.append((url, kwargs["json"]))
        if url.endswith("/responses"):
            return FakeResponse(404, {"error": {"message": "unknown endpoint"}})
        return FakeResponse(
            200,
            {"choices": [{"finish_reason": "stop", "message": {"content": '{"action":"done","reason":"ok"}'}}]},
        )

    monkeypatch.setattr("requests.post", fake_post)
    adapter = OpenAICompatibleAdapter(
        LLMConfig(
            api_format="openai",
            api_key="key",
            base_url="https://gateway.invalid/v1",
            model="gpt-5.6",
        )
    )

    assert adapter.decide({"step": 1}).kind == "done"
    assert adapter.decide({"step": 2}).kind == "done"

    assert calls[0][0].endswith("/v1/responses")
    assert calls[1][0].endswith("/v1/chat/completions")
    assert "max_completion_tokens" not in calls[1][1]
    assert "max_tokens" not in calls[1][1]
    assert calls[1][1]["reasoning_effort"] == "high"
    assert calls[2][0].endswith("/v1/chat/completions")
    assert sum(url.endswith("/responses") for url, _ in calls) == 1


def test_openai_structured_output_degrades_from_schema_to_json_mode(monkeypatch):
    requests_seen = []

    class FakeResponse:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self.payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

        def json(self):
            return self.payload

    def fake_post(url, **kwargs):
        requests_seen.append(kwargs["json"])
        if len(requests_seen) == 1:
            return FakeResponse(
                400,
                {"error": {"message": "response_format json_schema is not supported"}},
            )
        return FakeResponse(
            200,
            {"choices": [{"message": {"content": '{"action":"done","reason":"ok"}'}}]},
        )

    monkeypatch.setattr("requests.post", fake_post)
    adapter = OpenAICompatibleAdapter(
        LLMConfig(
            api_format="openai",
            api_surface="chat_completions",
            api_key="key",
            base_url="https://api.openai.com/v1",
            model="gpt-5.6",
        )
    )

    assert adapter.decide({"step": 1}).kind == "done"
    assert requests_seen[0]["response_format"]["type"] == "json_schema"
    assert requests_seen[1]["response_format"] == {"type": "json_object"}


def test_openai_does_not_retry_auth_errors(monkeypatch):
    calls = 0

    class FakeResponse:
        status_code = 401

        def raise_for_status(self):
            raise requests.HTTPError("HTTP 401", response=self)

        def json(self):
            return {"error": {"message": "invalid API key"}}

    def fake_post(url, **kwargs):
        nonlocal calls
        calls += 1
        return FakeResponse()

    monkeypatch.setattr("requests.post", fake_post)
    adapter = OpenAICompatibleAdapter(
        LLMConfig(
            api_format="openai",
            api_key="secret-never-log",
            base_url="https://api.openai.com/v1",
            model="gpt-5.6",
        )
    )

    with pytest.raises(NonRetryableProviderError) as caught:
        adapter.decide({"step": 1})
    assert calls == 1
    assert caught.value.retryable is False
    assert caught.value.status_code == 401


def test_deepseek_decide_uses_json_mode_and_repairs_invalid_output(monkeypatch):
    requests_seen = []
    contents = iter(
        [
            ("I should inspect the target first.", "stop"),
            ('{"action":"bash","command":"file ./target"}', "stop"),
        ]
    )

    class FakeResponse:
        def __init__(self, content, finish_reason):
            self.content = content
            self.finish_reason = finish_reason

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "finish_reason": self.finish_reason,
                        "message": {"content": self.content, "reasoning_content": "brief reasoning"},
                    }
                ]
            }

    def fake_post(url, **kwargs):
        requests_seen.append(kwargs["json"])
        return FakeResponse(*next(contents))

    monkeypatch.setattr("requests.post", fake_post)
    adapter = OpenAICompatibleAdapter(
        LLMConfig(
            api_format="deepseek",
            api_key="key",
            base_url="https://api.deepseek.invalid/v1",
            model="deepseek-chat",
        )
    )

    action = adapter.decide({"step": 1})

    assert action.kind == "bash"
    assert action.args["command"] == "file ./target"
    assert len(requests_seen) == 2
    assert all(body["response_format"] == {"type": "json_object"} for body in requests_seen)
    assert all(body["thinking"] == {"type": "disabled"} for body in requests_seen)
    assert "max_tokens" not in requests_seen[0]
    assert requests_seen[0]["temperature"] == 0.0


def test_decision_output_error_preserves_safe_response_diagnostics(monkeypatch):
    calls = 0

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": "still not an action"},
                    }
                ]
            }

    def fake_post(url, **kwargs):
        nonlocal calls
        calls += 1
        return FakeResponse()

    monkeypatch.setattr("requests.post", fake_post)
    adapter = OpenAICompatibleAdapter(
        LLMConfig(
            api_format="deepseek",
            api_key="key",
            base_url="https://api.deepseek.invalid/v1",
            model="deepseek-chat",
        )
    )

    with pytest.raises(DecisionOutputError) as caught:
        adapter.decide({"step": 1})

    # Both the initial request and the repair pass now retry once with an
    # explicit output budget because the provider reported finish_reason=length
    # (its default cap), so the failure takes 4 requests instead of 2.
    assert calls == 4
    assert len(caught.value.attempts) == 2
    assert caught.value.attempts[-1]["response"]["finish_reason"] == "length"
    assert caught.value.attempts[-1]["preview"] == "still not an action"
    assert "finish_reason=length" in str(caught.value)


def test_anthropic_decide_keeps_original_request_fields(monkeypatch):
    captured = {"json": {}, "headers": {}}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"content": [{"text": '{"action":"done","reason":"ok"}'}]}

    def fake_post(url, **kwargs):
        captured["url"] = url
        captured["json"].update(kwargs["json"])
        captured["headers"].update(kwargs["headers"])
        return FakeResponse()

    monkeypatch.setattr("requests.post", fake_post)
    adapter = ClaudeAdapter(
        LLMConfig(
            api_format="anthropic",
            api_key="key",
            base_url="https://llm.invalid",
            model="model",
        )
    )
    assert adapter.decide({"step": 1}).kind == "done"
    assert captured["json"]["max_tokens"] == 1024
    assert "temperature" not in captured["json"]
    assert captured["headers"]["x-api-key"] == "key"
    assert captured["url"] == "https://llm.invalid/v1/messages"


def test_anthropic_adapter_joins_text_blocks_and_ignores_thinking(monkeypatch):
    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "content": [
                    {"type": "thinking", "thinking": "hidden"},
                    {"type": "text", "text": "first"},
                    {"type": "text", "text": "second"},
                ],
                "stop_reason": "end_turn",
                "usage": {"output_tokens": 2},
            }

    monkeypatch.setattr("requests.post", lambda url, **kwargs: FakeResponse())
    adapter = ClaudeAdapter(
        LLMConfig(
            api_format="anthropic",
            api_key="key",
            base_url="https://anthropic.invalid/v1/messages",
            model="claude-model",
        )
    )

    assert adapter.chat([{"role": "user", "content": "hello"}]) == "first\nsecond"
    assert adapter._last_response_meta["reasoning_present"] is True
    assert adapter._last_response_meta["completion_tokens"] == 2

def test_conversation_files_are_isolated_and_removed_with_session(client):
    root = "/api/ops/sessions"
    first, second = [client.post(root).json()["id"] for _ in range(2)]
    session = f"{root}/{first}"
    assert client.patch(session, json={"title": "    "}).status_code == 400
    assert client.patch(session, json={"title": " Notes "}).json()["title"] == "Notes"
    assert client.get(session).json()["session"]["title"] == "Notes"
    store = client.app.state.ipc.ops_agent_service.store
    store.append_message(first, "user", "What changed?")
    store.append_message(first, "assistant", "Notes updated.")
    summary = client.get(session + "/summary").json()
    assert summary == {"message_count": 2, "latest_request": "What changed?", "latest_reply": "Notes updated."}
    files = session + "/workspace"
    saved = client.post(files, files={"file": ("notes.md", b"# notes")})
    assert saved.status_code == 201, saved.text
    record = saved.json()
    assert record["size"] == 7 and "path" not in record
    assert client.get(files).json()["files"] == [record]
    file_id = record["id"]
    download = client.get(f"{files}/{file_id}")
    assert download.content == b"# notes"
    assert "HttpOnly" in saved.headers["set-cookie"]
    cookies = dict(client.cookies)
    client.cookies.clear()
    try:
        assert client.get(files).status_code == 403
        assert client.get(f"{files}/{file_id}").status_code == 403
        assert client.delete(f"{files}/{file_id}").status_code == 403
        assert client.delete(session).status_code == 403
    finally:
        client.cookies.update(cookies)
    assert download.headers["content-disposition"].startswith("attachment;")
    assert client.get(f"{root}/{second}/workspace/{file_id}").status_code == 404
    assert client.delete(f"{root}/{second}/workspace/{file_id}").status_code == 404
    assert client.post(files, files={"file": ("../bad.txt", b"no")}).status_code == 400
    assert client.get(session + "/summary").json() == summary
    assert client.delete(f"{files}/{file_id}").status_code == 204
    assert not client.get(files).json()["files"]
    client.post(files, files={"file": ("again.txt", b"note")})
    folder = client.app.state.ipc.ops_agent_service.store.root / "workspace" / "sessions" / first
    assert folder.exists()
    assert client.delete(session).status_code == 204
    assert not folder.exists()
    assert client.get(files).status_code == 404


def test_platform_docs_are_read_only_and_discovered_at_runtime(client, tmp_path, monkeypatch):
    from backend.ops import platform_docs

    root = "/api/ops/platform-skills"
    monkeypatch.setattr(platform_docs, "_ROOT", tmp_path.resolve())
    assert client.get(root).json() == {"skills": []}
    folder = tmp_path / "example"
    folder.mkdir()
    (folder / "SKILL.md").write_text("---\nname: Notes\n---\n# Notes\n\nReference", encoding="utf-8")
    (folder / "adapter.py").write_text("raise RuntimeError()", encoding="utf-8")
    assert client.get(root).json()["skills"] == [{"id": "example", "name": "Notes", "description": "Reference"}]
    assert client.get(root + "/example").json()["content"] == "# Notes\n\nReference"
    assert client.get(root + "/missing").status_code == 404
    assert client.post(root + "/example").status_code == 405


def test_ops_composer_modes_context_and_export(client, monkeypatch):
    import io
    import zipfile

    from backend.competition.conversation import Turn
    from backend.ops.agent_bridge import OpsToolBridge

    service = _configure_openai(client)
    adapter = _streaming_adapter([Turn([{"role": "assistant", "content": "draft"}], [], "draft")])
    models = []

    class CaptureModel(adapter):
        def __init__(self, config, **kwargs):
            models.append(config.model)
            super().__init__(config, **kwargs)

    monkeypatch.setattr("backend.ops.agent_bridge.ConversationAdapter", CaptureModel)
    result = client.post("/api/ops/chat/stream", json={
        "message": "outline", "options": {"mode": "plan", "model": "gpt-4o"},
    })
    events = [json.loads(line) for line in result.text.splitlines() if line.strip()]
    sid = events[-1]["response"]["session_id"]
    assert models == ["gpt-4o"] and not adapter.instances[-1].tool_names
    assert service.config_view()["model"] == "openai-model"
    bridge = OpsToolBridge(service, sid, tools_enabled=False)
    assert not bridge.execute("unavailable", {}, idempotency_key="test")["ok"]
    context = client.get("/api/ops/context", params={"session_id": sid, "model": "gpt-4o"}).json()
    assert context["used"] > 0 and context["limit"] > 0
    assert not context["compacted"]
    for i in range(128):
        service.store.append_message(sid, "user", f"note {i}")
    response = client.get(f"/api/ops/sessions/{sid}/export")
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as bundle:
        assert set(bundle.namelist()) == {"activity.jsonl", "messages.jsonl"}
        exported = [json.loads(line)["content"] for line in bundle.read("messages.jsonl").splitlines()]
        assert exported == ["outline", "draft", *(f"note {i}" for i in range(128))]
