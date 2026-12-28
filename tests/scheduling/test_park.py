"""Park terminal state, convergence check and the idle reaper.

A project parked by the scheduler keeps its workspace but must give up every
live resource: Members, leases and containers.  The
backend/core/orchestration/parking.py mixin writes ``projects.status`` and
``runtime_phase`` before it moves resources, cancels any startup future that
was already in flight, and schedules a tick-driven convergence check.  These
tests run that against a real database and a real Orchestrator, and pin the
``reap_idle_minutes`` scan that reclaims an idle project.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone

import pytest

from backend.core.lifecycle import Lifecycle
from backend.core.orchestrator import Orchestrator
from backend.core.state import AppState
from backend.foundation import store as foundation_store
from backend.foundation.models import OBS_EVIDENCE_RECORDED, SOURCE_TOOL
from backend.projects import store as project_store
from tests.support.config import write_mock_config

pytestmark = pytest.mark.postgres


@pytest.fixture
def state(tmp_path, monkeypatch):
    cfgdir = write_mock_config(tmp_path / "config")
    st = AppState(root=tmp_path, config_dir=cfgdir)
    st.pool.backend = "local"
    st.network.backend = "local"
    try:
        yield st
    finally:
        if st.orchestrator is not None:
            st.orchestrator.shutdown()
        st.close()


def _make_project(state, *, category="web", status="running", work=True):
    with state.db.connect() as conn:
        pid = project_store.create_project(
            conn, "Park fixture", "http://target", "capture the flag", category,
        )
        if status:
            project_store.set_status(conn, pid, status)
        if work:
            foundation_store.ensure_work(conn, pid, "flag", "keep working")
    return pid


def _age_evidence(state, project_id, *, minutes=40):
    """Back-date the newest observation so the idle reaper sees no activity."""

    with state.db.connect() as conn:
        foundation_store.record(
            conn,
            project_id,
            kind=OBS_EVIDENCE_RECORDED,
            source_kind=SOURCE_TOOL,
            payload={"summary": "stale evidence"},
            observed_at=datetime.now(timezone.utc) - timedelta(minutes=minutes),
        )


class _Member:
    """Minimal Member surface used by park: stop + the cancel event."""

    def __init__(self, name="pearl", *, stubborn=False):
        self.name = name
        self._stop = threading.Event()
        self.stopped = False
        self.stubborn = stubborn

    def stop(self):
        self.stopped = True
        if not self.stubborn:
            self._stop.set()


def _events(state, project_id):
    return [entry["event"] for entry in state.logger.read_log("project", project_id, None)]


def _lifecycle_status(state, project_id):
    return Lifecycle(state.db).status(project_id)


def test_park_project_writes_terminal_status_and_releases_everything(state):
    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        member = _Member()
        with orch._lock:
            orch._members[pid] = {member.name: member}
        assert orch._ensure_project_lease(pid) is True

        result = orch.park_project(pid, "reclaimed")

        assert result["status"] == "parked"
        assert result["previous_status"] == "running"
        assert _lifecycle_status(state, pid) == "parked"
        with state.db.connect() as conn:
            row = project_store.get_project_row(conn, pid)
        assert row["runtime_phase"] == "parked"
        assert row["runtime_error"] == "reclaimed"
        assert row["engine_owner"] is None
        assert row["lease_owner"] is None
        assert member.stopped and member._stop.is_set()
        assert pid in orch._park_settle_checks
        assert "project_parked" in _events(state, pid)
    finally:
        orch.shutdown()


def test_parked_project_routes_a_new_dispatch_through_resume(state):
    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        orch.park_project(pid, "reclaimed")
        resumed: list[str] = []
        orch.resume_project = lambda project_id: resumed.append(project_id)

        orch.start_project_async(pid)
        deadline = time.time() + 5
        while not resumed and time.time() < deadline:
            time.sleep(0.02)

        assert resumed == [pid]
        assert _lifecycle_status(state, pid) == "parked"  # the stub never flips it
    finally:
        orch.shutdown()


def test_stale_startup_future_cannot_resurrect_a_parked_project(state):
    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        stale_epoch = orch._park_epochs.get(pid, 0)
        orch.park_project(pid, "reclaimed")

        orch._run_project_startup(pid, True, stale_epoch)

        assert _lifecycle_status(state, pid) == "parked"
    finally:
        orch.shutdown()


def test_park_cancels_an_in_flight_startup_future(state):
    """A startup already submitted when the park lands must not run."""

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        future: Future = Future()
        with orch._lock:
            orch._startup_futures[pid] = future
            orch._startup_project_ids.add(pid)

        orch.park_project(pid, "reclaimed")

        assert future.cancelled()
        assert pid not in orch._startup_project_ids
        assert pid not in orch._startup_futures
    finally:
        orch.shutdown()


def test_park_from_a_stopped_status_uses_the_documented_fallback(state):
    """A park can arrive after the project was already stopped.

    ``Lifecycle`` has no stopped -> parked edge on purpose, so park writes the
    status directly; refusing the write would leave a released project under a
    live phase.
    """

    pid = _make_project(state, status="stopped")
    orch = Orchestrator(state, max_workers=1)
    try:
        result = orch.park_project(pid, "parked by operator")

        assert result["status"] == "parked"
        assert result["previous_status"] == "stopped"
        assert _lifecycle_status(state, pid) == "parked"
        with state.db.connect() as conn:
            row = project_store.get_project_row(conn, pid)
        assert row["runtime_phase"] == "parked"
        assert row["runtime_error"] == "parked by operator"
    finally:
        orch.shutdown()


def test_stop_project_closes_a_parked_project(state):
    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        orch.park_project(pid, "reclaimed")
        orch.stop_project(pid)

        assert _lifecycle_status(state, pid) == "stopped"
    finally:
        orch.shutdown()


def test_reaper_parks_a_running_project_without_live_work(state):
    pid = _make_project(state)
    _age_evidence(state, pid)
    orch = Orchestrator(state, max_workers=1)
    try:
        with state.db.connect() as conn:
            summaries = project_store.project_summaries(conn)

        orch._reap_idle_projects(summaries)

        assert _lifecycle_status(state, pid) == "parked"
        entries = [
            entry for entry in state.logger.read_log("project", pid, None)
            if entry["event"] == "project_reaped"
        ]
        assert entries and entries[-1]["idle_minutes"] >= 15
    finally:
        orch.shutdown()


def test_reaper_leaves_a_project_with_a_live_member_alone(state):
    pid = _make_project(state)
    _age_evidence(state, pid)
    orch = Orchestrator(state, max_workers=1)
    try:
        with orch._lock:
            orch._members[pid] = {"pearl": _Member()}
        with state.db.connect() as conn:
            summaries = project_store.project_summaries(conn)

        orch._reap_idle_projects(summaries)

        assert _lifecycle_status(state, pid) == "running"
    finally:
        orch.shutdown()


def test_reaper_leaves_a_starting_project_alone(state):
    """An in-flight startup outranks the idle clock."""

    starting = _make_project(state)
    _age_evidence(state, starting)
    orch = Orchestrator(state, max_workers=1)
    try:
        with orch._lock:
            orch._startup_project_ids.add(starting)
        with state.db.connect() as conn:
            summaries = project_store.project_summaries(conn)

        orch._reap_idle_projects(summaries)

        assert _lifecycle_status(state, starting) == "running"
        assert "project_reaped" not in _events(state, starting)
    finally:
        with orch._lock:
            orch._startup_project_ids.discard(starting)
        orch.shutdown()

def test_reaper_leaves_projects_without_stale_activity_alone(state):
    """Only a project with no activity for the threshold is reclaimed."""

    unobserved = _make_project(state)
    recent = _make_project(state)
    _age_evidence(state, recent, minutes=0)
    orch = Orchestrator(state, max_workers=1)
    try:
        with state.db.connect() as conn:
            summaries = project_store.project_summaries(conn)

        orch._reap_idle_projects(summaries)

        assert _lifecycle_status(state, unobserved) == "running"
        assert _lifecycle_status(state, recent) == "running"
        assert "project_reaped" not in _events(state, recent)
    finally:
        orch.shutdown()


def test_reaper_leaves_a_project_with_a_pending_task_alone(state):
    """A still-running task future keeps the project alive past the idle clock."""

    pid = _make_project(state)
    _age_evidence(state, pid)
    orch = Orchestrator(state, max_workers=1)
    try:
        pending: Future = Future()
        with orch._lock:
            orch._task_index[(pid, "42")] = pending
        with state.db.connect() as conn:
            summaries = project_store.project_summaries(conn)
        orch._reap_idle_projects(summaries)
        assert _lifecycle_status(state, pid) == "running"
        assert "project_reaped" not in _events(state, pid)
    finally:
        with orch._lock:
            orch._task_index.clear()
        orch.shutdown()


def test_park_convergence_reports_each_unsettled_signal(state):
    """The settle check must name every signal that is still live."""

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        assert orch._ensure_project_lease(pid) is True
        state.pool.get(pid, "pearl")
        pending: Future = Future()
        with orch._lock:
            orch._startup_project_ids.add(pid)
            orch._task_index[(pid, "42")] = pending

        payload = orch._park_convergence(pid)

        assert payload["project_id"] == pid
        assert payload["settled"] is False
        assert payload["startup_in_progress"] is True
        assert payload["pending_tasks"] == ["42"]
        assert payload["running_containers"] == ["pearl"]
        assert payload["active_members"] == []
    finally:
        with orch._lock:
            orch._task_index.clear()
            orch._startup_project_ids.discard(pid)
        orch.shutdown()


def test_park_convergence_detects_a_live_engine_lease(state, monkeypatch):
    """Only a fence that is still live unsettles a park."""

    pid = _make_project(state)
    real_db = state.db
    live = datetime.now(timezone.utc) + timedelta(minutes=1)

    class _Cursor:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    class _Connection:
        def __init__(self, rows):
            self.rows = list(rows)

        def execute(self, sql, params=None):
            return _Cursor(self.rows.pop(0))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _Db:
        def __init__(self):
            self.pending = [
                _Connection([{
                    "engine_owner": "engine-a",
                    "engine_lease_expires_at": live,
                }]),
                _Connection([None]),
            ]

        def connect(self):
            return self.pending.pop(0)

    orch = Orchestrator(state, max_workers=1)
    try:
        monkeypatch.setattr(state, "db", _Db())

        payload = orch._park_convergence(pid)

        assert payload["engine_lease"] is True
        assert payload["settled"] is False
    finally:
        state.db = real_db
        orch.shutdown()


def test_park_convergence_reads_a_live_engine_lease_from_the_real_row(state):
    """The row value arrives as ISO text; a live fence must still count.

    ``Database`` normalises ``timestamptz`` columns to ISO strings, so comparing
    the raw value with ``datetime.now`` raised and the guard swallowed it: the
    check reported "no lease" while one was live, and a parked project was
    settled under a running engine. This drives the real row instead of a
    scripted cursor.
    """

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        with state.db.connect() as conn:
            conn.execute(
                "UPDATE projects SET engine_owner='engine-a', engine_epoch=1, "
                "engine_lease_expires_at=now()+interval '5 minutes' WHERE id=%s",
                (pid,),
            )
            raw = conn.execute(
                "SELECT engine_lease_expires_at FROM projects WHERE id=%s", (pid,)
            ).fetchone()["engine_lease_expires_at"]

        assert isinstance(raw, str), "the cursor normalises timestamps to ISO text"

        payload = orch._park_convergence(pid)
        assert payload["engine_lease"] is True
        assert payload["settled"] is False

        with state.db.connect() as conn:
            conn.execute(
                "UPDATE projects SET engine_lease_expires_at=now()-interval '5 seconds' "
                "WHERE id=%s",
                (pid,),
            )

        expired = orch._park_convergence(pid)
        assert expired["engine_lease"] is False
        assert expired["settled"] is True
    finally:
        orch.shutdown()


def test_park_settle_check_records_success_after_thirty_seconds(state):
    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        orch.park_project(pid, "reclaimed")
        with orch._lock:
            orch._park_settle_checks[pid]["due"] = 0

        orch._process_park_settle_checks()

        settled = [
            entry for entry in state.logger.read_log("project", pid, None)
            if entry["event"] == "project_park_settled"
        ]
        assert settled and settled[-1]["settled"] is True
        assert pid not in orch._park_settle_checks
    finally:
        orch.shutdown()


def test_park_settle_check_retries_once_then_reports_failure(state):
    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        stubborn = _Member(stubborn=True)
        with orch._lock:
            orch._members[pid] = {stubborn.name: stubborn}
        orch.park_project(pid, "reclaimed")
        assert "member_join_timeout" in _events(state, pid)

        with orch._lock:
            orch._park_settle_checks[pid]["due"] = 0
        orch._process_park_settle_checks()
        assert pid in orch._park_settle_checks  # first failure schedules the retry
        with orch._lock:
            orch._park_settle_checks[pid]["due"] = 0
        orch._process_park_settle_checks()

        settled = [
            entry for entry in state.logger.read_log("project", pid, None)
            if entry["event"] == "project_park_settled"
        ]
        assert settled and settled[-1]["settled"] is False
        assert settled[-1]["attempts"] == 2
        assert pid not in orch._park_settle_checks
    finally:
        orch.shutdown()


def test_park_reports_a_pending_member_turn_as_a_join_timeout(state):
    """A Member inside a provider call must not block the park forever."""

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        stubborn = _Member(stubborn=True)
        cancelled: Future = Future()
        assert cancelled.cancel() is True
        pending: Future = Future()  # a turn that never returns
        state.config.runtime.park_join_timeout_seconds = 0.05
        with orch._lock:
            orch._members[pid] = {stubborn.name: stubborn}
            orch._futures[pid] = [cancelled, pending]

        started = time.monotonic()
        result = orch.park_project(pid, "reclaimed")

        assert time.monotonic() - started < 2
        assert result["join_timeout"] == ["pearl"]
        assert "member_join_timeout" in _events(state, pid)
    finally:
        with orch._lock:
            orch._futures.pop(pid, None)
        orch.shutdown()


def test_park_settle_check_skips_a_project_that_left_parked(state):
    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        orch.park_project(pid, "reclaimed")
        with orch._lock:
            orch._park_settle_checks[pid]["due"] = 0
        with state.db.connect() as conn:
            project_store.set_status(conn, pid, "running")

        orch._process_park_settle_checks()

        assert pid not in orch._park_settle_checks
        assert "project_park_settled" not in _events(state, pid)
    finally:
        orch.shutdown()


def test_park_settle_never_writes_a_retired_run_event(state):
    """Park evidence stays in the project log; competition run events are history."""

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        orch.park_project(pid, "reclaimed")
        with orch._lock:
            orch._park_settle_checks[pid]["due"] = 0

        orch._process_park_settle_checks()

        settled = [
            entry for entry in state.logger.read_log("project", pid, None)
            if entry["event"] == "project_park_settled"
        ]
        assert settled and settled[-1]["settled"] is True
        with state.db.connect() as conn:
            late = conn.execute(
                "SELECT 1 FROM competition_run_events "
                "WHERE kind IN ('challenge.park_settled','project.reaped')",
            ).fetchall()
        assert late == []

        # A challenge that vanished between park and settle records nothing.
        orch._record_park_settled(pid, {"challenge_id": "ch-vanished"})
        assert "project_park_settled" in _events(state, pid)
    finally:
        orch.shutdown()


def test_reconcile_resources_releases_closed_project_slots(state):
    """A task slot held by a project that is no longer active is reclaimed."""

    active = _make_project(state)
    closed = _make_project(state)
    with state.db.connect() as conn:
        project_store.set_status(conn, closed, "stopped")
    state.limiter.max_concurrent_tasks = 2
    assert state.limiter.acquire(closed) is True
    orch = Orchestrator(state, max_workers=1)
    try:
        orch._reconcile_resources()

        assert closed not in state.limiter.active_tasks()
        assert state.limiter.active_tasks() == []
        assert active not in state.limiter.active_tasks()
    finally:
        orch.shutdown()

def test_tick_does_not_redispatch_a_parked_project(state):
    pid = _make_project(state)
    scripts = {
        name: [{"action": "done", "reason": "should not start"}]
        for name in (
            "amber", "agate", "topaz", "sugilite", "aventurine",
            "pearl", "sapphire", "jade", "obsidian", "opal",
        )
    }
    orch = Orchestrator(state, max_workers=1, scripts=scripts)
    try:
        orch.park_project(pid, "reclaimed")

        orch._tick()

        with orch._lock:
            assert not orch._futures.get(pid)
            assert not orch._members.get(pid)
        assert _lifecycle_status(state, pid) == "parked"
    finally:
        orch.shutdown()


def test_parked_project_resume_transitions_status_back_to_running(state):
    pid = _make_project(state)
    state.config.runtime.sandbox_backend = "local"
    state.limiter.max_concurrent_tasks = 1
    orch = Orchestrator(state, max_workers=1)
    try:
        assert orch._ensure_project_lease(pid) is True
        assert state.limiter.acquire(pid) is True
        state.pool.get(pid, "jade")
        orch.park_project(pid, "reclaimed")
        assert _lifecycle_status(state, pid) == "parked"
        # The sandbox bootstrap is not what this test is pinning: replace it
        # with no-ops so the park -> resume state machine is exercised end to end.
        orch.projects.ensure_dirs = lambda project_id: None
        orch.projects.start_challenge_env = lambda project_id: None
        orch.resources.preflight_project = lambda project_id, env=None: None
        orch._ensure_curator = lambda project_id: None
        orch._dispatch_project = lambda project_id: None
        orch._set_runtime_phase = lambda *args, **kwargs: None

        orch.start_project_async(pid)
        deadline = time.time() + 5
        while _lifecycle_status(state, pid) != "running" and time.time() < deadline:
            time.sleep(0.02)

        assert _lifecycle_status(state, pid) == "running"
    finally:
        orch.shutdown()

