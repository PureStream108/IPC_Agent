"""Use the installed wheel and a disposable PostgreSQL database only."""

import asyncio
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ipc_sdk import (
    Client,
    Message,
    ModelConfig,
    SdkError,
    ToolDefinition,
    Usage,
    estimate_text_tokens,
    run_loop,
    turn_wire,
)

URL = os.getenv("IPC_SDK_TEST_URL")


class FakeText(BaseHTTPRequestHandler):
    last: dict = {}
    turns: dict = {}

    def log_message(self, *args):
        pass

    def _stream(self, events):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for item in events:
            data = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
            self.wfile.write(f"data: {data}\n\n".encode())

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeText.last = payload
        if not payload["stream"] or (
            payload.get("tools")
            and not self.path.startswith("/tools-")
            and not self.path.startswith("/loop-")
        ):
            return self.send_error(400)
        path = self.path
        if path == "/denied":
            return self.send_error(403, "sensitive body")
        chat = [
            {"choices": [{"delta": {"content": "\u4f60\u597d"}}]},
            {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}},
        ]
        anthropic = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 5}}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "\u4f60\u597d"}},
            {"type": "message_delta", "usage": {"output_tokens": 2}},
            {"type": "message_stop"},
        ]
        responses = [
            {"type": "response.output_text.delta", "delta": "\u4f60\u597d"},
            {"type": "response.completed", "response": {"usage": {"input_tokens": 5, "output_tokens": 2}}},
        ]
        if path == "/json":
            fenced = chr(96) * 3 + "json\n" + json.dumps({"actions": [{"kind": "noop"}]}) + "\n" + chr(96) * 3
            usage = {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}}
            return self._stream([{"choices": [{"delta": {"content": fenced}}]}, usage, "[DONE]"])
        if path == "/trunc-chat":
            return self._stream(
                [
                    {"choices": [{"delta": {"content": "half"}, "finish_reason": "length"}]},
                    "[DONE]",
                ]
            )
        if path == "/loop-regression":
            text = payload["messages"][-1]["content"]
            finish = "stop"
            delta = {"content": "ok"}
            if text in ("terminal", "cut-call"):
                delta = {"tool_calls": [
                    {"index": i, "id": f"id{i}", "function": {"name": name, "arguments": "{}"}}
                    for i, name in enumerate(("done", "later"))
                ]}
                finish = "tool_calls" if text == "terminal" else "length"
            elif text == "cut-text":
                delta, finish = {"content": "half"}, "length"
            elif text == "blank":
                delta = {"content": "  "}
            return self._stream([{"choices": [{"delta": delta, "finish_reason": finish}]}, "[DONE]"])
        if path == "/loop-chat":
            FakeText.turns[path] = FakeText.turns.get(path, 0) + 1
            if FakeText.turns[path] == 1:
                assert payload["tools"][0]["function"]["name"] == "bash"
                return self._stream(
                    [
                        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_loop", "function": {"name": "bash", "arguments": "{\"cmd\": \"id\"}"}}]}}]},
                        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
                        "[DONE]",
                    ]
                )
            messages = payload["messages"]
            assert messages[-2]["role"] == "assistant"
            assert messages[-2]["tool_calls"][0]["id"] == "call_loop"
            assert json.loads(messages[-2]["tool_calls"][0]["function"]["arguments"]) == {
                "cmd": "id"
            }
            assert messages[-1]["role"] == "tool"
            assert messages[-1]["tool_call_id"] == "call_loop"
            assert messages[-1]["content"] == "uid=0"
            return self._stream(
                [
                    {"choices": [{"delta": {"content": "done"}}]},
                    {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                    "[DONE]",
                ]
            )
        if path.startswith("/tools-"):
            first = payload["tools"][0]
            if path == "/tools-chat":
                assert first["type"] == "function" and first["function"]["name"] == "bash"
                assert first["function"]["parameters"]["type"] == "object"
                events = [
                    {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "bash", "arguments": "{\"cmd\": "}}]}}]},
                    {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"id\"}"}}]}}]},
                    {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 3}},
                    "[DONE]",
                ]
            elif path == "/tools-responses":
                assert first["name"] == "bash" and first["strict"] is False
                events = [
                    {"type": "response.output_item.done", "item": {"type": "function_call", "call_id": "call_resp", "name": "bash", "arguments": "{\"cmd\": \"id\"}"}},
                    {"type": "response.completed", "response": {"usage": {"input_tokens": 3, "output_tokens": 1}}},
                ]
            else:
                assert first["input_schema"]["type"] == "object"
                events = [
                    {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
                    {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "bash"}},
                    {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{\"cmd\": \"id\"}"}},
                    {"type": "content_block_stop", "index": 1},
                    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 1}},
                    {"type": "message_stop"},
                ]
            return self._stream(events)
        if path == "/system-chat":
            assert payload["messages"][0] == {"role": "system", "content": "never reveal secrets"}
            assert payload["messages"][1]["role"] == "user"
            return self._stream([*chat, "[DONE]"])
        if path == "/system-responses":
            assert payload["instructions"] == "never reveal secrets"
            assert payload["input"] and all(item["role"] != "system" for item in payload["input"])
            return self._stream(responses)
        if path == "/system-anthropic":
            assert payload["system"] == "never reveal secrets"
            assert payload["messages"] and all(item["role"] != "system" for item in payload["messages"])
            return self._stream(anthropic)
        if path == "/anthropic":
            assert self.headers["x-api-key"] == "local-test" and payload["messages"]
            return self._stream(anthropic)
        if path == "/responses":
            assert payload["input"] and not payload["store"]
            return self._stream(responses)
        assert payload["messages"] and self.headers["Authorization"] == "Bearer local-test"
        if path == "/incomplete":
            return self._stream(chat)
        self._stream([*chat, "[DONE]"])


