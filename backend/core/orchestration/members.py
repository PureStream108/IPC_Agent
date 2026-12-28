from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from contextlib import suppress
from time import monotonic
from typing import Any

from backend.core.curator import (
    CURATOR_ROLE,
    SUGILITE,
    SugiliteCurator,
    curator_scope,
    is_curator_project,
)
from backend.core.orchestration.support import (
    WorkLease,
    _recovery_logger,
)
from backend.members.base_member import MemberDeps
from backend.members.factory import create_member


class MemberCoordinationMixin:
    """Member launch, collaboration callbacks and durable seat ownership.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _curator_sandbox(self, project_id: str, member: str):
        """Return the task sandbox that owns the job's output files."""
        try:
            return self.state.pool.get(project_id, member)
        except Exception:
            _recovery_logger.debug("curator sandbox unavailable", exc_info=True)
            return None

    def _ensure_curator(self, project_id: str) -> SugiliteCurator | None:
        with self._lock:
            existing = self._curators.get(project_id)
        if existing is not None:
            return existing
        if not curator_scope(self.state.db, project_id):
            return None
        dedicated_seat = is_curator_project(self.state.db, project_id)
        curator = None
        try:
            curator = SugiliteCurator(
                self.state.db,
                self.state.logger,
                self.state.config,
                project_id,
                sandbox_provider=self._curator_sandbox,
            )
        except Exception as exc:
            _recovery_logger.debug("curator start failed", exc_info=True)
            if curator is not None:
                curator.close()
            self.state.logger.project(
                "curator_start_failed", project_id, member=SUGILITE,
                error=f"{type(exc).__name__}: {exc}",
            )
            return None
        with self._lock:
            raced = self._curators.get(project_id)
            if raced is not None:
                curator.close()
                return raced
            self._curators[project_id] = curator
        self.state.logger.project(
            "curator_started", project_id, member=SUGILITE, role=CURATOR_ROLE,
            dedicated_seat=dedicated_seat,
        )
        return curator

    def _dispose_curator(self, project_id: str, *, state: str = "idle") -> None:
        with self._lock:
            curator = self._curators.pop(project_id, None)
        if curator is not None:
            curator.close()

    def _tick_curators(self, summaries) -> None:
        """Let each project's Sugilite consume completed background jobs."""
        with self._lock:
            curators = list(getattr(self, "_curators", {}).items())
        active = {summary.id: summary for summary in summaries}
        for project_id, curator in curators:
            summary = active.get(project_id)
            if summary is None or str(summary.status) in {
                "solved", "completed", "stopped", "failed", "timeout", "infra_error"
            }:
                self._dispose_curator(
                    project_id,
                    state="done" if summary and str(summary.status) in {"solved", "completed"} else "idle",
                )
                continue
            try:
                curator.observe()
            except Exception:
                _recovery_logger.debug("curator tick failed", exc_info=True)

    def _publish_competition_recon(
        self,
        project_id: str,
        source_member: str,
        *,
        event_id: str,
        payload: dict[str, Any],
        receiver_member: str | None = None,
    ) -> list[dict]:
        """Bridge durable Member messages into the same-challenge PUB/SUB path."""
        from backend.competition.collaboration import publish_to_project

        data = dict(payload)
        sender_session = data.pop("_sender_session_id", None)
        data.pop("_request_id", None)
        with self.state.db.connect() as conn:
            receipts = publish_to_project(conn, project_id, data, event_id=event_id,
                                      source=source_member if receiver_member else None,
                                      exclude=source_member if not receiver_member else None,
                                      receiver=receiver_member, sender_session_id=sender_session)
        # Retain competition's live notifier after the common durable commit.
        # Notification failure cannot turn an already-persisted send into data loss.
        competition = getattr(self.state, "competition", None)
        publish = getattr(competition, "publish_recon", None)
        if receipts and callable(publish):
            from backend.competition.transport import Envelope
            with self.state.db.connect() as conn:
                rows = conn.execute("SELECT envelope FROM competition_messages WHERE sequence=ANY(%s) ORDER BY sequence",
                                    ([item["sequence"] for item in receipts],)).fetchall()
            for row in rows:
                try:
                    publish(Envelope.model_validate(row["envelope"]))
                except Exception:
                    _recovery_logger.debug("durable collaboration notification deferred to replay", exc_info=True)
        return receipts

    def _send_member_message(self, project_id: str, source: str, receiver: str, payload: dict) -> dict:
        identity = payload.get("_request_id") or payload
        event_id = "member:" + hashlib.sha256(json.dumps([project_id, source, receiver, identity], sort_keys=True).encode()).hexdigest()[:32]
        receipts = self._publish_competition_recon(project_id, source, event_id=event_id,
                                                   payload=payload, receiver_member=receiver)
        if not receipts:
            raise ValueError("recipient is not an active teammate on this challenge or message delivery is unavailable")
        return {"published": True, "receipts": receipts}

    def _member_config(self, name: str):
        for m in self.state.config.members:
            if m.name == name:
                return m
        return None

    def _global_active_members_locked(self) -> set[str]:
        return {
            name for project_members in self._members.values()
            for name in project_members
        }

    def _project_active_members_locked(self, project_id: str) -> set[str]:
        """Member names occupied by THIS project (per-project namespace)."""
        return set(self._members.get(project_id, {}))

    def active_member_owners(self) -> dict[str, set[str]]:
        """Return Member -> set of projects currently holding that name."""
        with self._lock:
            owners: dict[str, set[str]] = {}
            for project_id, project_members in self._members.items():
                for name in project_members:
                    owners.setdefault(name, set()).add(project_id)
            return owners

    def _throttled_log(
        self, event: str, project_id: str, key: str, **fields: Any
    ) -> None:
        """Emit ``event`` for ``(project, key)`` with exponential-backoff folding.

        A steady-state rejection logged on every tick drowns the log. This emits
        the first occurrence, then backs off 1, 2, 4 ... seconds (capped at 300)
        and folds suppressed hits into an ``attempts`` count on the next line
        that fires. The suppressed window is time-based, so a burst collapses to
        a logarithmic number of lines regardless of tick rate.
        """
        throttle_key = (event, key)
        count = self._throttle_counts.get(throttle_key, 0) + 1
        self._throttle_counts[throttle_key] = count
        now = monotonic()
        due = self._throttle_next_log.get(throttle_key)
        if due is not None and now < due:
            return
        emitted = self._throttle_emitted.get(throttle_key, 0)
        delay = min(2.0 ** emitted, 300.0)
        self._throttle_next_log[throttle_key] = now + delay
        self._throttle_emitted[throttle_key] = emitted + 1
        self.state.logger.project(
            event, project_id,
            attempts=count, next_log_in_seconds=round(delay, 1),
            **fields,
        )

    def _launch_refusal_reason(self, project_id: str, member_name: str) -> str:
        """Name the fence that refused a Member launch.

        The launch returns a bare False for several unrelated causes. Reporting
        all of them as "configured member is unavailable" sent the operator to
        the wrong configuration: a seat conflict looked like missing config.
        """

        if self._member_config(member_name) is None:
            return f"configured member is unavailable: {member_name}"
        with self._lock:
            if member_name in self._project_active_members_locked(project_id):
                return (
                    f"seat conflict: {member_name} is already running on this "
                    "project"
                )
            if (project_id, member_name) in self._reserved_members:
                return f"member start already reserved: {member_name}"
        return f"member launch was refused: {member_name}"

    def _effective_member_category(self, project_id: str, category: str) -> str:
        return category

    def _launch_member(
        self, project_id, member_name, intent_id, category, is_initial,
        *, reserved: bool = False,
        worker=None,
    ) -> bool:
        worker_mode = worker is not None
        category = "pentest" if worker_mode else self._effective_member_category(project_id, category)
        if self._stop.is_set():
            return False
        if member_name == SUGILITE and is_curator_project(self.state.db, project_id):
            return False
        cfg = self._member_config(member_name)
        if cfg is None:
            return False
        seat_key = (project_id, member_name)
        with self._lock:
            occupied = self._project_active_members_locked(project_id)
            if member_name in occupied:
                return False
            if not reserved:
                if seat_key in self._reserved_members:
                    return False
                self._reserved_members.add(seat_key)
        try:
            if worker_mode:
                lease = dict(getattr(worker, "lease_state", {}) or {})
                lease_owner = str(lease.get("lease_owner") or (
                    f"{self.state.instance_id}:worker:{project_id}:{worker.slot}"
                ))
                lease_token = lease.get("lease_token") or None
            else:
                try:
                    assignment = self._record_member_assignment(
                        project_id, member_name, intent_id
                    )
                except Exception:
                    if not reserved:
                        with self._lock:
                            self._reserved_members.discard(seat_key)
                    raise
                if assignment is None:
                    if not reserved:
                        with self._lock:
                            self._reserved_members.discard(seat_key)
                    return False
                lease_owner, lease_token = assignment
                with self._lock:
                    self._work_leases[(project_id, intent_id)] = WorkLease(
                        worker=member_name,
                        owner=lease_owner,
                        token=lease_token,
                    )
        except Exception:
            if not reserved:
                with self._lock:
                    self._reserved_members.discard(seat_key)
            raise
        member = None
        try:
            sandbox = self.resources.sandbox_for(project_id, member_name)
            runtime = getattr(self, "worker_runtime", None)
            deps = MemberDeps(
                db=self.state.db,
                logger=self.state.logger,
                sandbox=sandbox,
                mcps=self.state.mcps,
                registry=self.state.registry,
                memory=self.state.memory,
                evidence_dir=self.state.projects_dir / project_id / "evidence",
                on_state=None,
                on_message=self._send_member_message,
                on_flag=self.on_flag_found,
                lease_owner=lease_owner,
                lease_token=lease_token,
                runtime=self.state.config.runtime,
                skills=self.state.skills,
                pentest_intent=None,
                worker_service=runtime.service if worker_mode and runtime is not None else None,
                worker_slot=worker.slot if worker_mode else None,
                worker_id=worker.worker_id if worker_mode else None,
                worker_generation=worker.generation if worker_mode else None,
            )
            script = self.scripts.get((project_id, member_name)) or self.scripts.get(member_name)
            member = create_member(cfg, deps, script=script)
            with self._lock:
                stopping = self._stop.is_set()
                if not stopping:
                    self._members.setdefault(project_id, {})[member_name] = member
                if not reserved:
                    self._reserved_members.discard(seat_key)
            if stopping:
                member.stop()
                if not worker_mode:
                    self._release_member_assignment(
                        project_id,
                        intent_id,
                        lease_owner,
                        lease_token,
                    )
                return False
            future = self.executor.submit(
                self._run_worker_turn if worker_mode else self._run_member,
                project_id,
                member,
                intent_id,
                category,
                is_initial,
                *(([worker] if worker_mode else [])),
            )
        except Exception:
            with self._lock:
                if not reserved:
                    self._reserved_members.discard(seat_key)
            if member is not None:
                member.stop()
                with self._lock:
                    if self._members.get(project_id, {}).get(member_name) is member:
                        self._members[project_id].pop(member_name, None)
            if not worker_mode:
                self._release_member_assignment(
                    project_id,
                    intent_id,
                    lease_owner,
                    lease_token,
                )
            raise
        with self._lock:
            self._futures.setdefault(project_id, []).append(future)
            if not worker_mode:
                self._task_index[(project_id, intent_id)] = future
        return True

    def _record_member_assignment(
        self, project_id: str, member_name: str, intent_id: str
    ) -> tuple[str, str] | None:
        lease_owner = (
            f"{self.state.instance_id}:{member_name}:{intent_id}:{uuid.uuid4().hex[:10]}"
        )
        from backend.foundation import store as foundation_store

        with self.state.db.connect() as conn:
            token = foundation_store.claim_work(
                conn,
                project_id,
                intent_id,
                member_name,
                lease_owner=lease_owner,
                timeout=self.state.config.runtime.intent_timeout,
            )
        return (lease_owner, token) if token else None

    def _release_member_assignment(
        self,
        project_id: str,
        intent_id: str,
        lease_owner: str,
        lease_token: str,
    ) -> None:
        with self._lock:
            current = self._work_leases.get((project_id, intent_id))
            if current is not None and current.token == lease_token:
                self._work_leases.pop((project_id, intent_id), None)
        from backend.foundation import store as foundation_store

        with self.state.db.connect() as connection:
            foundation_store.release_work(
                connection,
                project_id,
                intent_id,
                lease_owner=lease_owner,
                lease_token=lease_token,
            )

    def _run_member(self, project_id, member, intent_id, category, is_initial):
        try:
            return asyncio.run(
                member.solve_async(project_id, intent_id, category, is_initial=is_initial)
            )
        except Exception as exc:
            _recovery_logger.debug('Error handled in _run_member', exc_info=True)
            self.state.logger.project("member_crash", project_id, member=member.name, error=str(exc))
        finally:
            with suppress(Exception):
                member.stop()
            with self._lock:
                # 只清理当前线程对应的实例，避免误删仍存活的同名成员登记
                if self._members.get(project_id, {}).get(member.name) is member:
                    self._members[project_id].pop(member.name, None)

    def _run_worker_turn(self, project_id, member, intent_id, category, is_initial, worker):
        runtime = getattr(self, "worker_runtime", None)
        completed = False
        error = ""
        try:
            result = asyncio.run(
                member.solve_async(project_id, intent_id, category, is_initial=is_initial)
            )
            completed = not self._stop.is_set()
            if self._stop.is_set():
                error = "orchestrator stopping"
            return result
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            _recovery_logger.debug('Error handled in _run_worker_turn', exc_info=True)
            self.state.logger.project(
                "worker_turn_crash", project_id, member=member.name,
                slot=worker.slot, error=error[:500],
            )
            return None
        finally:
            if runtime is not None:
                with suppress(Exception):
                    runtime.service.reconcile_outcomes(project_id)
                with suppress(Exception):
                    runtime.service.finish_turn(
                        project_id, worker.slot, worker.generation,
                        completed=completed, error=error[:500],
                    )
            with suppress(Exception):
                member.stop()
            with self._lock:
                self._members.get(project_id, {}).pop(member.name, None)
            wake = getattr(self, "_wake", None)
            started = 0
            if runtime is not None and not self._stop.is_set():
                try:
                    started = runtime.dispatch(project_id)
                except Exception:
                    _recovery_logger.debug('Error handled continuing worker turn', exc_info=True)
            if started <= 0 and wake is not None:
                wake.set()

    def stop_member(self, member_name: str) -> bool:
        """Cancel one Member's in-flight work without touching its project.

        The watchdog's middle escalation (P5c): the Member's durable session,
        its seat and everything it has recorded survive, and only the wedged
        turn is abandoned. ``stop_project`` would be far too blunt here - it
        tears down the whole challenge the Member was working on.
        """
        with self._lock:
            targets = [
                members[member_name]
                for members in self._members.values()
                if member_name in members
            ]
        for member in targets:
            member.stop()
        return bool(targets)
