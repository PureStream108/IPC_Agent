from __future__ import annotations

import json
import re
import time


from backend.core.validation import InputValidationError
from backend.foundation import store as foundation_store
from backend.members.execution.support import (
    MEMBER_RESTORE_BUDGET,
    _recovery_logger,
)
from backend.sandbox.output import clip


class MemberProgressMixin:
    """Work leases, checkpoint restore and throttled progress persistence.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _claim(self, project_id, intent_id) -> bool:
        if getattr(self.deps, "worker_slot", None) is not None:
            # The worker loop owns the turn and its Foundation lease is optional.
            return True
        if self.deps.lease_owner is None:
            self.deps.lease_owner = self.name
        with self.deps.db.connect() as conn:
            token = foundation_store.adopt_work(
                conn,
                project_id,
                intent_id,
                self.name,
                lease_owner=self.deps.lease_owner,
            ) or foundation_store.claim_work(
                conn,
                project_id,
                intent_id,
                self.name,
                lease_owner=self.deps.lease_owner,
                timeout=int(getattr(self.deps.runtime, "intent_timeout", 30) or 30),
            )
        if token:
            self.deps.lease_token = token
            return True
        return False

    def _heartbeat(self, project_id, intent_id) -> bool:
        """Renew the work lease and report whether this worker is still fenced in."""

        if getattr(self.deps, "worker_slot", None) is not None and self.deps.worker_service is not None:
            return bool(self.deps.worker_service.heartbeat_work(project_id, int(self.deps.worker_slot), int(self.deps.worker_generation)))
        with self.deps.db.connect() as conn:
            renewed = foundation_store.heartbeat_work(
                conn,
                project_id,
                intent_id,
                lease_owner=self.deps.lease_owner or self.name,
                lease_token=self.deps.lease_token or "",
                timeout=int(getattr(self.deps.runtime, "intent_timeout", 30) or 30),
            )
        return bool(renewed)

    def _release(self, project_id, intent_id):
        if getattr(self.deps, "worker_slot", None) is not None:
            # A worker may carry its Foundation lease into its next turn.
            return
        with self.deps.db.connect() as conn:
            foundation_store.release_work(
                conn,
                project_id,
                intent_id,
                lease_owner=self.deps.lease_owner or self.name,
                lease_token=self.deps.lease_token or "",
            )
        self.deps.lease_token = None

    def _restore_progress(self, project_id: str, intent_id: str) -> None:
        """Load the checkpointed observations and plan-ledger watermark."""
        if getattr(self.deps, "worker_slot", None) is not None:
            self._progress_path = None
            self._progress_project_id = project_id
            self._progress_intent_id = intent_id
            self._progress_save_error_reported = False
            self._progress_pending = False
            self.observations = []
            self._plans_injected_seq = 0
            self._plans_injected_version = ()
            return
        safe_intent = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(intent_id)).strip("._") or "intent"
        self._progress_path = f".ipc/progress/{safe_intent}.json"
        self._progress_project_id = project_id
        self._progress_intent_id = intent_id
        self._progress_save_error_reported = False
        self.observations = []
        self._plans_injected_seq = 0
        self._plans_injected_version = ()
        try:
            raw = self.deps.sandbox.read_file(self._progress_path)
            parsed = json.loads(raw) if raw else None
            if parsed is None:
                observations: object = []
            elif isinstance(parsed, dict):
                observations = parsed.get("observations") or []
                self._plans_injected_seq = int(parsed.get("plans_injected_seq") or 0)
                self._plans_injected_version = tuple(
                    tuple(v) for v in parsed.get("plans_injected_version") or []
                )
            else:
                raise InputValidationError(
                    "progress checkpoint must be a JSON object"
                )
            if not isinstance(observations, list):
                raise InputValidationError(
                    "progress checkpoint observations must be a JSON array"
                )
            self.observations = [
                clip(
                    str(item),
                    MEMBER_RESTORE_BUDGET,
                    hint="re-read the original source for the full observation",
                )
                for item in observations
                if str(item).strip()
            ][-8:]
        except Exception as exc:
            _recovery_logger.debug('Error handled in _restore_progress', exc_info=True)
            self.deps.logger.project(
                "member_progress_restore_failed",
                project_id,
                member=self.name,
                intent=intent_id,
                error=f"{type(exc).__name__}: {exc}",
            )
            self.observations = []
            return
        if self.observations:
            self.deps.logger.project(
                "member_progress_restored",
                project_id,
                member=self.name,
                intent=intent_id,
                observations=len(self.observations),
            )

    def _persist_progress(self) -> None:
        if self._progress_path is None:
            return
        try:
            self.deps.sandbox.write_file(
                self._progress_path,
                json.dumps(
                    {
                        "observations": self.observations[-8:],
                        "plans_injected_seq": self._plans_injected_seq,
                        "plans_injected_version": self._plans_injected_version,
                    },
                    ensure_ascii=False,
                ),
            )
        except Exception as exc:
            _recovery_logger.debug('Error handled in _persist_progress', exc_info=True)
            if self._container_gone(exc):
                self._progress_save_error_reported = True
                self.deps.logger.project(
                    "member_progress_save_skipped",
                    self._progress_project_id or "system",
                    member=self.name,
                    level="debug",
                    reason="container_not_running",
                )
                return
            if self._progress_save_error_reported:
                return
            self._progress_save_error_reported = True
            self.deps.logger.project(
                "member_progress_save_failed",
                self._progress_project_id or "system",
                member=self.name,
                error=f"{type(exc).__name__}: {exc}",
            )

    def _flush_progress(self) -> None:
        """Write the coalesced checkpoint; called once when the task ends."""
        if not self._progress_pending:
            return
        self._progress_saved_at = time.monotonic()
        self._progress_pending = False
        self._persist_progress()