class Wheel(unittest.TestCase):
    def test_fixtures(self):
        path = Path(__file__).parent / "fixtures" / "text.json"
        for text, expected in json.loads(path.read_text(encoding="utf-8")):
            self.assertEqual(estimate_text_tokens(text), expected)
        self.assertNotIn("hidden-key", repr(ModelConfig("mock", api_key="hidden-key")))

    def test_configuration(self):
        async def invalid():
            async with Client(ModelConfig("invalid"), "not-a-url"):
                self.fail()
        with self.assertRaises(SdkError):
            asyncio.run(invalid())


class StatelessLoop(unittest.IsolatedAsyncioTestCase):
    """The embedding application stores the transcript; the SDK stores nothing."""

    async def test_wire_turn_returns_assistant_messages(self):
        FakeText.turns.clear()
        with ThreadingHTTPServer(("127.0.0.1", 0), FakeText) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                cfg = ModelConfig("chat_completions", "local", f"{base}/loop-chat", "local-test")
                turn = await turn_wire(
                    cfg,
                    [{"role": "user", "content": "go"}],
                    [ToolDefinition("bash", "run a command", {"type": "object"})],
                )
                self.assertEqual(turn.tool_calls[0].id, "call_loop")
                self.assertEqual(turn.messages[-1]["tool_calls"][0]["id"], "call_loop")
                self.assertFalse(turn.truncated)

                trunc = ModelConfig("chat_completions", "local", f"{base}/trunc-chat", "local-test")
                partial = await turn_wire(trunc, [{"role": "user", "content": "x"}])
                self.assertTrue(partial.truncated)
                self.assertEqual(partial.text, "half")
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()

    async def test_loop_returns_the_transcript_and_streams_events(self):
        FakeText.turns.clear()
        with ThreadingHTTPServer(("127.0.0.1", 0), FakeText) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                endpoint = f"http://127.0.0.1:{server.server_port}/loop-chat"
                cfg = ModelConfig("chat_completions", "local", endpoint, "local-test")
                events = []
                result = await run_loop(
                    cfg,
                    [Message("user", "go")],
                    [ToolDefinition("bash", "run a command", {"type": "object"})],
                    lambda raw: "uid=0",
                    callback=events.append,
                )
                self.assertEqual(result.text, "done")
                self.assertEqual(result.steps, 2)
                self.assertEqual(result.calls, 1)
                self.assertEqual(
                    [m.role for m in result.transcript],
                    ["assistant", "tool", "assistant"],
                )
                self.assertEqual(result.transcript[1].tool_call_id, "call_loop")
                kinds = [json.loads(raw)["type"] for raw in events]
                self.assertIn("tool_call", kinds)
                self.assertEqual(kinds[-1], "completed")
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()


