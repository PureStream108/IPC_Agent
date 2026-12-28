"""Public text SDK. Install the matching native wheel first."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Self

from . import _native
from ._native import SdkError, estimate_text_tokens, parse_json_object

__all__ = [
    "Client", "LoopResult", "Message", "ModelConfig", "SdkError", "Session", "TextEvent",
    "TextResult", "ToolCall", "ToolDefinition", "ToolRun", "Turn", "Usage",
    "estimate_text_tokens", "parse_json_object", "run_loop", "turn_wire",
]


@dataclass(frozen=True)
class ModelConfig:
    protocol: str
    model: str = ""
    endpoint: str = ""
    api_key: str = field(default="", repr=False)
    reasoning_effort: str | None = None

    @classmethod
    def from_env(cls) -> Self:
        return cls(
            *(os.getenv(f"IPC_SDK_{k}", "") for k in ("PROTOCOL", "MODEL", "ENDPOINT", "API_KEY")),
            reasoning_effort=os.getenv("IPC_SDK_REASONING_EFFORT") or None,
        )


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Any = None


@dataclass(frozen=True)
class ToolDefinition:
    """One tool the model may call. parameters is a JSON Schema object.

    parallel_safe lets adjacent calls share a group; terminal stops the loop
    after the group that ran it.
    """

    name: str
    description: str = ""
    parameters: Any = field(default_factory=lambda: {"type": "object", "properties": {}})
    parallel_safe: bool = False
    terminal: bool = False


@dataclass(frozen=True)
class ToolRun:
    """Result of a complete tool loop."""

    text: str
    usage: Usage
    steps: int
    calls: int


@dataclass(frozen=True)
class Turn:
    """One provider turn: text, the calls to run, and usage."""

    text: str
    tool_calls: tuple[ToolCall, ...]
    usage: Usage


@dataclass(frozen=True)
class Message:
    """One transcript entry. Text-only messages keep the two-field shape."""

    role: str
    content: str
    tool_calls: tuple[ToolCall, ...] | Sequence[dict[str, Any]] = ()
    tool_call_id: str | None = None


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None
    output_tokens: int | None


@dataclass(frozen=True)
class TextResult:
    text: str
    usage: Usage


@dataclass(frozen=True)
class TextEvent:
    type: str
    value: str | Usage | None = None


@dataclass(frozen=True)
class WireTurn:
    """One turn expressed in provider wire format."""

    text: str
    usage: Usage
    tool_calls: tuple[ToolCall, ...]
    truncated: bool
    messages: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class LoopResult:
    """Outcome of a loop that the caller stores itself."""

    text: str
    usage: Usage
    steps: int
    calls: int
    transcript: tuple[Message, ...]


def _message_payload(message: Message | dict[str, Any]) -> dict[str, Any]:
    if isinstance(message, dict):
        return message
    payload: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_calls:
        calls = []
        for call in message.tool_calls:
            if isinstance(call, dict):
                calls.append(call)
            else:
                calls.append(
                    {"id": call.id, "name": call.name, "arguments": call.arguments}
                )
        payload["tool_calls"] = calls
    if message.tool_call_id:
        payload["tool_call_id"] = message.tool_call_id
    return payload


def _tool_payload(definition: ToolDefinition) -> dict[str, Any]:
    return {
        "name": definition.name,
        "description": definition.description,
        "parameters": definition.parameters,
        "parallel_safe": definition.parallel_safe,
        "terminal": definition.terminal,
    }


async def turn_wire(
    config: ModelConfig,
    messages: Sequence[dict[str, Any]],
    tools: Sequence[ToolDefinition | dict[str, Any]] = (),
    *,
    system: str | None = None,
    callback: Any = None,
    timeout_seconds: int | None = None,
    max_output_tokens: int | None = None,
    headers: dict[str, str] | None = None,
) -> WireTurn:
    """Run one turn over a wire-format transcript.

    The host passes the provider messages it already stores and gets back the
    assistant wire messages to append, so an existing event log keeps working.
    """
    payload = [item if isinstance(item, dict) else _tool_payload(item) for item in tools]
    raw = await _native.turn_wire(
        config.protocol,
        config.model,
        config.endpoint,
        config.api_key,
        json.dumps(list(messages)),
        json.dumps(payload),
        system,
        callback,
        timeout_seconds,
        max_output_tokens,
        json.dumps(headers) if headers else None,
        config.reasoning_effort,
    )
    data = json.loads(raw)
    calls = tuple(ToolCall(call["id"], call["name"], call["arguments"]) for call in data["tool_calls"])
    return WireTurn(
        data["text"],
        Usage(**data["usage"]),
        calls,
        data["truncated"],
        tuple(data["messages"]),
    )


async def run_loop(
    config: ModelConfig,
    messages: Sequence[Message | dict[str, Any]],
    tools: Sequence[ToolDefinition | dict[str, Any]],
    executor: Any,
    *,
    callback: Any = None,
    max_steps: int = 16,
    max_parallel_tools: int = 4,
    repeated_batch_limit: int = 8,
    timeout_seconds: int | None = None,
    max_output_tokens: int | None = None,
) -> LoopResult:
    """Run the tool loop over a caller-owned transcript.

    No session store is touched: the embedding application persists the returned
    transcript in its own log. `executor` is a sync callable taking the call as
    JSON text; `callback` receives event JSON (`delta`, `tool_call`, `usage`, `completed`) on the SDK
    worker thread.
    """
    payload = [item if isinstance(item, dict) else _tool_payload(item) for item in tools]
    if not payload:
        raise SdkError("config", "at least one tool definition is required")
    raw = await _native.run_loop(
        config.protocol,
        config.model,
        config.endpoint,
        config.api_key,
        json.dumps([_message_payload(item) for item in messages]),
        json.dumps(payload),
        executor,
        callback,
        max_steps,
        max_parallel_tools,
        repeated_batch_limit,
        timeout_seconds,
        max_output_tokens,
        config.reasoning_effort,
    )
    data = json.loads(raw)
    return LoopResult(
        data["text"],
        Usage(**data["usage"]),
        data["steps"],
        data["calls"],
        tuple(Message(**row) for row in data["transcript"]),
    )


class Session:
    def __init__(self, handle: _native.PySession) -> None:
        self._handle = handle

    @property
    def id(self) -> str:
        return self._handle.id

    async def send(
        self,
        text: str,
        *,
        timeout_seconds: int | None = None,
        max_output_tokens: int | None = None,
        system: str | None = None,
    ) -> TextResult:
        data = json.loads(
            await self._handle.send(text, None, timeout_seconds, max_output_tokens, system)
        )
        return TextResult(data["text"], Usage(**data["usage"]))

    async def send_json(
        self,
        text: str,
        *,
        timeout_seconds: int | None = None,
        max_output_tokens: int | None = None,
        system: str | None = None,
    ) -> tuple[Any, Usage]:
        data = json.loads(
            await self._handle.send_json(text, timeout_seconds, max_output_tokens, system)
        )
        return data["json"], Usage(**data["usage"])

    async def send_tools(
        self,
        text: str,
        tools: Sequence[ToolDefinition | dict[str, Any]],
        *,
        timeout_seconds: int | None = None,
        max_output_tokens: int | None = None,
        system: str | None = None,
    ) -> Turn:
        payload = [
            item if isinstance(item, dict) else _tool_payload(item) for item in tools
        ]
        if not payload:
            raise SdkError("config", "at least one tool definition is required")
        raw = await self._handle.send_tools(
            text,
            json.dumps(payload),
            timeout_seconds,
            max_output_tokens,
            system,
        )
        data = json.loads(raw)
        calls = tuple(ToolCall(call["id"], call["name"], call["arguments"]) for call in data["tool_calls"])
        return Turn(data["text"], calls, Usage(**data["usage"]))

    async def run(
        self,
        text: str,
        tools: Sequence[ToolDefinition | dict[str, Any]],
        executor: Any,
        *,
        max_steps: int = 16,
        max_parallel_tools: int = 4,
        repeated_batch_limit: int = 8,
        timeout_seconds: int | None = None,
        max_output_tokens: int | None = None,
        system: str | None = None,
    ) -> ToolRun:
        """Drive the tool loop. executor is a sync callable taking the call as
        JSON text and returning the result text; raising aborts the run."""
        payload = [
            item if isinstance(item, dict) else _tool_payload(item) for item in tools
        ]
        if not payload:
            raise SdkError("config", "at least one tool definition is required")
        raw = await self._handle.run_tools(
            text,
            json.dumps(payload),
            executor,
            max_steps,
            max_parallel_tools,
            repeated_batch_limit,
            timeout_seconds,
            max_output_tokens,
            system,
        )
        data = json.loads(raw)
        return ToolRun(data["text"], Usage(**data["usage"]), data["steps"], data["calls"])

    async def history(self, after: int = 0, limit: int = 50) -> list[Message]:
        rows = json.loads(await self._handle.history(after, limit))
        return [Message(**row) for row in rows]

    async def stream(
        self,
        text: str,
        *,
        timeout_seconds: int | None = None,
        max_output_tokens: int | None = None,
        system: str | None = None,
    ) -> AsyncIterator[TextEvent]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[str | None] = asyncio.Queue()

        def emit(raw: str) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, raw)

        future = self._handle.send(text, emit, timeout_seconds, max_output_tokens, system)
        future.add_done_callback(lambda _: queue.put_nowait(None))
        try:
            while (raw := await queue.get()) is not None:
                data = json.loads(raw)
                if data["type"] == "usage":
                    data["value"] = Usage(**data["value"])
                yield TextEvent(**data)
            await future
        finally:
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()


class Client:
    def __init__(
        self,
        config: ModelConfig,
        database_url: str | None = None,
        *,
        limit: int = 8192,
        timeout_seconds: int | None = None,
        max_output_tokens: int | None = None,
    ) -> None:
        self._config = config
        self._url = database_url or os.getenv("IPC_SDK_DATABASE_URL", "")
        self._limit = limit
        self._timeout = timeout_seconds
        self._ceiling = max_output_tokens
        self._handle: _native.PyClient | None = None

    async def __aenter__(self) -> Self:
        if not self._url or self._limit <= 0 or self._handle is not None:
            raise SdkError("config", "invalid client settings or already connected")
        cfg = self._config
        self._handle = await _native.connect(
            self._url,
            cfg.protocol,
            cfg.model,
            cfg.endpoint,
            cfg.api_key,
            self._limit,
            self._timeout,
            self._ceiling,
            cfg.reasoning_effort,
        )
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._handle is not None:
            handle, self._handle = self._handle, None
            await handle.close()

    async def _session(self, session_id: str | None) -> Session:
        if self._handle is None:
            raise SdkError("config", "use Client inside async with")
        return Session(await self._handle.session(session_id))

    async def shadow_work_item(self, item: dict[str, Any]) -> None:
        """Mirror one application work item; the application stays the writer."""
        if self._handle is None:
            raise SdkError("config", "use Client inside async with")
        await self._handle.shadow_work_item(json.dumps(item))

    async def shadow_observation(
        self, scope_id: str, observation_id: str, kind: str, payload: Any
    ) -> None:
        if self._handle is None:
            raise SdkError("config", "use Client inside async with")
        await self._handle.shadow_observation(
            scope_id, observation_id, kind, json.dumps(payload)
        )

    async def shadow_judgment(
        self, scope_id: str, item_key: str, verdict: str, reason: str = ""
    ) -> None:
        if self._handle is None:
            raise SdkError("config", "use Client inside async with")
        await self._handle.shadow_judgment(scope_id, item_key, verdict, reason)

    async def plan_tick(
        self, scope_id: str, active: int, capacity: int
    ) -> dict[str, Any]:
        """What a dispatch tick would start, defer and skip for this scope."""
        if self._handle is None:
            raise SdkError("config", "use Client inside async with")
        return json.loads(await self._handle.plan_tick(scope_id, active, capacity))

    async def work_items(self, scope_id: str) -> list[dict[str, Any]]:
        if self._handle is None:
            raise SdkError("config", "use Client inside async with")
        return json.loads(await self._handle.work_items(scope_id))

    async def create_session(self) -> Session:
        return await self._session(None)

    async def resume(self, session_id: str) -> Session:
        return await self._session(session_id)
