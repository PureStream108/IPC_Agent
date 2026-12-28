from __future__ import annotations

from collections import deque
from time import monotonic
from typing import Any


from backend.projects import store as project_store
from backend.core.curator import SUGILITE, is_curator_project
from backend.foundation import controller as foundation_controller
from backend.foundation import store as foundation_store
from backend.core.orchestration.support import (
    _recovery_logger,
)
from backend.sandbox.errors import SandboxStartupError


class ProjectDispatchMixin:
    """Intent scheduling, retry backoff, recovery and completed-future reconciliation.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _startup_in_progress(self, project_id: str) -> bool:
        with self._lock:
            return project_id in self._startup_project_ids

    def _acquire_task(self, project_id: str) -> bool:
        return self.resources.acquire_task(project_id)

    def startup_in_progress(self, project_id: str) -> bool:
        """Public read-only view for the competition coordinator."""
        return self._startup_in_progress(project_id)

    def _submit_redispatch(self, project_id: str) -> None:
        with self._lock:
            if project_id in self._startup_project_ids:
                return
            self._startup_project_ids.add(project_id)
        try:
            future = self.startup_executor.submit(self._redispatch_project, project_id)
        except Exception:
            with self._lock:
                self._startup_project_ids.discard(project_id)
            raise
        with self._lock:
            self._startup_futures[project_id] = future

    def _redispatch_project(self, project_id: str) -> None:
        try:
            if self.lifecycle.status(project_id) != "running":
                return
            self._dispatch_project(project_id)
        except Exception as exc:
            _recovery_logger.debug('Error handled in _redispatch_project', exc_info=True)
            self.state.logger.project(
                "project_redispatch_failed",
                project_id,
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            with self._lock:
                self._startup_project_ids.discard(project_id)
                self._startup_futures.pop(project_id, None)

    def _schedule_running_recovery(self, project_id: str) -> None:
        with self._lock:
            if project_id in self._startup_project_ids:
                return
            self._startup_project_ids.add(project_id)
        try:
            future = self.startup_executor.submit(self._recover_running_project, project_id)
        except Exception as exc:
            _recovery_logger.debug('Error handled in _schedule_running_recovery', exc_info=True)
            with self._lock:
                self._startup_project_ids.discard(project_id)
            self._mark_project_startup_failure(
                project_id,
                SandboxStartupError(
                    f"startup executor rejected recovery: {exc}",
                    operation="schedule project recovery",
                ),
                event="project_recovery_schedule_failed",
            )
            return
        with self._lock:
            self._startup_futures[project_id] = future

    def _recover_running_project(self, project_id: str) -> None:
        try:
            # A park can land between the scan and this future: never recover a
            # project the scheduler has already released.
            if self.lifecycle.status(project_id) != "running":
                return
            if not self._ensure_project_lease(project_id):
                return
            if not self._acquire_task(project_id):
                self._set_runtime_phase(project_id, "queued_capacity")
                self._release_project_lease(project_id)
                return
            self._set_runtime_phase(project_id, "recovering_workspace")
            self.projects.ensure_dirs(project_id)
            challenge_env = self.projects.start_challenge_env(project_id)
            if challenge_env is not None and not challenge_env.started:
                raise challenge_env.startup_error or SandboxStartupError(
                    challenge_env.error or "challenge environment recovery failed",
                    operation="recover challenge environment",
                )
            self._set_runtime_phase(project_id, "recovering_preflight")
            self.resources.preflight_project(project_id)
            self._ensure_curator(project_id)
            self._set_runtime_phase(project_id, "recovering_dispatch")
            self._dispatch_project(project_id)
            if self.lifecycle.status(project_id) in {"parked", "solved", "completed", "stopped", "timeout", "failed", "infra_error"}:
                self.stop_project(project_id)
                return
            self._set_runtime_phase(project_id, "ready")
            self.state.logger.project(
                "project_recovered", project_id, instance=self.state.instance_id
            )
        except Exception as exc:
            _recovery_logger.debug('Error handled in _recover_running_project', exc_info=True)
            self._mark_project_startup_failure(
                project_id,
                exc,
                event="project_recovery_failed",
            )
        finally:
            with self._lock:
                self._startup_project_ids.discard(project_id)
                self._startup_futures.pop(project_id, None)

    def _dispatch_project(self, project_id: str) -> int:
        runtime = getattr(self, "worker_runtime", None)
        if runtime is not None and runtime.owns_project(project_id):
            return runtime.dispatch(project_id)
        return self._dispatch_foundation(project_id)

    def _foundation_member_candidates(self, project_id: str, active: set[str]) -> list[str]:
        with self._lock:
            reserved = {
                name for pid, name in self._reserved_members if pid == project_id
            }
        return [
            cfg.name
            for cfg in getattr(self.state.config, "members", [])
            if cfg.name and cfg.name not in active and cfg.name not in reserved
        ]

    def _close_foundation(self, project_id: str) -> bool:
        from backend.foundation.completion import close as close_project

        try:
            with self.state.db.connect() as conn:
                result = close_project(conn, project_id)
        except Exception:
            _recovery_logger.debug("foundation close failed", exc_info=True)
            self.state.logger.project("foundation_close_failed", project_id)
            return False
        if not result.get("closed"):
            return False
        self.state.logger.project(
            "foundation_closed",
            project_id,
            verdict=result.get("verdict"),
            policy=result.get("policy"),
        )
        self._set_runtime_phase(
            project_id, "completed" if result.get("policy") == "goals" else "solved"
        )
        self.stop_project(project_id)
        self._dispatch_postprocess()
        return True

    def _dispatch_foundation(self, project_id: str) -> int:
        """Start Members for open work items; close when the verdict supports it."""

        if self.lifecycle.status(project_id) in {
            "solved", "completed", "stopped", "timeout", "failed", "infra_error", "parked",
        }:
            return 0
        with self.state.db.connect() as conn:
            foundation_store.expire_work(conn, project_id)
            state = foundation_controller.settle(conn, project_id)
        if state.get("contract") is None:
            return 0
        if state.get("verdict") == "supported":
            self._close_foundation(project_id)
            return 0
        # One project-level cap for every dispatch path. The old automatic
        # path used a separate member_agents setting (default 1), while the
        # planner and manual dispatch allowed max_members_per_project; that
        # split silently reduced parallelism to one worker here.
        max_running = max(
            1,
            min(10, int(getattr(self.state.config.runtime, "max_members_per_project", 3) or 3)),
        )
        with self._lock:
            project_tasks = {
                key: future
                for key, future in self._task_index.items()
                if key[0] == project_id and not future.done()
            }
            active_members = set(self._members.get(project_id, {}).keys())
        slots = max_running - len(project_tasks)
        if slots <= 0:
            return 0
        running = {str(key[1]) for key in project_tasks}
        with self.state.db.connect() as conn:
            work_items = foundation_store.open_work(conn, project_id)
        category = self._category(project_id)
        started = 0
        for item in work_items:
            if slots <= 0:
                break
            if str(item.id) in running:
                continue
            if item.status == "claimed" and item.member in active_members:
                continue
            candidates = self._foundation_member_candidates(project_id, active_members)
            if not candidates:
                break
            launched = None
            for member_name in candidates:
                if self._launch_member(
                    project_id, member_name, str(item.id), category, False
                ):
                    launched = member_name
                    break
            if launched is None:
                continue
            running.add(str(item.id))
            active_members.add(launched)
            slots -= 1
            started += 1
        return started

    def _member_retry_blocked(self, project_id: str, intent_id: str) -> bool:
        with self._lock:
            retry_at = self._member_retry_not_before.get((project_id, intent_id))
        return retry_at is not None and monotonic() < retry_at

    def _schedule_member_retry(
        self,
        project_id: str,
        intent_id: str,
        *,
        error: str,
    ) -> None:
        if self.lifecycle.status(project_id) != "running":
            return
        key = (project_id, intent_id)
        with self._lock:
            count = self._member_failure_counts.get(key, 0) + 1
            self._member_failure_counts[key] = count
            delay = self._MEMBER_RETRY_DELAYS[min(count - 1, len(self._MEMBER_RETRY_DELAYS) - 1)]
            self._member_retry_not_before[key] = monotonic() + delay
        safe_error = error[:1000]
        self.state.logger.project(
            "member_task_retry_scheduled",
            project_id,
            intent=intent_id,
            attempt=count,
            delay_seconds=delay,
            error=safe_error,
        )
        self._set_runtime_phase(
            project_id,
            "degraded",
            error=(
                f"Member action failed for {intent_id}; retry {count} in {delay}s. "
                f"{safe_error}"
            )[:1500],
        )

    def _note_member_empty_turn(self, project_id: str, intent_id: str) -> int:
        key = (project_id, intent_id)
        with self._lock:
            count = self._member_empty_streaks.get(key, 0) + 1
            self._member_empty_streaks[key] = count
        return count

    def _clear_member_empty_streak(self, project_id: str, intent_id: str) -> None:
        with self._lock:
            self._member_empty_streaks.pop((project_id, intent_id), None)

    def _record_member_stall(self, project_id: str, intent_id: str) -> tuple[int, bool]:
        """Defer a repeatedly stalled intent so a concrete alternate branch can run."""
        key = (project_id, intent_id)
        with self._lock:
            count = self._member_stall_counts.get(key, 0) + 1
            self._member_stall_counts[key] = count
            should_defer = count >= self._MAX_CONSECUTIVE_STALLS
            if should_defer:
                self._member_retry_not_before[key] = monotonic() + self._STALL_DEFER_SECONDS
        if should_defer:
            self.state.logger.project(
                "member_intent_deferred",
                project_id,
                intent=intent_id,
                stalls=count,
                delay_seconds=self._STALL_DEFER_SECONDS,
                reason="repeated_stalls",
            )
        return count, should_defer

    def _clear_member_stalls(self, project_id: str, intent_id: str) -> None:
        with self._lock:
            self._member_stall_counts.pop((project_id, intent_id), None)
            self._member_empty_streaks.pop((project_id, intent_id), None)

    def _clear_member_retry(self, project_id: str, intent_id: str) -> None:
        key = (project_id, intent_id)
        with self._lock:
            existed = key in self._member_failure_counts or key in self._member_retry_not_before
            self._member_failure_counts.pop(key, None)
            self._member_retry_not_before.pop(key, None)
            project_has_failures = any(pid == project_id for pid, _ in self._member_failure_counts)
        if existed and not project_has_failures and self.lifecycle.status(project_id) == "running":
            self._set_runtime_phase(project_id, "ready")

    def _clear_project_member_retries(self, project_id: str) -> None:
        with self._lock:
            for key in [key for key in self._member_failure_counts if key[0] == project_id]:
                self._member_failure_counts.pop(key, None)
            for key in [key for key in self._member_retry_not_before if key[0] == project_id]:
                self._member_retry_not_before.pop(key, None)
            for key in [key for key in self._member_stall_counts if key[0] == project_id]:
                self._member_stall_counts.pop(key, None)
            for key in [key for key in self._member_empty_streaks if key[0] == project_id]:
                self._member_empty_streaks.pop(key, None)

    def _reconcile_resources(self) -> None:
        with self.state.db.connect() as conn:
            summaries = project_store.project_summaries(conn)
        active_project_ids = {
            summary.id
            for summary in summaries
            if summary.status in ("running", "flag_found")
        }
        reclaimed = self.resources.reclaim_orphaned_projects(active_project_ids)
        for project_id in self.state.limiter.active_tasks():
            if project_id not in active_project_ids:
                self.state.limiter.release(project_id)
        if reclaimed:
            self.state.logger.project(
                "orphaned_project_resources_reclaimed",
                "system",
                projects=reclaimed,
            )

    def _queue_project(self, project_id: str) -> None:
        with self.state.db.connect() as conn:
            project_store.enqueue(conn, project_id)
        with self._lock:
            self._pending_project_ids.add(project_id)
            if project_id not in self._pending_projects:
                self._pending_projects.append(project_id)

    def _remove_queued_project(self, project_id: str) -> None:
        with self.state.db.connect() as conn:
            project_store.dequeue(conn, project_id)
        with self._lock:
            self._pending_project_ids.discard(project_id)
            if project_id in self._pending_projects:
                self._pending_projects = deque(
                    queued for queued in self._pending_projects if queued != project_id
                )

    def _drain_pending_projects(self) -> None:
        with self.state.db.connect() as conn:
            queued = project_store.queued_projects(conn)
        with self._lock:
            self._pending_project_ids = {str(row["id"]) for row in queued}
        for row in queued:
            project_id = str(row["id"])
            status = str(row["status"])
            if status not in ("created", "stopped", "parked") or self._startup_in_progress(project_id):
                continue
            if not self._ensure_project_lease(project_id):
                return
            if not self._acquire_task(project_id):
                return
            self._remove_queued_project(project_id)
            try:
                self._submit_queued_startup(project_id, status)
            except Exception as exc:
                _recovery_logger.debug("queued startup rejected", exc_info=True)
                return

    def wake(self) -> None:
        wake = getattr(self, "_wake", None)
        if wake is not None:
            wake.set()

    def _pick_idle_member(
        self,
        project_id: str,
        detail=None,
        active: set[str] | None = None,
        preferred: list[str] | None = None,
        allowed: set[str] | None = None,
    ) -> str | None:
        if active is None:
            with self._lock:
                active = set(self._members.get(project_id, {}).keys())
        with self._lock:
            # Per-project namespace: only names occupied in THIS project (plus
            # reservations for this project) are off-limits. Another project
            # may legitimately use the same seat name at the same time.
            occupied = self._project_active_members_locked(project_id) | {
                name for pid, name in self._reserved_members if pid == project_id
            }
        idle = [
            member.name for member in self.state.config.available_members()
            if member.name not in active and member.name not in occupied
        ]
        if is_curator_project(self.state.db, project_id):
            idle = [name for name in idle if name != SUGILITE]
        if allowed is not None:
            idle = [name for name in idle if name in allowed]
        if not idle:
            return None
        for name in preferred or []:
            if name in idle:
                return name
        allocation_order = [name for name in ("aventurine", "pearl") if name in idle]
        allocation_order.extend(name for name in idle if name not in allocation_order)
        return allocation_order[0]

    def _project_running_future_count_locked(self, project_id: str) -> int:
        """Count running task futures; the caller already holds ``self._lock``."""

        return sum(
            1
            for (pid, _), future in self._task_index.items()
            if pid == project_id and not future.done()
        )

    def _project_running_future_count(self, project_id: str) -> int:
        with self._lock:
            return self._project_running_future_count_locked(project_id)

    def _reap_finished_futures(self) -> None:
        done: list[tuple[str, str, Any]] = []
        with self._lock:
            for (project_id, intent_id), future in list(self._task_index.items()):
                if future.done():
                    done.append((project_id, intent_id, future))
        for project_id, intent_id, future in done:
            crashed = False
            failure_error = "member task returned no result"
            lease = None
            try:
                result = future.result()
            except Exception as exc:
                _recovery_logger.debug('Error handled in _reap_finished_futures', exc_info=True)
                crashed = True
                failure_error = f"{type(exc).__name__}: {exc}"
                self.state.logger.project(
                    "member_task_crash",
                    project_id,
                    intent=intent_id,
                    error=failure_error,
                )
                result = None
            finally:
                with self._lock:
                    if self._task_index.get((project_id, intent_id)) is future:
                        self._task_index.pop((project_id, intent_id), None)
                    lease = self._work_leases.get((project_id, intent_id))
                if lease is not None:
                    self._release_member_assignment(
                        project_id,
                        intent_id,
                        lease.owner,
                        lease.token,
                    )
            if result is None:
                if not crashed:
                    self.state.logger.project("member_task_failed", project_id, intent=intent_id)
                self._schedule_member_retry(
                    project_id,
                    intent_id,
                    error=failure_error,
                )
                continue
            is_empty_turn = (
                result.status == "stalled" and result.error_kind == "empty_turn"
            )
            if not is_empty_turn:
                self._clear_member_empty_streak(project_id, intent_id)
            if result.status == "failed":
                self.state.logger.project(
                    "member_task_failed",
                    project_id,
                    intent=intent_id,
                    steps=result.steps,
                    error=result.error,
                    retryable=result.retryable is not False,
                    error_kind=result.error_kind,
                )
                if result.retryable is False:
                    self._clear_member_retry(project_id, intent_id)
                else:
                    self._schedule_member_retry(
                        project_id,
                        intent_id,
                        error=result.error or "member action failed",
                    )
                continue
            self._clear_member_retry(project_id, intent_id)
            if result.status == "rotate":
                stalls, deferred = self._record_member_stall(project_id, intent_id)
                self._schedule_member_retry(
                    project_id,
                    intent_id,
                    error=result.error or "compaction made no progress",
                )
                self.state.logger.project(
                    "member_rotation_fallback",
                    project_id,
                    intent=intent_id,
                    steps=result.steps,
                    error_kind=result.error_kind,
                    consecutive_stalls=stalls,
                )
                continue
            if result.status == "exhausted":
                # A run that spent its budget counts like a stall so a
                # repeatedly exhausted intent is deferred and a different
                # branch can be chosen.
                stalls, deferred = self._record_member_stall(project_id, intent_id)
                self.state.logger.project(
                    "member_run_exhausted",
                    project_id,
                    intent=intent_id,
                    steps=result.steps,
                    error_kind=result.error_kind,
                    consecutive_stalls=stalls,
                    deferred=deferred,
                )
            elif result.status == "stalled":
                if result.error_kind == "empty_turn":
                    streak = self._note_member_empty_turn(project_id, intent_id)
                    limit = int(
                        getattr(self.state.config.runtime, "empty_turn_limit", 5) or 0
                    )
                    self.state.logger.project(
                        "member_empty_turn_streak", project_id,
                        intent=intent_id, consecutive=streak, limit=limit,
                    )
                    if limit and streak >= limit:
                        self.state.logger.project(
                            "member_empty_turn_limit", project_id,
                            intent=intent_id, consecutive=streak, limit=limit,
                            rotated=False,
                        )
                        self._clear_member_empty_streak(project_id, intent_id)
                stalls, deferred = self._record_member_stall(project_id, intent_id)
                self.state.logger.project(
                    "member_task_stalled",
                    project_id,
                    intent=intent_id,
                    steps=result.steps,
                    retryable=result.retryable,
                    error_kind=result.error_kind,
                    error=result.error,
                    consecutive_stalls=stalls,
                    deferred=deferred,
                )
            elif result.status == "done":
                self._clear_member_stalls(project_id, intent_id)
                self.state.logger.project("member_task_done", project_id, intent=intent_id, steps=result.steps)
            elif result.status == "concluded":
                self._clear_member_stalls(project_id, intent_id)
                self.state.logger.project("member_task_concluded", project_id, intent=intent_id, fact=result.fact_id)
                if result.fact_id is not None:
                    self._broadcast_fact(project_id, result.fact_id, self._intent_worker(project_id, intent_id))
                    self._flag_followup_from_fact(project_id, result.fact_id)
            elif result.status == "flag":
                self._clear_member_stalls(project_id, intent_id)
                self.state.logger.project("member_task_flag", project_id, intent=intent_id, flag=result.flag)

    def wait(self, project_id: str, timeout: float = 30.0) -> None:
        from time import monotonic, sleep

        deadline = monotonic() + timeout
        while monotonic() < deadline:
            with self._lock:
                futures = list(self._futures.get(project_id, []))
                startup = self._startup_futures.get(project_id)
            if startup is not None:
                futures.append(startup)
            pending = [f for f in futures if not f.done()]
            status = self.lifecycle.status(project_id)
            if (
                not pending
                and status in ("solved", "stopped", "failed", "infra_error", "flag_found")
                and (status == "solved" or self._completing == set())
            ):
                return
            sleep(0.05)