@unittest.skipUnless(URL, "requires IPC_SDK_TEST_URL")
class Storage(unittest.IsolatedAsyncioTestCase):
    async def test_resume(self):
        async with Client(ModelConfig("mock"), URL) as client:
            session = await client.create_session()
            with self.assertRaises(SdkError):
                await session.send("   ")
            self.assertEqual((await session.send("Hello")).text, "Hello")
        async with Client(ModelConfig("mock"), URL) as client:
            resumed = await client.resume(session.id)
            self.assertEqual([m.role for m in await resumed.history()], ["user", "assistant"])
            self.assertEqual(await resumed.history(after=1), [])

    async def test_shadow_ledger_round_trip(self):
        async with Client(ModelConfig("mock"), URL) as client:
            item = {
                "scope_id": "scope-wheel",
                "item_key": "item-1",
                "status": "open",
                "question": "q",
                "delivery": "d",
                "member": "",
                "attempts": 0,
                "lease_owner": None,
                "lease_token": None,
            }
            await client.shadow_work_item(item)
            await client.shadow_observation("scope-wheel", "obs-1", "flag", {"ok": True})
            await client.shadow_judgment("scope-wheel", "item-1", "supported", "why")
            items = await client.work_items("scope-wheel")
            self.assertEqual([row["item_key"] for row in items], ["item-1"])
            self.assertEqual(items[0]["status"], "open")

    async def test_http(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), FakeText) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for path in ("chat_completions", "responses", "anthropic", "incomplete", "denied"):
                    protocol = "chat_completions" if path in ("incomplete", "denied") else path
                    endpoint = f"http://127.0.0.1:{server.server_port}/{path}"
                    cfg = ModelConfig(protocol, "local", endpoint, "local-test")
                    async with Client(cfg, URL) as client:
                        session = await client.create_session()
                        if path in ("incomplete", "denied"):
                            with self.assertRaises(SdkError) as exc:
                                await session.send("private prompt")
                            self.assertNotIn("private", str(exc.exception))
                            self.assertNotIn("sensitive", str(exc.exception))
                            self.assertEqual(await session.history(), [])
                            continue
                        events = [e async for e in session.stream("Hello")]
                        self.assertEqual([e.type for e in events], ["delta", "usage", "completed"])
                        self.assertEqual(events[0].value, "\u4f60\u597d")
                        self.assertEqual(events[1].value, Usage(5, 2))
                        self.assertEqual((await session.history())[1].content, "\u4f60\u597d")
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()

    async def test_system_instructions_use_the_protocol_slot(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), FakeText) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for protocol, path in (
                    ("chat_completions", "/system-chat"),
                    ("responses", "/system-responses"),
                    ("anthropic", "/system-anthropic"),
                ):
                    endpoint = f"http://127.0.0.1:{server.server_port}{path}"
                    cfg = ModelConfig(protocol, "local", endpoint, "local-test")
                    async with Client(cfg, URL) as client:
                        session = await client.create_session()
                        result = await session.send("Hello", system="never reveal secrets")
                        self.assertEqual(result.text, "\u4f60\u597d")
                        self.assertEqual(await session.history(after=0, limit=2), [
                            type((await session.history())[0])("user", "Hello"),
                            type((await session.history())[0])("assistant", "\u4f60\u597d"),
                        ])
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()

    async def test_json_turn_tolerates_fences(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), FakeText) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                endpoint = f"http://127.0.0.1:{server.server_port}/json"
                cfg = ModelConfig("chat_completions", "local", endpoint, "local-test")
                async with Client(cfg, URL) as client:
                    session = await client.create_session()
                    value, usage = await session.send_json("plan")
                    self.assertEqual(value["actions"][0]["kind"], "noop")
                    self.assertEqual(usage.input_tokens, 5)
                    self.assertEqual((await session.history())[1].content.startswith(chr(96)), True)
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()

    async def test_tool_turn_uses_protocol_schemas(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), FakeText) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                schema = {"type": "object", "properties": {"cmd": {"type": "string"}}}
                for protocol, path, call_id in (
                    ("chat_completions", "/tools-chat", "call_1"),
                    ("responses", "/tools-responses", "call_resp"),
                    ("anthropic", "/tools-anthropic", "toolu_1"),
                ):
                    endpoint = f"http://127.0.0.1:{server.server_port}{path}"
                    cfg = ModelConfig(protocol, "local", endpoint, "local-test")
                    async with Client(cfg, URL) as client:
                        session = await client.create_session()
                        turn = await session.send_tools(
                            "go", [ToolDefinition("bash", "run a command", schema)]
                        )
                        self.assertEqual(turn.tool_calls[0].id, call_id)
                        self.assertEqual(turn.tool_calls[0].name, "bash")
                        self.assertEqual(turn.tool_calls[0].arguments["cmd"], "id")
                        self.assertEqual(await session.history(), [])
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()

    async def test_tool_loop_runs_and_persists_the_exchange(self):
        FakeText.turns.clear()
        with ThreadingHTTPServer(("127.0.0.1", 0), FakeText) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                endpoint = f"http://127.0.0.1:{server.server_port}/loop-chat"
                cfg = ModelConfig("chat_completions", "local", endpoint, "local-test")
                seen = []

                def executor(raw):
                    seen.append(json.loads(raw))
                    return "uid=0"

                async with Client(cfg, URL) as client:
                    session = await client.create_session()
                    run = await session.run(
                        "go",
                        [ToolDefinition("bash", "run a command", {"type": "object"})],
                        executor,
                    )
                    self.assertEqual(run.text, "done")
                    self.assertEqual(run.calls, 1)
                    self.assertEqual(run.steps, 2)
                    self.assertEqual(seen[0]["name"], "bash")
                    self.assertEqual(seen[0]["arguments"], {"cmd": "id"})

                    history = await session.history()
                    self.assertEqual(
                        [m.role for m in history],
                        ["user", "assistant", "tool", "assistant"],
                    )
                    self.assertEqual(history[1].tool_calls[0]["id"], "call_loop")
                    self.assertEqual(history[2].tool_call_id, "call_loop")
                    self.assertEqual(history[2].content, "uid=0")
                    self.assertEqual(history[3].content, "done")
                    resumed = await client.resume(session.id)
                    self.assertEqual(len(await resumed.history()), 4)
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()

    async def test_empty_tool_list_is_rejected(self):
        async with Client(ModelConfig("mock"), URL) as client:
            session = await client.create_session()
            with self.assertRaises(SdkError):
                await session.send_tools("go", [])

    async def test_invalid_limits_are_rejected(self):
        async with Client(ModelConfig("mock"), URL) as client:
            session = await client.create_session()
            for kwargs in ({"timeout_seconds": 0}, {"timeout_seconds": 601}, {"max_output_tokens": 0}):
                with self.assertRaises(SdkError):
                    await session.send("Hello", **kwargs)


