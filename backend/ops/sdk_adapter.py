"""Ops provider turn backed by the IPC SDK.

Only the model turn moves into the SDK; the runtime keeps its loop, its
``agent_events`` transcript, compaction and cancellation. The adapter is a drop-in
for :class:`ConversationAdapter` so the Ops composition root can pick it without
touching the Member or competition paths.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import threading
from collections.abc import Callable
from types import SimpleNamespace

import requests
from ipc_sdk import ModelConfig, SdkError, ToolDefinition, turn_wire

from backend.competition.conversation import (
    ConversationAdapter,
    ToolCall,
    Turn,
    TurnTruncated,
    normalize_usage,
)
from backend.members.adapters import (
    _anthropic_endpoint,
    _openai_endpoint,
    opencode_provider_headers,
)

_HTTP_STATUS = re.compile(r"model HTTP status (\d{3})")


def _accepts_headers(function) -> bool:
    """Whether this ipc_sdk build's ``turn_wire`` accepts per-request headers."""
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False
    return "headers" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _http_error(status: int) -> requests.HTTPError:
    """Shape an SDK HTTP failure like the requests error the runtime expects."""

    error = requests.HTTPError(f"model HTTP status {status}")
    error.response = SimpleNamespace(status_code=status, text="")
    return error


class SdkConversationAdapter(ConversationAdapter):
    """One provider turn through the SDK, same contract as the Python adapter."""

    emits_reasoning = True

    def endpoint(self) -> tuple[str, str]:
        if self.surface == "anthropic":
            return "anthropic", _anthropic_endpoint(self.config.base_url)
        if self.surface == "responses":
            return "responses", _openai_endpoint(self.config.base_url, "responses")
        return "chat_completions", _openai_endpoint(self.config.base_url, "chat/completions")

    def turn(
        self,
        messages: list[dict],
        system: str,
        tools: list[dict],
        emit: Callable[[str], None],
        cancel: threading.Event,
        emit_reasoning: Callable[[str], None] | None = None,
    ) -> Turn:
        if self.config.api_format == "mock":
            return super().turn(messages, system, tools, emit, cancel, emit_reasoning)
        protocol, endpoint = self.endpoint()
        # The OpenCode gateway requires a stable per-conversation session id
        # and a client user agent; without x-opencode-session it returns 400
        # (MissingSessionID).  The plain ConversationAdapter already sends
        # these; the SDK path must do the same.
        headers = opencode_provider_headers(
            self.config.base_url,
            getattr(self, "_provider_session", "") or "ipc-session",
        )
        _effort = getattr(self.config, "reasoning_effort", None)
        if _effort not in {"low", "medium", "high", "xhigh", "max"}:
            _effort = None
        if "reasoning_effort" in getattr(ModelConfig, "__dataclass_fields__", {}):
            config = ModelConfig(protocol, self.config.model, endpoint, self.config.api_key, _effort)
        else:  # older ipc_sdk build without reasoning-effort support
            config = ModelConfig(protocol, self.config.model, endpoint, self.config.api_key)
        definitions = [
            ToolDefinition(
                name=tool["name"],
                description=tool.get("description", ""),
                parameters=tool.get("parameters")
                or {"type": "object", "properties": {}},
            )
            for tool in tools
        ]
        first_response = self.on_first_response
        first_content = self.on_first_content

        def on_event(raw: str) -> None:
            if cancel.is_set():
                raise InterruptedError("session cancelled")
            event = json.loads(raw)
            if event["type"] == "delta" and event.get("value"):
                if first_response is not None:
                    first_response()
                if first_content is not None:
                    first_content()
                emit(event["value"])
            elif event["type"] == "reasoning" and emit_reasoning is not None:
                if first_response is not None:
                    first_response()
                emit_reasoning(event["value"])

        wire_kwargs: dict[str, object] = {
            "system": system or None,
            "callback": on_event,
            "max_output_tokens": self.max_output_tokens,
        }
        # Older ipc_sdk builds predate per-request headers; keep the call
        # compatible so those hosts can still run the SDK path.
        if headers and _accepts_headers(turn_wire):
            wire_kwargs["headers"] = headers
        try:
            result = asyncio.run(
                turn_wire(config, list(messages), definitions, **wire_kwargs)
            )
        except SdkError as exc:
            code = exc.args[0] if exc.args else ""
            if code == "cancelled":
                raise InterruptedError("session cancelled") from None
            match = _HTTP_STATUS.search(str(exc))
            if match:
                raise _http_error(int(match.group(1))) from None
            raise
        if cancel.is_set():
            raise InterruptedError("session cancelled")

        usage = normalize_usage(
            {
                "input_tokens": result.usage.input_tokens,
                "output_tokens": result.usage.output_tokens,
            }
        )
        turn = Turn(
            messages=list(result.messages),
            tools=[ToolCall(call.id, call.name, dict(call.arguments)) for call in result.tool_calls],
            text=result.text,
            usage=usage,
        )
        if result.truncated:
            raise TurnTruncated(turn, "output limit")
        return turn
