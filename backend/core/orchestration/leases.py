from __future__ import annotations

from psycopg.errors import UndefinedColumn, UndefinedTable

from backend.projects import store as project_store
from backend.core.engine_lease import claim_engine_lease, release_engine_lease
from backend.core.orchestration.support import (
    _recovery_logger,
)


class OrchestrationLeasesMixin:
    """Project engine leases and fenced intent heartbeats.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _engine_context(self, project_id: str) -> tuple[str, str] | None:
        """Select the scheduler identity that may own a Project."""
        return "solo", self._engine_owner

    def _claim_project_engine_lease(self, project_id: str) -> bool:
        context = self._engine_context(project_id)
        if context is None:
            return False
        kind, owner = context
        try:
            lease = claim_engine_lease(
                self.state.db, project_id, kind, owner,
                seconds=max(30, self.state.config.runtime.interval * 6),
            )
        except (UndefinedColumn, UndefinedTable):
            return True
        if lease is None:
            self._throttled_log(
                "engine_lease_conflict", project_id, project_id,
                requested_kind=kind, requested_owner=owner,
            )
            return False
        with self._lock:
            if not hasattr(self, "_engine_leases"):
                self._engine_leases = {}
            self._engine_leases[project_id] = (
                kind, owner, int(lease["engine_epoch"])
            )
        return True

    def _release_project_engine_lease(self, project_id: str) -> None:
        with self._lock:
            context = getattr(self, "_engine_leases", {}).pop(project_id, None)
        if context is None:
            return
        try:
            release_engine_lease(
                self.state.db, project_id, context[0], context[1], epoch=context[2]
            )
        except Exception:
            _recovery_logger.debug('Error handled in _release_project_engine_lease', exc_info=True)
            return

    def _ensure_project_lease(self, project_id: str) -> bool:
        with self._lease_lock:
            return self._ensure_project_lease_locked(project_id)

    def _ensure_project_lease_locked(self, project_id: str) -> bool:
        if not self._claim_project_engine_lease(project_id):
            with self._lock:
                had_project_lease = project_id in self._project_leases
            if had_project_lease:
                self._release_project_lease(project_id)
            return False
        with self._lock:
            token = self._project_leases.get(project_id)
        with self.state.db.connect() as connection:
            renewed = project_store.claim_project_lease(
                connection,
                project_id,
                self.state.instance_id,
                token=token,
                timeout=max(60, self.state.config.runtime.interval * 6),
            )
        if renewed is None:
            with self._lock:
                self._project_leases.pop(project_id, None)
            self._release_project_engine_lease(project_id)
            return False
        with self._lock:
            self._project_leases[project_id] = renewed
        return True

    def _heartbeat_project_leases(self) -> None:
        with self._lease_lock:
            with self._lock:
                project_ids = list(self._project_leases)
            for project_id in project_ids:
                with self._lock:
                    starting = project_id in self._startup_project_ids
                if not starting:
                    status = self.lifecycle.status(project_id)
                    if status not in ("created", "running", "flag_found"):
                        self._release_project_lease(project_id)
                        continue
                if not self._ensure_project_lease(project_id):
                    self._fence_project_after_lease_loss(project_id)
                    self.state.logger.project(
                        "project_lease_lost", project_id, instance=self.state.instance_id
                    )

    def _release_project_lease(self, project_id: str) -> None:
        with self._lease_lock:
            self._release_project_lease_locked(project_id)

    def _release_project_lease_locked(self, project_id: str) -> None:
        with self._lock:
            token = self._project_leases.pop(project_id, None)
        if token is None:
            self._release_project_engine_lease(project_id)
            return
        with self.state.db.connect() as connection:
            project_store.release_project_lease(
                connection, project_id, self.state.instance_id, token
            )
        self._release_project_engine_lease(project_id)

    def _fence_project_after_lease_loss(self, project_id: str) -> None:
        self._remove_queued_project(project_id)
        with self._lock:
            members = list(self._members.get(project_id, {}).values())
        for member in members:
            member.stop()
        self._release_owned_work_leases(project_id)
        self.resources.release_project(project_id)
        self.projects.teardown(project_id)

    def _release_owned_work_leases(self, project_id: str) -> None:
        owner_prefix = f"{self.state.instance_id}:%"
        with self.state.db.connect() as connection:
            connection.execute(
                "UPDATE foundation_work SET status = 'open', member = NULL, lease_owner = NULL, "
                "lease_token = NULL, lease_expires_at = NULL, updated_at = now() "
                "WHERE project_id = %s AND status = 'claimed' AND lease_owner LIKE %s",
                (project_id, owner_prefix),
            )
