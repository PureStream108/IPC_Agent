from __future__ import annotations

import threading

from backend.foundation import controller as foundation_controller
from backend.foundation import store as foundation_store
from backend.workers import diamond_observer
from backend.workers.advisor import AdvisorService
from backend.workers.diamond_runtime import DiamondObserverRuntime
from backend.workers.models import ACTIVE
from backend.workers.service import WorkerService


class WorkerRuntime:
    """Owns deterministic bootstrap, sparse advice and persistent worker turns."""

    def __init__(self, orchestrator, *, clock=None, advisor_generator=None, diamond_summarize=None):
        self.orchestrator = orchestrator
        self.state = orchestrator.state
        self.db = self.state.db
        self.config = self.state.config
        self.clock = clock or (lambda: __import__('datetime').datetime.now(__import__('datetime').timezone.utc))
        self.service = WorkerService(self.db, self.config, clock=clock,
                                      owner=f"{self.state.instance_id}:worker")
        self.advisor = AdvisorService(self.db, self.service, self.config, clock=clock,
                                      generator=advisor_generator)
        self._locks: dict[str, threading.RLock] = {}
        self._guard = threading.Lock()
        self._closed = False
        self.observer = DiamondObserverRuntime(
            self.db, self.config, clock=clock, summarize=diamond_summarize)

    def lock_for(self, project_id: str) -> threading.RLock:
        with self._guard:
            lock = self._locks.get(project_id)
            if lock is None:
                lock = self._locks[project_id] = threading.RLock()
            return lock

    def _log(self, event: str, project_id: str, **fields) -> None:
        try:
            self.state.logger.project(event, project_id, **fields)
        except Exception:
            pass

    def owns_project(self, project_id: str) -> bool:
        try:
            if self.orchestrator._category(project_id) != "pentest":
                return False
            with self.db.connect() as conn:
                linked = conn.execute(
                    "SELECT 1 FROM competition_challenges WHERE project_id=%s LIMIT 1",
                    (project_id,),
                ).fetchone()
            if linked:
                return bool(self.orchestrator._competition_pentest_dispatch(project_id))
            return True
        except Exception:
            return False

    def recover(self) -> int:
        """Clear turn flags left by a previous process; worker cognition stays in its row."""
        try:
            cleared = self.service.recover_turn_flags()
            if cleared:
                self._log("worker_turn_recovered", "system", cleared=cleared)
            return cleared
        except Exception:
            return 0

    def close(self) -> None:
        self._closed = True

    def _member_names(self, project_id: str) -> list[str]:
        with self.orchestrator._lock:
            active = set(self.orchestrator._members.get(project_id, {}))
            reserved = {name for pid, name in self.orchestrator._reserved_members if pid == project_id}
        names = []
        for cfg in getattr(self.state.config, "members", []):
            name = str(getattr(cfg, "name", "") or "")
            if name and name not in active and name not in reserved:
                names.append(name)
        return names

    def dispatch(self, project_id: str) -> int:
        if self._closed or getattr(self.orchestrator, "_pentest_finished", False):
            return 0
        with self.lock_for(project_id):
            return self._operate(project_id)

    def _operate(self, project_id: str) -> int:
        orch = self.orchestrator
        if orch.lifecycle.status(project_id) != "running":
            return 0
        bootstrap = self.service.get_bootstrap(project_id)
        legacy = self.service.legacy_candidates(project_id) if bootstrap is None else []
        with self.db.connect() as conn:
            foundation_store.expire_work(conn, project_id)
            state = foundation_controller.settle(conn, project_id)
        if state.get("contract") is None:
            return 0
        if state.get("verdict") == "supported":
            orch._close_foundation(project_id)
            return 0
        if bootstrap is None:
            with orch._lock:
                extra = [{"member": name} for name in orch._members.get(project_id, {})]
            known = {item["member"] for item in legacy}
            legacy.extend(item for item in extra if item.get("member") not in known)
            if legacy:
                bootstrap = self.service.adopt_legacy(project_id, legacy)
                if bootstrap:
                    self._log("worker_legacy_adopted", project_id,
                              workers=bootstrap.get("capacity"), candidates=len(legacy))
            if bootstrap is None:
                bootstrap = self.service.bootstrap(project_id, self._member_names(project_id))
                self._log("worker_bootstrap_created", project_id,
                          capacity=bootstrap.get("capacity"), shortfall=bootstrap.get("shortfall"))
        if bootstrap.get("status") != "complete":
            try:
                self.advisor.enqueue_bootstrap(project_id)
                self.advisor.process_next(project_id)
            except Exception as exc:
                self._log("worker_bootstrap_advisor_error", project_id,
                          error=f"{type(exc).__name__}: {exc}"[:500])
                return 0
            bootstrap = self.service.get_bootstrap(project_id) or bootstrap
            if bootstrap.get("status") != "complete":
                return 0
        try:
            self.service.reconcile_outcomes(project_id)
            self.advisor.schedule_stall_requests(project_id)
            self.advisor.process_next(project_id)
        except Exception as exc:
            self._log("worker_control_error", project_id, error=f"{type(exc).__name__}: {exc}"[:500])
        started = self._launch_ready(project_id)
        self._observe(project_id)
        return started

    def _launch_ready(self, project_id: str) -> int:
        if self._closed or self.orchestrator._stop.is_set():
            return 0
        started = 0
        for state in self.service.list_states(project_id):
            if state.status != ACTIVE or state.turn_active:
                continue
            member = str(state.member or "")
            if not member:
                continue
            with self.orchestrator._lock:
                if member in self.orchestrator._members.get(project_id, {}):
                    continue
            turn = self.service.begin_turn(project_id, state.slot)
            if turn is None:
                continue
            launched = False
            try:
                launched = bool(self.orchestrator._launch_member(
                    project_id, member, f"worker:{state.slot}", "pentest", False, worker=turn)
                )
            except Exception as exc:
                self._log("worker_launch_error", project_id, slot=state.slot,
                          error=f"{type(exc).__name__}: {exc}"[:500])
            if not launched:
                try:
                    self.service.finish_turn(project_id, state.slot, turn.generation,
                                            completed=False, error="worker launch failed")
                except Exception:
                    pass
                continue
            started += 1
        return started

    def tick(self, summaries) -> None:
        if self._closed or getattr(self.orchestrator, "_pentest_finished", False):
            return
        for summary in summaries:
            if getattr(summary, "category", "") != "pentest":
                continue
            if not self.owns_project(summary.id):
                continue
            if self.orchestrator.lifecycle.status(summary.id) != "running":
                continue
            if self.orchestrator._is_parked(summary):
                continue
            try:
                self.dispatch(summary.id)
            except Exception as exc:
                self._log("worker_tick_error", summary.id,
                          error=f"{type(exc).__name__}: {exc}"[:500])

    def _observe(self, project_id: str) -> None:
        observer = self.observer
        if observer is None:
            return
        try:
            if not hasattr(observer, "tick_project"):
                observer.sync(project_id)
                return
            result = observer.tick_project(project_id) or {}
            sync = result.get("sync") or {}
            metrics = result.get("metrics") or {}
            if sync.get("initial") or sync.get("created"):
                self._log("diamond_sync", project_id,
                          revision=sync.get("revision"),
                          journal_id=sync.get("last_journal_id"),
                          created=sync.get("created"),
                          context_window=sync.get("context_window_tokens"),
                          ratio=metrics.get("ratio"))
            compacted = result.get("compacted")
            if compacted and compacted.get("status") not in (None, "skipped", "busy"):
                self._log("diamond_compaction", project_id,
                          status=compacted.get("status"),
                          revision=compacted.get("revision"),
                          watermark=compacted.get("watermark"),
                          ratio=compacted.get("ratio"),
                          elapsed_ms=compacted.get("elapsed_ms"),
                          error=str(compacted.get("error") or "")[:500])
        except diamond_observer.ContextWindowUnknown as exc:
            self._log("diamond_context_window_unknown", project_id,
                      error=f"{type(exc).__name__}: {exc}"[:500])
        except Exception as exc:
            self._log("diamond_observer_error", project_id,
                      error=f"{type(exc).__name__}: {exc}"[:500])
