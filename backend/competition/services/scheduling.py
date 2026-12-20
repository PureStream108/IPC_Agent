from __future__ import annotations

import time
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from backend.competition.policy import (
    Challenge,
    phase_for,
    plan_assignments,
)
from backend.competition.dispatch_mode import run_dispatch_mode
from backend.competition.services.support import (
    _recovery_logger,
    _timestamp,
)
from backend.competition.store import CompetitionConflict


class CompetitionSchedulingMixin:
    """Challenge selection and primary/helper work allocation.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _sync_orchestrator_assignments(self, run: dict) -> None:
        orchestrator = self.state.orchestrator
        if orchestrator is None:
            return
        owners = orchestrator.active_member_owners()
        challenges = {item.get("project_id"): item for item in self.store.challenges(run["id"])}
        active = self.store.assignments(run["id"], active_only=True)
        active_start_keys = {
            (challenge.get("project_id"), assignment["member"])
            for assignment in active
            for challenge in self.store.challenges(run["id"])
            if challenge["id"] == assignment["challenge_id"] and challenge.get("project_id")
        }
        self._starting_members.intersection_update(active_start_keys)
        self._starting_projects.intersection_update({key[0] for key in active_start_keys})
        for assignment in active:
            if assignment["lease_owner"] != self.owner:
                continue
            project_id = next(
                (
                    project for project, challenge in challenges.items()
                    if challenge["id"] == assignment["challenge_id"]
                ),
                None,
            )
            owner_projects = owners.get(assignment["member"], set())
            start_key = (project_id, assignment["member"])
            if project_id in owner_projects:
                self._starting_projects.discard(project_id)
                self._starting_members.discard(start_key)
            elif owner_projects:
                self._starting_members.discard(start_key)
                self.store.release(
                    assignment["id"], assignment["lease_owner"], assignment["epoch"]
                )
            elif not owner_projects and project_id and assignment["role"] != "wp":
                if start_key in self._starting_members and not orchestrator.startup_in_progress(project_id):
                    self._starting_members.discard(start_key)
                    if not any(key[0] == project_id for key in self._starting_members):
                        self._starting_projects.discard(project_id)
                if start_key not in self._starting_members:
                    if not self._claim_project_engine(run, project_id):
                        continue
                    self._starting_members.add(start_key)
                    if orchestrator.startup_in_progress(project_id):
                        continue
                    self._starting_projects.add(project_id)
                    try:
                        orchestrator.start_project_async(project_id)
                    except Exception as exc:
                        _recovery_logger.debug('Error handled in _sync_orchestrator_assignments', exc_info=True)
                        self._starting_members = {
                            key for key in self._starting_members
                            if key[0] != project_id
                        }
                        self._starting_projects.discard(project_id)
                        self.store.append_run_event(
                            run["id"], "assignment.recovery_failed",
                            {"challenge_id": assignment["challenge_id"], "member": assignment["member"], "error": str(exc)},
                        )
        for member, project_ids in owners.items():
            for project_id in project_ids:
                challenge = challenges.get(project_id)
                if challenge is None or self.store.find_assignment(
                    run["id"], challenge["id"], member
                ):
                    continue
                occupied = [
                    item for item in self.store.assignments(run["id"], active_only=True)
                    if item["challenge_id"] == challenge["id"]
                ]
                role = "primary" if not occupied else "helper"
                try:
                    assignment = self.store.assign(
                        run["id"], challenge["id"], member, self.owner, role=role
                    )
                except CompetitionConflict:
                    continue
                self._starting_projects.discard(project_id)
                self.store.append_run_event(
                    run["id"], "assignment.started",
                    {"challenge_id": challenge["id"], "member": member, "role": role,
                     "session_id": assignment["session_id"]},
                )

    def _policy_challenges(self, rows: list[dict], active: list[dict]) -> list[Challenge]:
        """Project durable rows into the pure scheduler's immutable view."""

        members_by_challenge: dict[str, list[str]] = {}
        for assignment in active:
            if assignment["role"] != "wp":
                members_by_challenge.setdefault(assignment["challenge_id"], []).append(
                    assignment["member"]
                )
        challenges: list[Challenge] = []
        for row in rows:
            metadata = row["metadata"] or {}
            # The starvation clock: immutable first sighting, with fallbacks for
            # rows written before the column existed or by an older process.
            first_seen = (
                _timestamp(row.get("first_seen_at"))
                or _timestamp(metadata.get("ready_at"))
                or _timestamp(row.get("first_assigned_at"))
                or datetime.now(timezone.utc)
            )
            ready_at = first_seen
            raw_solve_count = metadata.get("solve_count")
            try:
                solve_count = int(raw_solve_count) if raw_solve_count is not None else None
            except (TypeError, ValueError):
                solve_count = None
            try:
                score = float(metadata.get("score")) if metadata.get("score") is not None else None
            except (TypeError, ValueError):
                score = None
            try:
                attempts = int(metadata.get("attempts") or 0)
            except (TypeError, ValueError):
                attempts = 0
            try:
                parked_rank = int(metadata.get("parked_rank") or 0)
            except (TypeError, ValueError):
                parked_rank = 0
            challenges.append(Challenge(
                row["id"], metadata.get("category", "misc"), ready_at,
                first_seen_at=first_seen,
                remote=bool(metadata.get("remote")),
                instance_ready=self._instance_ready(row["id"]),
                first_assigned_at=_timestamp(row.get("first_assigned_at")),
                attempt_started_at=_timestamp(row.get("attempt_started_at")),
                deadline_at=_timestamp(row.get("deadline_at")),
                members=tuple(members_by_challenge.get(row["id"], [])),
                state=row["state"],
                solve_count=solve_count,
                difficulty=(str(metadata.get("difficulty") or "").strip().lower() or None),
                score=score,
                attempts=attempts,
                retry_at=_timestamp(metadata.get("retry_at")),
                parked_rank=parked_rank,
                parked_at=_timestamp(metadata.get("parked_at")),
                idle_plans=int(metadata.get("idle_plans") or 0),
                exhausted=row["state"] == "exhausted",
                plan_owner=self._plan_owner(row["id"]),
            ))
        return challenges

    def _plan_owner(self, challenge_id):
        if not callable(getattr(self.store, "active_plans", None)):
            return None
        plans = self.store.active_plans(challenge_id)
        return next((p["member"] for p in reversed(plans) if p.get("member") and not (p.get("evidence") or {}).get("helper")), None)

    def _scheduler_options(self) -> dict:
        """Aging and starvation knobs, read once per scheduling pass."""

        runtime = getattr(getattr(self.state, "config", None), "runtime", None)
        return {
            "aging_fix": bool(getattr(runtime, "scheduler_aging_fix_enabled", True)),
            "aging_per_hour": float(getattr(runtime, "scheduler_aging_per_hour", 0.25)),
            "aging_max_multiplier": float(
                getattr(runtime, "scheduler_aging_max_multiplier", 3.0)
            ),
            "starvation_minutes": int(
                getattr(runtime, "scheduler_starvation_minutes", 120)
            ),
            "attempt_quota": int(
                getattr(runtime, "attempt_quota_per_challenge", 2)
            ),
        }

    def _sync_pentest_completed_projects(self, run: dict) -> None:
        """Mirror a Pentest verdict (goal proof close) into the competition ledger.

        The unified Diamond pipeline closes a project when the foundation
        goal/evidence contract is supported.  A competition challenge also
        needs its run state to become terminal so the run can drain and its
        platform instance must be released.  This only runs for pentest
        dispatch runs.
        """
        with self.state.db.connect() as connection:
            rows = connection.execute(
                """SELECT c.*, p.status AS project_status
                   FROM competition_challenges c
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   JOIN projects p ON p.id=c.project_id
                   WHERE rc.run_id=%s AND c.state IN ('ready','solving','assigned')
                     AND p.status IN ('solved','completed')""",
                (run["id"],),
            ).fetchall()
        orchestrator = self.state.orchestrator
        for row in rows:
            self.store.set_challenge_state(row["id"], "solved")
            if self._instance_ready(row["id"]):
                self._submit_stop(run, row)
            if orchestrator is not None:
                try:
                    orchestrator.stop_project(row["project_id"])
                except Exception:
                    _recovery_logger.debug('Error handled in _sync_pentest_completed_projects', exc_info=True)
            self.store.append_run_event(
                run["id"], "challenge.pentest_completed",
                {"challenge_id": row["id"], "project_id": row["project_id"],
                 "project_status": row["project_status"]},
            )

    def _schedule_pentest_dispatch(self, run: dict) -> None:
        """START_MODE=pentest: platform run, Pentest/Diamond pipeline, no seats.

        Instances and platform verdicts remain the run's responsibility, but
        challenges are not seated (no primary/helper competition_assignments).
        Once an instance is ready the challenge becomes solving and the
        orchestrator's Diamond board dispatches up to max_members_per_project
        workers over the foundation goal/evidence contract.
        """
        orchestrator = self.state.orchestrator
        if orchestrator is None:
            return
        platform = self._platform_for_run(run)
        self._sync_pentest_completed_projects(run)
        can_start = self._supports_instance_lifecycle(platform)
        for challenge in self.store.challenges(run["id"]):
            if challenge.get("state") not in {"ready", "solving"}:
                continue
            project_id = challenge.get("project_id")
            if not project_id:
                continue
            remote = bool((challenge.get("metadata") or {}).get("remote"))
            if remote and not self._instance_ready(challenge["id"]):
                if not can_start:
                    continue
                if not self._instance_slot_available(run, challenge, platform):
                    continue
                if not self._start_instance(run, challenge):
                    continue
            if challenge.get("state") == "ready":
                with self.state.db.connect() as connection:
                    connection.execute(
                        """UPDATE competition_challenges
                              SET state='solving',
                                  first_assigned_at=COALESCE(first_assigned_at, now()),
                                  attempt_started_at=COALESCE(attempt_started_at, now()),
                                  deadline_at=COALESCE(deadline_at, now()+interval '5 hours'),
                                  metadata=metadata-'retry_at'
                            WHERE id=%s AND state='ready'""",
                        (challenge["id"],),
                    )
            if orchestrator.startup_in_progress(project_id):
                continue
            try:
                orchestrator.start_project_async(project_id)
            except Exception as exc:
                _recovery_logger.debug('Error handled in _schedule_pentest_dispatch', exc_info=True)
                self.store.append_run_event(
                    run["id"], "pentest_dispatch_start_failed",
                    {"challenge_id": challenge["id"], "error": str(exc)[:300]},
                )

    def _schedule_projects(self, run: dict) -> None:
        orchestrator = self.state.orchestrator
        if orchestrator is None:
            return
        if run_dispatch_mode(run) == "pentest":
            self._schedule_pentest_dispatch(run)
            return
        platform = self._platform_for_run(run)
        rows = self.store.challenges(run["id"])
        active = self.store.assignments(run["id"], active_only=True)
        if not active:
            self._restore_paused_seats(run, rows)
            active = self.store.assignments(run["id"], active_only=True)
        challenges = self._policy_challenges(rows, active)
        remote_limit = self._remote_instance_limit(run, platform)
        local_pending = 0
        with self.state.db.connect() as connection:
            local_ids = {
                str(row["external_id"])
                for row in connection.execute(
                    """SELECT external_id FROM competition_instances
                       WHERE run_id=%s
                         AND state NOT IN ('stopped','expired','stop_abandoned')""",
                    (run["id"],),
                ).fetchall()
            }
            # A prestarted/lookahead instance holds a platform slot before its
            # challenge is assigned. Counting only member-occupied challenges
            # let the planner start a fourth container and the platform
            # answered 409 "max active", which used to end the whole run.
            pending = connection.execute(
                """SELECT COUNT(*) AS pending FROM competition_instances i
                   WHERE i.run_id=%s
                     AND i.state IN ('ready','running','active','start_pending','stop_pending')
                     AND NOT EXISTS (
                       SELECT 1 FROM competition_assignments a
                       WHERE a.challenge_id=i.challenge_id AND a.released_at IS NULL)""",
                (run["id"],),
            ).fetchone()
            local_pending = int((pending or {}).get("pending") or 0)
        external_used = 0
        try:
            for item in platform.instances():
                if isinstance(item, dict):
                    external_id = str(
                        item.get("external_id", item.get("externalId", item.get("id", "")))
                    )
                    state = str(item.get("state", item.get("status", "ready"))).lower()
                    instance_active = state not in {"stopped", "expired", "deleted", "terminated"}
                else:
                    external_id = str(item)
                    instance_active = True
                if instance_active and external_id not in local_ids:
                    external_used += 1
        except Exception as exc:
            _recovery_logger.debug('Error handled in _schedule_projects', exc_info=True)
            external_used = remote_limit
            self.store.append_run_event(
                run["id"], "instance.quota_unknown", {"error": str(exc)}
            )
        scheduler_now = datetime.now(timezone.utc)
        ends_at = self._run_ends_at(run)
        started_at = _timestamp(run.get("created_at"))
        plans = plan_assignments(
            challenges,
            occupied_members={item["member"] for item in active},
            remote_capacity=max(0, remote_limit - external_used - local_pending),
            now=scheduler_now,
            local_capacity=self._local_task_limit(run),
            available_members={member.name for member in self.state.config.available_members()},
            phase=phase_for(scheduler_now, started_at, ends_at),
            remaining_seconds=(
                (ends_at - scheduler_now).total_seconds() if ends_at else None
            ),
            **self._scheduler_options(),
        )
        planned_ids = {plan.challenge_id for plan in plans}
        local_limit = self._local_task_limit(run)
        local_used = sum(
            bool(item.members) and not item.remote for item in challenges
        )
        remote_used = sum(
            bool(item.members) and item.remote for item in challenges
        )
        _, remote_source = self._resolve_remote_limit(
            run["config_snapshot"]["workflow_spec"], platform, run.get("limits"),
        )
        self._resource_capacity[run["id"]] = {
            "local": {"limit": local_limit, "source": "run" if "max_concurrent_tasks" in (run.get("limits") or {}) else "config"},
            "remote": {"limit": remote_limit, "source": remote_source, "external_used": external_used},
        }
        for item in challenges:
            if item.id in planned_ids or item.members or item.state not in {"ready", "solving"}:
                continue
            if item.remote and remote_used >= remote_limit:
                reason = "waiting for remote container capacity"
            elif not item.remote and local_used >= local_limit:
                reason = "waiting for local task capacity"
            elif not self.state.config.available_members():
                reason = "waiting for configured Member seat"
            else:
                reason = "waiting for scheduler tick"
            with self.state.db.connect() as connection:
                connection.execute(
                    "UPDATE competition_challenges SET metadata=metadata || %s WHERE id=%s",
                    (Jsonb({"queue_reason": reason}), item.id),
                )
        by_id = {item["id"]: item for item in rows}
        for plan in plans:
            challenge = by_id[plan.challenge_id]
            project_id = challenge.get("project_id")
            if not project_id:
                continue
            if not self._claim_project_engine(run, project_id):
                continue
            start_key = (project_id, plan.member)
            if start_key in self._starting_members:
                continue
            if plan.role == "primary" and project_id in self._starting_projects:
                continue
            prestarted = self._prestart_futures.get((run["id"], challenge["id"]))
            if plan.role == "primary" and prestarted is not None and not prestarted.done():
                continue
            if plan.role == "primary":
                if plan.needs_instance:
                    if not self._supports_instance_lifecycle(platform):
                        warning_key = (run["id"], challenge["id"])
                        if warning_key not in self._instance_capability_warnings:
                            self._instance_capability_warnings.add(warning_key)
                            self.store.append_run_event(
                                run["id"], "instance.lifecycle_unsupported",
                                {
                                    "challenge_id": challenge["id"],
                                    "external_id": challenge["external_id"],
                                    "reason": "platform does not expose start/renew/stop lifecycle",
                                },
                            )
                        continue
                    if not self._start_instance(run, challenge):
                        continue
                if self.store.find_assignment(run["id"], challenge["id"], plan.member) is None:
                    try:
                        assignment = self.store.assign(
                            run["id"], challenge["id"], plan.member, self.owner,
                            role="primary",
                        )
                    except CompetitionConflict:
                        continue
                    self.store.append_run_event(
                        run["id"], "assignment.started",
                        {
                            "challenge_id": challenge["id"],
                            "member": plan.member,
                            "role": "primary",
                            "session_id": assignment["session_id"],
                        },
                    )
                    plan_owner = self._plan_owner(challenge["id"])
                    with self.state.db.connect() as connection:
                        connection.execute("UPDATE competition_plans SET member=%s,updated_at=now() WHERE challenge_id=%s AND retired_at IS NULL AND member IS NULL", (plan.member, challenge["id"]))
                    if plan_owner and plan_owner != plan.member:
                        self.store.append_run_event(run["id"], "challenge.plan_reassign", {
                            "challenge_id": challenge["id"], "previous_member": plan_owner,
                            "member": plan.member, "reason": "owner_unavailable",
                        })
                        with self.state.db.connect() as connection:
                            connection.execute("UPDATE competition_plans SET member=%s,updated_at=now() WHERE challenge_id=%s AND retired_at IS NULL AND member=%s", (plan.member, challenge["id"], plan_owner))
                    freed = self._slot_free_at.pop(challenge["id"], None)
                    if freed is not None:
                        self.store.append_run_event(
                            run["id"], "slot.turnover_ms",
                            {"challenge_id": challenge["id"],
                             "ms": int((time.monotonic() - freed) * 1000)},
                        )
            elif plan.role == "helper":
                if self.store.find_assignment(run["id"], challenge["id"], plan.member) is None:
                    try:
                        assignment = self.store.assign(
                            run["id"], challenge["id"], plan.member, self.owner,
                            role="helper",
                        )
                    except CompetitionConflict:
                        continue
                    self.store.append_run_event(
                        run["id"], "assignment.started",
                        {
                            "challenge_id": challenge["id"],
                            "member": plan.member,
                            "role": "helper",
                            "session_id": assignment["session_id"],
                        },
                    )
                self._ensure_helper_work(project_id, plan.member)
                if (challenge.get("metadata") or {}).get("remote"):
                    self._publish_instance_entries(run)
                try:
                    self._starting_members.add(start_key)
                    if project_id not in self._starting_projects:
                        self._starting_projects.add(project_id)
                        orchestrator.start_project_async(project_id)
                except Exception as exc:
                    _recovery_logger.debug('Error handled in _schedule_projects', exc_info=True)
                    self._starting_members = {
                        key for key in self._starting_members if key[0] != project_id
                    }
                    self._starting_projects.discard(project_id)
                    self.store.append_run_event(
                        run["id"], "assignment.helper_start_failed",
                        {"challenge_id": challenge["id"], "member": plan.member, "error": str(exc)},
                    )
                continue
            if (challenge.get("metadata") or {}).get("remote"):
                self._publish_instance_entries(run)
            self._starting_members.add(start_key)
            self._starting_projects.add(project_id)
            try:
                orchestrator.start_project_async(project_id)
            except Exception as exc:
                _recovery_logger.debug('Error handled in _schedule_projects', exc_info=True)
                self._starting_members = {
                    key for key in self._starting_members if key[0] != project_id
                }
                self._starting_projects.discard(project_id)
                self.store.append_run_event(
                    run["id"], "assignment.start_failed",
                    {"challenge_id": challenge["id"], "error": str(exc)},
                )

    def _foundation_work_for(self, project_id: str, member: str) -> str | None:
        """Return the open acceptance work a seated Member can run."""

        from backend.foundation import controller as foundation_controller
        from backend.foundation import store as foundation_store

        with self.state.db.connect() as connection:
            foundation_controller.settle(connection, project_id)
            work = foundation_store.open_work(connection, project_id)
            free = [
                item
                for item in work
                if item.status == "open" or item.member in (None, member)
            ]
            return str(free[0].id) if free else None

    def _ensure_helper_work(self, project_id: str, member: str) -> str | None:
        """Resolve open foundation work for a freshly seated helper."""

        return self._foundation_work_for(project_id, member)

    def _restore_paused_seats(self, run: dict, rows: list[dict]) -> None:
        """Re-seat paused Members on their original challenges.

        Pausing releases every durable seat.  A positional re-plan after
        resume would scatter Members onto challenges where they own no
        session, so the released seat mapping is restored first; the
        planner only fills seats that could not be restored.
        """
        by_id = {item["id"]: item for item in rows}
        configured = {member.name for member in self.state.config.available_members()}
        taken: set[str] = set()
        for seat in self.store.restorable_seats(run["id"]):
            challenge = by_id.get(seat["challenge_id"])
            if challenge is None or challenge["state"] not in {"ready", "solving"}:
                continue
            deadline_at = _timestamp(challenge.get("deadline_at"))
            if deadline_at is not None and deadline_at <= datetime.now(timezone.utc):
                continue
            member = seat["member"]
            if member in taken or member not in configured:
                continue
            try:
                self.store.assign(
                    run["id"], challenge["id"], member, self.owner, role=seat["role"]
                )
            except CompetitionConflict:
                continue
            taken.add(member)
            self.store.append_run_event(
                run["id"], "assignment.restored",
                {"challenge_id": challenge["id"], "member": member, "role": seat["role"]},
            )
