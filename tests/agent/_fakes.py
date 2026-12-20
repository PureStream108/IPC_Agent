"""Shared in-memory doubles for the runtime test modules."""

from __future__ import annotations

import asyncio

from backend.agent.runtime import AgentRuntime
from backend.agent.session import SessionConflict


class MemoryWriter:
    """Append-only transcript with the same idempotency rule as the store."""

    def __init__(self, session_id: str = "s1", epoch: int = 1) -> None:
        self._session_id = session_id
        self.epoch = epoch
        self.items: list[dict] = []
        self.checkpoints: list[dict] = []
        self.usage: list[tuple] = []
        self.calibrations: list[float] = []

    @property
    def session_id(self) -> str:
        return self._session_id

    def append(self, event_key, kind, payload):
        existing = next((item for item in self.items if item["event_key"] == event_key), None)
        if existing:
            if existing["kind"] != kind or existing["payload"] != payload:
                raise SessionConflict("event key reused with different content")
            return existing
        item = {
            "session_id": self._session_id,
            "sequence": len(self.items) + 1,
            "event_key": event_key,
            "kind": kind,
            "payload": payload,
        }
        self.items.append(item)
        return item

    def events(self, after=0, limit=500):
        return [item for item in self.items if item["sequence"] > after][:limit]

    def save_checkpoint(self, checkpoint):
        self.checkpoints.append(checkpoint)

    def record_usage(self, turn, status, usage=None):
        self.usage.append((turn, status, usage))

    def save_calibration(self, calibration):
        self.calibrations.append(calibration)

    def record_compaction(self, summary, *, token_estimate=None):
        pass


class Adapter:
    def __init__(self, turns):
        self.turns = list(turns)
        self.seen: list[list[dict]] = []

    def turn(self, messages, system, tools, emit, cancel):
        self.seen.append(list(messages))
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


def runtime(writer, adapter, executor=None, **kwargs):
    return AgentRuntime(
        writer, adapter, executor or Executor(), system="solve", tools=[], **kwargs
    )