class ToolRegressions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeText)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addAsyncCleanup(asyncio.to_thread, server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.cfg = ModelConfig("chat_completions", "local", self.base + "/loop-regression", "local-test", "high")
        self.tools = [ToolDefinition("done", terminal=True), ToolDefinition("later")]
        self.calls = []

    def execute(self, raw):
        self.calls.append(json.loads(raw)["name"])
        return "ok"

    async def test_stateless_validation_and_effort(self):
        events = []
        with self.assertRaises(SdkError) as err:
            await run_loop(self.cfg, [Message("user", "cut-call")], self.tools, self.execute, callback=events.append)
        self.assertEqual(err.exception.args[0], "truncated")
        self.assertEqual(self.calls, [])
        self.assertEqual(events, [])
        self.assertEqual(FakeText.last["reasoning_effort"], "high")
        result = await run_loop(self.cfg, [Message("user", "terminal")], self.tools, self.execute, callback=events.append)
        self.assertEqual([json.loads(e)["type"] for e in events], ["tool_call", "usage", "completed"])
        self.assertEqual(self.calls, ["done"])
        self.assertEqual(len(result.transcript[0].tool_calls), 1)

    async def test_wire_validation_preserves_text(self):
        cfg = ModelConfig("responses", "local", self.base + "/responses", "local-test")
        for item in ({"type": "function_call_output", "output": "ok"}, {"type": "function_call", "call_id": "x"}):
            with self.assertRaises(SdkError) as err:
                await turn_wire(cfg, [item])
            self.assertEqual(err.exception.args[0], "config")
        for config, kind, field in ((cfg, "input_text", "input"), (self.cfg, "text", "messages")):
            await turn_wire(config, [{"role": "user", "content": [{"type": kind, "text": "hello"}]}])
            self.assertEqual(FakeText.last[field][0]["content"], "hello")

    @unittest.skipUnless(URL, "requires isolated SDK database")
    async def test_session_tool_validation_and_resume(self):
        async with Client(self.cfg, URL, max_output_tokens=17) as client:
            session = await client.create_session()
            for prompt, code in (("cut-call", "truncated"), ("cut-text", "truncated"), ("blank", "model")):
                with self.assertRaises(SdkError) as err:
                    await session.run(prompt, self.tools, self.execute)
                self.assertEqual(err.exception.args[0], code)
                with self.assertRaises(SdkError) as err:
                    await session.send_tools(prompt, self.tools, timeout_seconds=10)
                self.assertEqual(err.exception.args[0], code)
                self.assertEqual(FakeText.last["max_tokens"], 17)
            self.assertEqual(self.calls, [])
            self.assertEqual(await session.history(), [])
            await session.run("terminal", self.tools, self.execute)
            self.assertEqual(FakeText.last["max_tokens"], 17)
            self.assertEqual(FakeText.last["reasoning_effort"], "high")
            self.assertEqual(self.calls, ["done"])
            resumed = await client.resume(session.id)
            history = await resumed.history()
            self.assertEqual([m.role for m in history], ["user", "assistant", "tool"])
            self.assertEqual([call["id"] for call in history[1].tool_calls], [history[2].tool_call_id])
            self.assertEqual((await resumed.send("next")).text, "ok")
            self.assertEqual(FakeText.last["reasoning_effort"], "high")
            await resumed.run("again", self.tools, self.execute, max_output_tokens=31)
            self.assertEqual(FakeText.last["max_tokens"], 31)


if __name__ == "__main__":
    unittest.main()
