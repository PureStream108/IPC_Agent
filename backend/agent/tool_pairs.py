"""Protocol-aware helpers for tool call/result items in a wire transcript.

The runtime stores provider turn messages in their wire shape: Chat Completions
uses assistant.tool_calls / role=tool, the Responses API uses top-level
function_call / function_call_output items, and Anthropic uses tool_use /
tool_result content blocks.  Keep the pairing rules here so transcript repair
and compaction cannot drift apart by protocol.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class WireToolCall:
    """A tool call declared inside one provider wire message."""

    id: str
    name: str = ""


def _identifier(value: Any) -> str:
    return str(value or "").strip()


def declared_calls(message: dict[str, Any]) -> list[WireToolCall]:
    """Return the tool calls declared by one wire message, in declaration order."""

    if not isinstance(message, dict):
        return []
    calls: list[WireToolCall] = []
    if message.get("role") == "assistant":
        raw_calls = message.get("tool_calls")
        if isinstance(raw_calls, list):
            for raw in raw_calls:
                if not isinstance(raw, dict):
                    continue
                call_id = _identifier(raw.get("id"))
                if not call_id:
                    continue
                function = raw.get("function")
                name = function.get("name") if isinstance(function, dict) else raw.get("name")
                calls.append(WireToolCall(call_id, str(name or "")))
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                call_id = _identifier(block.get("id"))
                if call_id:
                    calls.append(WireToolCall(call_id, str(block.get("name") or "")))
    # The Responses API puts function_call items at the top level (no role).
    if message.get("type") == "function_call":
        call_id = _identifier(message.get("call_id")) or _identifier(message.get("id"))
        if call_id:
            calls.append(WireToolCall(call_id, str(message.get("name") or "")))
    seen: set[str] = set()
    unique: list[WireToolCall] = []
    for call in calls:
        if call.id not in seen:
            seen.add(call.id)
            unique.append(call)
    return unique


def result_call_ids(message: dict[str, Any]) -> list[str]:
    """Return call ids answered by one tool-result message across all protocols."""

    if not isinstance(message, dict):
        return []
    ids: list[str] = []
    if message.get("role") == "tool":
        call_id = _identifier(message.get("tool_call_id"))
        if call_id:
            ids.append(call_id)
    if message.get("type") == "function_call_output":
        call_id = _identifier(message.get("call_id"))
        if call_id:
            ids.append(call_id)
    content = message.get("content")
    if message.get("role") == "user" and isinstance(content, list):
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            call_id = _identifier(block.get("tool_use_id"))
            if call_id:
                ids.append(call_id)
    seen: set[str] = set()
    unique: list[str] = []
    for call_id in ids:
        if call_id not in seen:
            seen.add(call_id)
            unique.append(call_id)
    return unique


def is_tool_result(message: dict[str, Any]) -> bool:
    """Whether a wire message is a tool result, even if it has no usable id."""

    if not isinstance(message, dict):
        return False
    if result_call_ids(message):
        return True
    if message.get("role") == "tool" or message.get("type") == "function_call_output":
        return True
    content = message.get("content")
    return bool(
        message.get("role") == "user"
        and isinstance(content, list)
        and any(isinstance(block, dict) and block.get("type") == "tool_result" for block in content)
    )
