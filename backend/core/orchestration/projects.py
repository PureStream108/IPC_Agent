from __future__ import annotations

from contextlib import suppress

from backend.projects import store as project_store
from backend.core.lifecycle import LifecycleError
from backend.core.orchestration.support import (
    _recovery_logger,
)
from backend.sandbox.errors import SandboxStartupError


class ProjectLifecycleMixin:
    """Project startup, runtime status and resume transitions.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _category(self, project_id: str) -> str:
        with self.state.db.connect() as conn:
            row = project_store.get_project_row(conn, project_id)
            return row["category"] if row else "misc"

    def start_project_async(self, project_id: str) -> dict[str, str | None]:
        """Queue slow Docker/bootstrap work without blocking an HTTP or MCP call."""

        if self._stop.is_set():
            raise RuntimeError("orchestrator is shutting down")

        status = self.lifecycle.status(project_id)
        if status is None:
            raise ValueError(f"project not found: {project_id}")
        if status in ("flag_found", "solved", "completed"):
            return self.runtime_status(project_id)
        if self._startup_in_progress(project_id):
            return self.runtime_status(project_id)
        if status == "running":
            with self._lock:
                already_owned = project_id in self._project_leases
            if already_owned:
                self._submit_redispatch(project_id)
                return self.runtime_status(project_id)
            if not self._ensure_project_lease(project_id):
                return self.runtime_status(project_id)
            self._schedule_running_recovery(project_id)
            return self.runtime_status(project_id)
        if status == "parked":
            with self._lock:
                self._startup_project_ids.add(project_id)
            self._set_runtime_phase(project_id, "queued")
            try:
                future = self.startup_executor.submit(
                    self._run_project_startup,
                    project_id,
                    True,
                    self._park_epochs.get(project_id, 0),
                )
            except Exception as exc:
                with self._lock:
                    self._startup_project_ids.discard(project_id)
                self._mark_project_startup_failure(
                    project_id,
                    SandboxStartupError(
                        f"startup executor rejected project: {exc}",
                        operation="schedule project startup",
                    ),
                    event="project_start_schedule_failed",
                )
                raise
            with self._lock:
                self._startup_futures[project_id] = future
            self.wake()
            return self.runtime_status(project_id)
        if status not in ("created", "stopped"):
            return self.runtime_status(project_id)
        self._queue_project(project_id)
        self._set_runtime_phase(project_id, "queued")
        self._drain_pending_projects()
        self.wake()
        return self.runtime_status(project_id)

    def _submit_queued_startup(self, project_id: str, status: str) -> bool:
        """Reserve capacity and submit one queued project; caller has dequeued it."""
        with self._lock:
            if project_id in self._startup_project_ids:
                return False
            self._startup_project_ids.add(project_id)
        try:
            future = self.startup_executor.submit(
                self._run_project_startup,
                project_id,
                status in ("stopped", "parked"),
                self._park_epochs.get(project_id, 0),
            )
        except Exception as exc:
            with self._lock:
                self._startup_project_ids.discard(project_id)
            self._mark_project_startup_failure(
                project_id,
                SandboxStartupError(
                    f"startup executor rejected project: {exc}",
                    operation="schedule project startup",
                ),
                event="project_start_schedule_failed",
            )
            raise
        with self._lock:
            self._startup_futures[project_id] = future
        return True

    def _run_project_startup(
        self, project_id: str, resume: bool, park_epoch: int = 0,
    ) -> None:
        try:
            # A park (or stop) that landed after this future was submitted bumps
            # the epoch; resuming the project now would resurrect work the
            # scheduler already released.
            if self._park_epochs.get(project_id, 0) != park_epoch:
                return
            if self.lifecycle.status(project_id) == "running":
                self._recover_running_project(project_id)
            elif resume:
                self.resume_project(project_id)
            else:
                self.start_project(project_id)
        except Exception as exc:
            _recovery_logger.debug('Error handled in _run_project_startup', exc_info=True)
            self._mark_project_startup_failure(
                project_id,
                exc,
                event="project_background_start_failed",
            )
        finally:
            with self._lock:
                self._startup_project_ids.discard(project_id)
                self._startup_futures.pop(project_id, None)

    def _mark_project_startup_failure(
        self,
        project_id: str,
        error: BaseException,
        *,
        event: str,
    ) -> str:
        """Fence a failed startup without ever downgrading a discovered/verified flag."""

        infrastructure = isinstance(error, SandboxStartupError)
        target = "infra_error" if infrastructure else "failed"
        phase = "infra_degraded" if infrastructure else "failed"
        kind = getattr(error, "kind", "solver_reasoning")
        detail = f"{type(error).__name__}: {error}"[:2000]
        changed = False
        preserved_status: str | None = None
        with self.state.db.connect() as connection:
            row = project_store.get_project_row(connection, project_id)
            if row is not None:
                preserved_status = str(row["status"])
                if preserved_status not in (
                    "flag_found", "solved", "completed", "parked",
                ):
                    changed = (
                        preserved_status != target
                        or row["runtime_phase"] != phase
                        or row["runtime_error"] != detail
                    )
                    connection.execute(
                        "UPDATE projects SET status = %s, terminal_reason = %s, "
                        "runtime_phase = %s, runtime_error = %s, queued_at = NULL, updated_at = now() "
                        "WHERE id = %s AND status NOT IN "
                        "('flag_found', 'solved', 'completed', 'parked')",
                        (target, detail, phase, detail, project_id),
                    )
                connection.execute(
                    "UPDATE foundation_work SET status = 'open', member = NULL, "
                    "lease_owner = NULL, lease_token = NULL, lease_expires_at = NULL, "
                    "updated_at = now() "
                    "WHERE project_id = %s AND status = 'claimed' "
                    "AND left(lease_owner, length(%s)) = %s",
                    (
                        project_id,
                        f"{self.state.instance_id}:",
                        f"{self.state.instance_id}:",
                    ),
                )
        self._remove_queued_project(project_id)
        with self._lock:
            for key in [key for key in self._work_leases if key[0] == project_id]:
                self._work_leases.pop(key, None)

        with self._lock:
            members = list(self._members.get(project_id, {}).values())
        for member in members:
            member.stop()
        self.resources.release_project(project_id)
        self.projects.teardown(project_id)
        self._release_project_lease(project_id)
        if changed:
            self.state.logger.project(
                event,
                project_id,
                status=target,
                error_kind=kind,
                error=detail,
            )
        elif preserved_status in ("flag_found", "solved", "completed", "parked"):
            self.state.logger.project(
                f"{event}_flag_preserved",
                project_id,
                status=preserved_status,
                error_kind=kind,
                error=detail,
            )
        return target

    def runtime_status(self, project_id: str) -> dict[str, str | None]:
        with self.state.db.connect() as conn:
            row = project_store.get_project_row(conn, project_id)
        if row is None:
            raise ValueError(f"project not found: {project_id}")
        return {
            "project_id": project_id,
            "status": str(row["status"]),
            "phase": str(row["runtime_phase"] or "idle"),
            "error": row["runtime_error"],
            "priority": int(row.get("priority") or 0),
            "queued": row.get("queued_at") is not None,
        }

    def _set_runtime_phase(
        self,
        project_id: str,
        phase: str,
        *,
        error: str | None = None,
    ) -> None:
        with self.state.db.connect() as conn:
            row = project_store.get_project_row(conn, project_id)
            if row is None:
                return
            changed = row["runtime_phase"] != phase or row["runtime_error"] != error
            project_store.set_runtime_phase(conn, project_id, phase, error)
        if changed:
            self.state.logger.project(
                "project_runtime_phase",
                project_id,
                phase=phase,
                error=error,
            )

    def reload_config(self) -> None:
        """Apply model configuration changes to future dispatches and WP generation.

        Active Members keep their already-created adapters. Diamond reads this shared config for
        each new assignment and final writeup, so settings saved from the UI take effect without a
        process restart or disrupting an in-flight task.
        """

        self.diamond.config = self.state.config

    def start_project(self, project_id: str) -> None:
        self._reconcile_resources()
        if not self._ensure_project_lease(project_id):
            return
        status = self.lifecycle.status(project_id)
        if status is None:
            self._release_project_lease(project_id)
            return
        if status in ("stopped", "parked"):
            self.resume_project(project_id)
            return
        if status == "running":
            return
        if status in ("flag_found", "solved", "completed"):
            self._release_project_lease(project_id)
            return
        self._clear_project_member_retries(project_id)
        if not self._acquire_task(project_id):
            self._queue_project(project_id)
            self._set_runtime_phase(project_id, "queued_capacity")
            self.state.logger.project(
                "task_admission_denied",
                project_id,
                active_tasks=self.state.limiter.active_tasks(),
                max_concurrent_tasks=self.state.limiter.max_concurrent_tasks,
            )
            return
        self._remove_queued_project(project_id)
        with suppress(LifecycleError):
            self.lifecycle.transition(project_id, "running")
        try:
            self._set_runtime_phase(project_id, "workspace")
            self.projects.ensure_dirs(project_id)
            self._set_runtime_phase(project_id, "challenge_environment")
            challenge_env = self.projects.start_challenge_env(project_id)
            if challenge_env is not None and not challenge_env.started:
                raise challenge_env.startup_error or SandboxStartupError(
                    challenge_env.error or "challenge environment failed to start",
                    operation="start challenge environment",
                )
            if self.lifecycle.status(project_id) != "running":
                self.resources.release_project(project_id)
                self.projects.teardown(project_id)
                self._release_project_lease(project_id)
                return
            self._set_runtime_phase(project_id, "sandbox_preflight")
            self.resources.preflight_project(project_id)
            self._ensure_curator(project_id)
            self._set_runtime_phase(project_id, "assigning")
            started = self._dispatch_project(project_id)
            with self._lock:
                already_running = bool(self._members.get(project_id))
            if not started and not already_running:
                self.state.logger.project("foundation_waiting", project_id)
            self._set_runtime_phase(project_id, "ready")
        except Exception as exc:
            self._mark_project_startup_failure(
                project_id,
                exc,
                event="project_start_failed",
            )
            raise

    def resume_project(self, project_id: str) -> None:
        if not self._ensure_project_lease(project_id):
            return
        self._reconcile_resources()
        status = self.lifecycle.status(project_id)
        if status is None:
            self._release_project_lease(project_id)
            return
        if status == "running":
            try:
                self.resources.preflight_project(project_id)
                self._dispatch_project(project_id)
            except Exception as exc:
                self._mark_project_startup_failure(
                    project_id,
                    exc,
                    event="project_resume_failed",
                )
                raise
            return
        if status not in ("stopped", "parked"):
            self._release_project_lease(project_id)
            return
        self._clear_project_member_retries(project_id)
        if not self._acquire_task(project_id):
            self._queue_project(project_id)
            self._set_runtime_phase(project_id, "queued_capacity")
            self.state.logger.project(
                "task_admission_denied",
                project_id,
                active_tasks=self.state.limiter.active_tasks(),
                max_concurrent_tasks=self.state.limiter.max_concurrent_tasks,
            )
            return
        self._remove_queued_project(project_id)
        try:
            try:
                self.lifecycle.transition(project_id, "running")
            except LifecycleError:
                with self.state.db.connect() as conn:
                    project_store.set_status(conn, project_id, "running")
            self._set_runtime_phase(project_id, "workspace")
            self.projects.ensure_dirs(project_id)
            self._set_runtime_phase(project_id, "challenge_environment")
            challenge_env = self.projects.start_challenge_env(project_id)
            if challenge_env is not None and not challenge_env.started:
                raise challenge_env.startup_error or SandboxStartupError(
                    challenge_env.error or "challenge environment failed to start",
                    operation="start challenge environment",
                )
            if self.lifecycle.status(project_id) != "running":
                self.resources.release_project(project_id)
                self.projects.teardown(project_id)
                self._release_project_lease(project_id)
                return
            self._set_runtime_phase(project_id, "sandbox_preflight")
            self.resources.preflight_project(project_id)
            self._ensure_curator(project_id)
            self._set_runtime_phase(project_id, "assigning")
            self.state.logger.project("project_resumed", project_id)
            self._set_runtime_phase(project_id, "sandbox_starting")
            self._dispatch_project(project_id)
            if self.lifecycle.status(project_id) in {
                "parked", "solved", "completed", "stopped", "timeout", "failed", "infra_error",
            }:
                self.stop_project(project_id)
                return
            self._set_runtime_phase(project_id, "ready")
        except Exception as exc:
            self._mark_project_startup_failure(
                project_id,
                exc,
                event="project_resume_failed",
            )
            raise

    def stop_project(self, project_id: str) -> None:
        # Invalidate any startup future submitted before this stop: its
        # captured park epoch no longer matches, so it cannot resume the
        # project after we release it.
        with self._lock:
            self._park_epochs[project_id] = int(self._park_epochs.get(project_id, 0)) + 1
        self._remove_queued_project(project_id)
        self._clear_project_member_retries(project_id)
        self._dispose_curator(project_id)
        with self._lock:
            members = list(self._members.get(project_id, {}).values())
        for m in members:
            m.stop()
        self._release_owned_work_leases(project_id)
        self.resources.release_project(project_id)
        self.projects.teardown(project_id)
        status = self.lifecycle.status(project_id)
        if status not in (None, "solved", "completed", "stopped"):
            with suppress(LifecycleError):
                self.lifecycle.transition(project_id, "stopped")
        phase = status if status in {"solved", "completed"} else "stopped"
        self._set_runtime_phase(project_id, phase)
        self._release_project_lease(project_id)

    def pause_project(self, project_id: str) -> dict:
        self.stop_project(project_id)
        status = self.lifecycle.status(project_id)
        if status not in (None, "solved", "completed"):
            with suppress(LifecycleError):
                self.lifecycle.transition(project_id, "stopped")
            self._set_runtime_phase(project_id, "paused")
        return self.runtime_status(project_id)

    def requeue_project(self, project_id: str) -> dict:
        status = self.lifecycle.status(project_id)
        if status is None:
            raise ValueError(f"project not found: {project_id}")
        if status in ("solved", "completed"):
            return self.runtime_status(project_id)
        if status in ("running", "flag_found", "parked", "created"):
            self.stop_project(project_id)
            status = self.lifecycle.status(project_id)
        if status not in (None, "stopped"):
            with suppress(LifecycleError):
                self.lifecycle.transition(project_id, "stopped")
            if self.lifecycle.status(project_id) not in ("stopped", "solved", "completed"):
                self._set_project_status(project_id, "stopped")
        with self.state.db.connect() as conn:
            project_store.dequeue(conn, project_id)
            project_store.clear_reason(conn, project_id)
        self._set_runtime_phase(project_id, "queued")
        return self.start_project_async(project_id)

    def _set_project_status(self, project_id: str, status: str) -> str | None:
        """Move ``projects.status`` even when the graph state machine disagrees.

        ``parked`` is not reachable from every legacy state on purpose: a
        competition park can arrive when the project is already ``stopped``.
        Refusing the write would leave a released project under a live phase,
        so the direct write is the documented fallback; normal moves still go
        through ``Lifecycle`` and keep the state machine authoritative.
        """

        try:
            return self.lifecycle.transition(project_id, status)
        except LifecycleError:
            with self.state.db.connect() as connection:
                project_store.set_status(connection, project_id, status)
            return status
