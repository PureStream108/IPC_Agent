"""IPC boundary for ordinary text. Only read previously authorized legacy rows."""

from collections.abc import Iterable, Mapping
from typing import Any

from ipc_sdk import Client, Message, ModelConfig


def text_client() -> Client:
    return Client(ModelConfig.from_env())


def legacy_text(events: Iterable[Mapping[str, Any]]) -> tuple[Message, ...]:
    """No database handle or write API. Do not expose other event payloads."""
    result = []
    for row in events:
        if row.get("kind") not in ("provider_messages", "user_message"):
            continue
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        messages = payload.get("messages")
        if not isinstance(messages, list):
            messages = [payload] if row["kind"] == "user_message" else []
        for item in messages:
            if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
                continue
            if isinstance(item.get("content"), str) and not item.get("tool_calls"):
                result.append(Message(item["role"], item["content"]))
    return tuple(result)
