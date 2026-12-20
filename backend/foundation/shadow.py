"""Mirror foundation dispatch facts into the SDK shadow ledger.

The application stays the only writer of record: these writes are best effort,
never read by the application, and a failure only logs at debug level. They exist
so the two projections can be compared before the SDK takes dispatch over.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from typing import Any

_logger = logging.getLogger(__name__)

_state: dict[str, Any] = {"probed": False, "ledger": None}
_lock = threading.Lock()


class ShadowLedger:
    """Serialise shadow writes onto one background event loop."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._client: Any = None
        self.failed = False

    def start(self) -> bool:
        try:
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(
                target=self._loop.run_forever, name="sdk-shadow", daemon=True
            )
            self._thread.start()
            self._client = asyncio.run_coroutine_threadsafe(
                self._connect(), self._loop
            ).result(15)
        except Exception:  # noqa: BLE001 - shadowing must never break the caller
            _logger.debug("shadow ledger disabled", exc_info=True)
            self.failed = True
            self.close()
            return False
        return self._client is not None

    async def _connect(self):
        from ipc_sdk import Client, ModelConfig

        client = Client(ModelConfig("mock"), self._dsn)
        return await client.__aenter__()

    def close(self) -> None:
        loop, self._loop = self._loop, None
        self._client = None
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)

    def _submit(self, factory) -> None:
        if self._loop is None or self._client is None:
            return
        try:
            future = asyncio.run_coroutine_threadsafe(factory(self._client), self._loop)
        except Exception:  # noqa: BLE001
            _logger.debug("shadow submit failed", exc_info=True)
            return
        future.add_done_callback(_report)

    def mirror_work(self, scope_id: str, items: list[dict[str, Any]]) -> None:
        for item in items:
            self._submit(lambda client, item=item: client.shadow_work_item(item))

    def mirror_observation(
        self, scope_id: str, observation_id: str, kind: str, payload: dict[str, Any]
    ) -> None:
        self._submit(
            lambda client: client.shadow_observation(
                scope_id, observation_id, kind, payload
            )
        )

    def mirror_judgment(
        self, scope_id: str, item_key: str, verdict: str, reason: str
    ) -> None:
        self._submit(
            lambda client: client.shadow_judgment(scope_id, item_key, verdict, reason)
        )


def _report(future) -> None:
    try:
        future.result()
    except Exception:  # noqa: BLE001 - a shadow write never surfaces to the caller
        _logger.debug("shadow write failed", exc_info=True)


def ledger() -> ShadowLedger | None:
    """Return the process-wide ledger, probing the SDK schema once."""

    if _state["probed"]:
        return _state["ledger"]
    with _lock:
        if _state["probed"]:
            return _state["ledger"]
        _state["probed"] = True
        dsn = (
            os.environ.get("IPC_SHADOW_DSN", "").strip()
            or os.environ.get("IPC_DATABASE_URL", "").strip()
            or os.environ.get("IPC_TEST_DATABASE_URL", "").strip()
        )
        candidate = ShadowLedger(dsn) if dsn else None
        if candidate is not None and candidate.start():
            _state["ledger"] = candidate
        else:
            _state["ledger"] = None
        return _state["ledger"]


def reset() -> None:
    """Drop the cached ledger (tests only)."""

    with _lock:
        current = _state["ledger"]
        _state["ledger"] = None
        _state["probed"] = False
    if current is not None:
        current.close()


def mirror_observation(
    scope_id: str, observation_id: str, kind: str, payload: dict[str, Any]
) -> None:
    current = ledger()
    if current is not None:
        current.mirror_observation(scope_id, observation_id, kind, payload)


def mirror_judgments(scope_id: str, judgments) -> None:
    current = ledger()
    if current is None:
        return
    for judgment in judgments:
        gaps = " ".join(str(gap) for gap in (judgment.gaps or []))
        current.mirror_judgment(scope_id, judgment.item_key, judgment.result, gaps)


def mirror(conn, project_id: str) -> None:
    """Project this project's work rows into the shadow table."""

    current = ledger()
    if current is None:
        return
    try:
        from backend.foundation import store

        rows = store.work_rows(conn, project_id)
    except Exception:  # noqa: BLE001
        _logger.debug("shadow read failed", exc_info=True)
        return
    current.mirror_work(
        project_id,
        [
            {
                "scope_id": project_id,
                "item_key": row.item_key,
                "status": row.status,
                "question": row.question or "",
                "delivery": json.dumps(row.delivery or {}, ensure_ascii=False),
                "member": row.member or "",
                "attempts": int(row.attempts or 0),
                "lease_owner": row.lease_owner,
                "lease_token": row.lease_token,
            }
            for row in rows
        ],
    )
