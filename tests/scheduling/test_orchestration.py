"""Scheduler dispatch, member coordination and leases.

These tests drive the Orchestrator facade through the backend/core/orchestration
mixins: which work unit starts on which Member, how a finished future is reaped
and retried, how project and engine leases are claimed and lost, and how log
storms are throttled. Database-backed cases use a real AppState and PostgreSQL.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from backend.core.diamond import Diamond
from backend.core.orchestration.support import WorkLease
from backend.core.orchestrator import Orchestrator
from backend.core.state import AppState
from backend.foundation import store as foundation_store
from backend.members.base_member import SolveResult
from backend.projects import store as project_store
from tests.support.config import write_mock_config

pytestmark = pytest.mark.postgres

ALL_MEMBERS = (
    "amber", "agate", "topaz", "sugilite", "aventurine",
    "pearl", "sapphire", "jade", "obsidian", "opal",
)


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


def _make_project(state, category="web"):
    with state.db.connect() as conn:
        pid = project_store.create_project(
            conn, "Demo", "http://target", "capture the flag", category,
        )
    return pid


def _done_scripts(reason="member done"):
    return {name: [{"action": "done", "reason": reason}] for name in ALL_MEMBERS}


def _events(state, project_id):
    return [entry["event"] for entry in state.logger.read_log("project", project_id, None)]


def _wait_for_event(state, project_id, event, timeout=20.0):
    """Read the project log until ``event`` lands, then return the entries.

    Member turns close their future after the log line, but a completed future
    is not proof the file was read: poll for the event so the assertion below
    fails on a Member crash instead of on a log-flush race. The window is
    deliberately generous: the whole suite runs several workers in parallel
    (and a busy machine can be twice as slow) while this test only proves the
    event eventually arrives, not how fast.
    """

    deadline = time.monotonic() + timeout
    entries = state.logger.read_log("project", project_id, None)
    while not any(entry["event"] == event for entry in entries):
        if time.monotonic() >= deadline:
            break
        time.sleep(0.02)
        entries = state.logger.read_log("project", project_id, None)
    return entries


def test_diamond_project_dispatches_foundation_work(state):
    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    state.orchestrator = orch
    launched = []

    def capture_launch(project_id, member_name, work_id, category, is_initial):
        launched.append((project_id, member_name, str(work_id), category, is_initial))
        return True

    orch._launch_member = capture_launch
    try:
        assert orch._dispatch_project(pid) == 1
        with state.db.connect() as conn:
            work = foundation_store.open_work(conn, pid)
        assert [item.item_key for item in work] == ["flag"]
        assert launched == [(pid, "amber", str(work[0].id), "web", False)]
    finally:
        orch.shutdown()


def test_orchestrator_dispatches_open_work_units_up_to_project_cap(state):
    pid = _make_project(state, "web")
    with state.db.connect() as conn:
        first = foundation_store.ensure_work(conn, pid, "flag", "capture the flag")
        second = foundation_store.ensure_work(conn, pid, "extra:source", "audit the source")
        third = foundation_store.ensure_work(conn, pid, "extra:runtime", "inspect at runtime")
        fourth = foundation_store.ensure_work(conn, pid, "extra:overflow", "must wait for a seat")
    state.config.runtime.max_members_per_project = 3

    orch = Orchestrator(state, max_workers=4)
    launched = []

    def capture_launch(project_id, member_name, work_id, category, is_initial):
        launched.append((project_id, member_name, str(work_id), category, is_initial))
        with orch._lock:
            orch._task_index[(project_id, f"fake:{len(launched)}")] = Future()
        return True

    orch._launch_member = capture_launch
    try:
        assert orch._dispatch_project(pid) == 3
        assert launched == [
            (pid, "amber", str(first), "web", False),
            (pid, "agate", str(second), "web", False),
            (pid, "topaz", str(third), "web", False),
        ]
        assert str(fourth) not in [item[2] for item in launched]
        assert orch._dispatch_project(pid) == 0
    finally:
        orch.shutdown()


def test_orchestrator_dispatches_unclaimed_while_member_is_running(state):
    class RunningMember:
        def stop(self):
            pass

    pid = _make_project(state, "web")
    with state.db.connect() as conn:
        running = foundation_store.ensure_work(conn, pid, "flag", "capture the flag")
        waiting = foundation_store.ensure_work(conn, pid, "extra:branch", "parallel branch")
        assert foundation_store.claim_work(
            conn, pid, running, "aventurine", lease_owner="instance:test", timeout=60
        )
    state.config.runtime.max_members_per_project = 2

    orch = Orchestrator(state, max_workers=3)
    future = Future()
    with orch._lock:
        orch._members[pid] = {"aventurine": RunningMember()}
        orch._task_index[(pid, str(running))] = future
    launched = []

    def capture_launch(project_id, member_name, work_id, category, is_initial):
        launched.append((project_id, member_name, str(work_id), category, is_initial))
        return True

    orch._launch_member = capture_launch
    try:
        assert orch._project_running_future_count(pid) == 1
        assert orch._dispatch_project(pid) == 1
        assert launched == [(pid, "amber", str(waiting), "web", False)]
    finally:
        with orch._lock:
            orch._members.pop(pid, None)
            orch._task_index.clear()
        orch.shutdown()



def test_member_name_pool_is_per_project(state):
    first = _make_project(state, "web")
    second = _make_project(state, "web")
    orch = Orchestrator(state, max_workers=3)
    try:
        with orch._lock:
            orch._members[first] = {"aventurine": object()}
        assert orch._pick_idle_member(first) == "pearl"
        # the same name is still available in another project
        assert orch._pick_idle_member(second, preferred=["aventurine"]) == "aventurine"
        # a reservation is scoped to (project, name), not global
        with orch._lock:
            orch._reserved_members.add((second, "amber"))
        assert orch._pick_idle_member(second, preferred=["amber"]) != "amber"
        assert orch._pick_idle_member(first, preferred=["amber"]) == "amber"
    finally:
        with orch._lock:
            orch._members.pop(first, None)
            orch._members.pop(second, None)
            orch._reserved_members.discard((second, "amber"))
        orch.shutdown()

def test_orchestrator_picks_the_preferred_idle_member(state):
    pid = _make_project(state, "web")
    orch = Orchestrator(state, max_workers=3)
    try:
        assert orch._pick_idle_member(pid, preferred=["pearl"]) == "pearl"
        assert orch._pick_idle_member(pid, preferred=["nobody"]) == "aventurine"
        with orch._lock:
            orch._members[pid] = {"aventurine": object()}
        assert orch._pick_idle_member(pid) == "pearl"
        assert orch._pick_idle_member(pid, allowed={"jade"}) == "jade"
        # A curator project keeps Sugilite for the curator seat, never as a solver.
        assert orch._pick_idle_member(pid, allowed={"sugilite"}) is None
    finally:
        with orch._lock:
            orch._members.pop(pid, None)
        orch.shutdown()


@pytest.mark.parametrize("entry", ["start_project_async", "dispatch_project"])
def test_start_and_dispatch_launch_open_work(state, entry):
    """Both scheduler entry points converge on the same dispatch path."""

    pid = _make_project(state, "web")
    with state.db.connect() as conn:
        foundation_store.ensure_work(conn, pid, "flag", "keep working")
        project_store.set_status(conn, pid, "running")

    state.config.runtime.sandbox_backend = "local"
    state.limiter.max_concurrent_tasks = 1
    assert state.limiter.acquire(pid) is True
    state.pool.get(pid, "jade")

    orch = Orchestrator(state, max_workers=1, scripts=_done_scripts("dispatch ok"))
    try:
        assert orch._ensure_project_lease(pid) is True
        if entry == "start_project_async":
            orch.start_project_async(pid)
            deadline = time.time() + 10
            while time.time() < deadline:
                with orch._lock:
                    futures = list(orch._futures.get(pid, []))
                if futures and all(future.done() for future in futures):
                    break
                time.sleep(0.05)
            with orch._lock:
                assert orch._futures.get(pid)
        else:
            assert orch._dispatch_project(pid) == 1

        entries = _wait_for_event(state, pid, "member_done")
        assert any(
            entry["event"] == "member_done" and entry.get("member") in ALL_MEMBERS
            for entry in entries
        ), [entry["event"] for entry in entries]
    finally:
        orch.shutdown()


def test_member_assignment_claims_the_work_unit(state):
    pid = _make_project(state, "web")
    with state.db.connect() as conn:
        work_id = foundation_store.ensure_work(conn, pid, "flag", "exploit leaked source")

    orch = Orchestrator(state, max_workers=2)
    try:
        assignment = orch._record_member_assignment(pid, "topaz", work_id)
        assert assignment is not None
        assert orch._record_member_assignment(pid, "jade", work_id) is None
        with state.db.connect() as conn:
            work = foundation_store.work_row(conn, pid, work_id)
    finally:
        orch.shutdown()
    assert work.status == "claimed"
    assert work.member == "topaz"
    assert work.lease_owner == assignment[0]
    assert work.lease_token == assignment[1]
    assert work.attempts == 1


def test_orchestrator_adds_members_without_per_member_admission(state):
    pid = _make_project(state, "web")
    with state.db.connect() as conn:
        work_id = foundation_store.ensure_work(conn, pid, "flag", "launch jade")

    state.config.runtime.sandbox_backend = "local"
    state.limiter.max_concurrent_tasks = 1
    assert state.limiter.acquire(pid) is True
    state.pool.get(pid, "jade")

    orch = Orchestrator(
        state,
        max_workers=1,
        scripts={"jade": [{"action": "done", "reason": "reuse ok"}]},
    )
    try:
        launched = orch._launch_member(pid, "jade", work_id, "web", False)
        entries = _wait_for_event(state, pid, "member_done")

        assert launched is True
        assert not any(entry["event"] == "member_admission_denied" for entry in entries)
        assert any(
            entry["event"] == "member_done" and entry["member"] == "jade"
            for entry in entries
        )
    finally:
        orch.shutdown()


def test_dispatch_runs_foundation_work_without_competition_seats(state, monkeypatch):
    """A CTF project is dispatched by the ordinary scheduler, seats or not."""

    pid = _make_project(state, "pwn")
    orch = Orchestrator(state, max_workers=1)
    state.orchestrator = orch
    launched: list[tuple] = []

    def capture_launch(project_id, member_name, work_id, category, is_initial):
        launched.append((project_id, member_name, str(work_id), category, is_initial))
        return True

    monkeypatch.setattr(orch, "_launch_member", capture_launch)
    try:
        assert orch._dispatch_project(pid) == 1
        assert launched and launched[0][0] == pid
    finally:
        orch.shutdown()


def test_reap_finished_future_removes_crashed_task_index(state):
    pid = _make_project(state, "web")
    future = Future()
    future.set_exception(RuntimeError("boom"))
    orch = Orchestrator(state, max_workers=1)
    try:
        with orch._lock:
            orch._task_index[(pid, "i999")] = future

        orch._reap_finished_futures()

        with orch._lock:
            assert (pid, "i999") not in orch._task_index
        entries = state.logger.read_log("project", pid, None)
        assert any(
            entry["event"] == "member_task_crash" and entry["intent"] == "i999"
            for entry in entries
        )
    finally:
        orch.shutdown()


def test_failed_member_is_backed_off_before_same_intent_is_dispatched(state):
    pid = _make_project(state, "web")
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "running")
        work_id = foundation_store.ensure_work(conn, pid, "flag", "inspect binary")

    future = Future()
    future.set_result(
        SolveResult(
            status="failed",
            steps=4,
            error="model did not return a valid JSON action",
        )
    )
    orch = Orchestrator(state, max_workers=1)
    try:
        with orch._lock:
            orch._task_index[(pid, str(work_id))] = future

        orch._reap_finished_futures()

        key = (pid, str(work_id))
        assert orch._member_failure_counts[key] == 1
        assert orch._member_retry_not_before[key] > time.monotonic()
        assert orch._member_retry_blocked(pid, str(work_id))
        assert orch.runtime_status(pid)["phase"] == "degraded"
        entries = state.logger.read_log("project", pid, None)
        assert any(
            entry["event"] == "member_task_retry_scheduled"
            and entry["delay_seconds"] == 10
            for entry in entries
        )
    finally:
        orch.shutdown()


def test_non_retryable_member_failure_is_not_requeued(state):
    pid = _make_project(state, "web")
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "running")
        work_id = foundation_store.ensure_work(conn, pid, "flag", "invalid terminal action")

    future = Future()
    future.set_result(
        SolveResult(
            status="failed",
            steps=1,
            error="project is already solved",
            retryable=False,
            error_kind="terminal_validation",
        )
    )
    orch = Orchestrator(state, max_workers=1)
    key = (pid, str(work_id))
    try:
        with orch._lock:
            orch._task_index[key] = future
            orch._member_failure_counts[key] = 1
            orch._member_retry_not_before[key] = time.monotonic() + 60

        orch._reap_finished_futures()

        assert key not in orch._member_failure_counts
        assert key not in orch._member_retry_not_before
        entries = state.logger.read_log("project", pid, None)
        assert any(
            entry["event"] == "member_task_failed"
            and entry["error_kind"] == "terminal_validation"
            and entry["retryable"] is False
            for entry in entries
        )
        assert not any(entry["event"] == "member_task_retry_scheduled" for entry in entries)
    finally:
        orch.shutdown()


def test_repeated_stalls_defer_the_work_unit(state):
    pid = _make_project(state, "web")
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "running")
        work_id = foundation_store.ensure_work(conn, pid, "flag", "repeat a stalled scan")

    orch = Orchestrator(state, max_workers=1)
    try:
        for _ in range(orch._MAX_CONSECUTIVE_STALLS):
            with state.db.connect() as conn:
                token = foundation_store.claim_work(
                    conn, pid, work_id, "aventurine", lease_owner="instance:test", timeout=60
                )
                assert token
            with orch._lock:
                orch._work_leases[(pid, str(work_id))] = WorkLease(
                    worker="aventurine", owner="instance:test", token=token
                )
            future = Future()
            future.set_result(SolveResult(status="stalled", steps=3))
            with orch._lock:
                orch._task_index[(pid, str(work_id))] = future
            orch._reap_finished_futures()

        key = (pid, str(work_id))
        assert orch._member_stall_counts[key] == orch._MAX_CONSECUTIVE_STALLS
        assert orch._member_retry_blocked(pid, str(work_id))
        with state.db.connect() as conn:
            work = foundation_store.work_row(conn, pid, work_id)
        assert work.status == "open"
        assert work.member is None

        entries = state.logger.read_log("project", pid, None)
        assert any(
            entry["event"] == "member_intent_deferred"
            and entry["intent"] == str(work_id)
            and entry["reason"] == "repeated_stalls"
            for entry in entries
        )
    finally:
        orch.shutdown()


@pytest.mark.parametrize(
    "result, expected_event, expected_stalls, retry_scheduled",
    [
        (
            SolveResult(status="rotate", steps=2, error="compaction made no progress"),
            "member_rotation_fallback", 1, True,
        ),
        (
            SolveResult(status="exhausted", steps=5, error_kind="budget_exhausted"),
            "member_run_exhausted", 1, False,
        ),
        (
            SolveResult(status="concluded", steps=3),
            "member_task_concluded", 0, False,
        ),
        (
            SolveResult(status="done", steps=1),
            "member_task_done", 0, False,
        ),
        (
            SolveResult(status="flag", steps=2, flag="flag{scripted}"),
            "member_task_flag", 0, False,
        ),
    ],
    ids=["rotate-fallback", "exhausted", "concluded", "done", "flag"],
)


def test_member_outcomes_are_recorded(
    state, result, expected_event, expected_stalls, retry_scheduled,
):
    pid = _make_project(state, "web")
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "running")
        work_id = foundation_store.ensure_work(conn, pid, "flag", "record the outcome")

    orch = Orchestrator(state, max_workers=1)
    key = (pid, str(work_id))
    try:
        future = Future()
        future.set_result(result)
        with orch._lock:
            orch._task_index[key] = future

        orch._reap_finished_futures()

        entries = state.logger.read_log("project", pid, None)
        assert any(
            entry["event"] == expected_event and entry["intent"] == str(work_id)
            for entry in entries
        )
        assert orch._member_stall_counts.get(key, 0) == expected_stalls
        assert orch._member_retry_blocked(pid, str(work_id)) is retry_scheduled
    finally:
        orch.shutdown()


def test_run_member_closes_member_resources_when_the_task_finishes(state):
    """A finished member releases its ZeroMQ recon context on its own thread."""

    pid = _make_project(state, "misc")
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "running")

    stopped: list[bool] = []

    class FakeMember:
        name = "amber"
        deps = SimpleNamespace(competition_assignment=None)

        def stop(self) -> None:
            stopped.append(True)

        async def solve_async(self, *_args, **_kwargs):
            return SolveResult(status="done", steps=0)

    orch = Orchestrator(state, max_workers=1)
    try:
        result = orch._run_member(pid, FakeMember(), "i001", "misc", False)
    finally:
        orch.shutdown()

    assert result is not None and result.status == "done"
    assert stopped == [True]


def test_engine_lease_conflict_logging_is_rate_limited(state):
    """A stop-window engine-lease race collapses to one line per project.

    Several instances racing for the same project lease and losing used to log
    engine_lease_conflict on every tick.  The shared throttle emits the first
    loss, folds the rest into an attempt count, and tracks a second project
    independently.
    """

    pid = _make_project(state, "web")
    other = _make_project(state, "pwn")
    orch = Orchestrator(state, max_workers=1)
    try:
        for _ in range(40):
            orch._throttled_log(
                "engine_lease_conflict", pid, pid,
                requested_kind="competition", requested_owner="inst-a",
            )
        entries = [
            entry for entry in state.logger.read_log("project", pid, None)
            if entry["event"] == "engine_lease_conflict"
        ]
        assert len(entries) == 1
        assert entries[0]["attempts"] == 1

        orch._throttled_log(
            "engine_lease_conflict", other, other,
            requested_kind="competition", requested_owner="inst-a",
        )
        other_entries = [
            entry for entry in state.logger.read_log("project", other, None)
            if entry["event"] == "engine_lease_conflict"
        ]
        assert len(other_entries) == 1
    finally:
        orch.shutdown()


def test_engine_claim_conflict_is_reported_through_the_claim_path(state, monkeypatch):
    from backend.core.orchestration import leases as leases_module

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    monkeypatch.setattr(
        leases_module, "claim_engine_lease", lambda *args, **kwargs: None,
    )
    try:
        assert orch._claim_project_engine_lease(pid) is False
        assert orch._claim_project_engine_lease(pid) is False

        conflicts = [
            entry for entry in state.logger.read_log("project", pid, None)
            if entry["event"] == "engine_lease_conflict"
        ]
        assert len(conflicts) == 1
        assert conflicts[0]["requested_kind"] == "solo"
    finally:
        orch.shutdown()


def test_engine_context_is_always_solo_for_the_local_owner(state):
    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        assert orch._engine_context(pid) == ("solo", orch._engine_owner)
        assert orch._claim_project_engine_lease(pid) is True
        kind, owner, epoch = orch._engine_leases[pid]
        assert (kind, owner) == ("solo", orch._engine_owner)
        assert epoch >= 1
    finally:
        orch.shutdown()


def test_engine_lease_claim_fails_open_on_a_legacy_schema(state, monkeypatch):
    """An older schema without the engine fence columns must not block a start."""

    from psycopg.errors import UndefinedTable

    from backend.core.orchestration import leases as leases_module

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)

    def missing_columns(*args, **kwargs):
        raise UndefinedTable("projects.engine_owner does not exist")

    monkeypatch.setattr(leases_module, "claim_engine_lease", missing_columns)
    try:
        assert orch._claim_project_engine_lease(pid) is True
        assert pid not in orch._engine_leases
    finally:
        orch.shutdown()


def test_lease_loss_fences_the_project_and_releases_its_lease(state, monkeypatch):
    pid = _make_project(state)
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "running")
    stopped = _make_project(state)
    with state.db.connect() as conn:
        project_store.set_status(conn, stopped, "stopped")
    orch = Orchestrator(state, max_workers=1)
    try:
        assert orch._ensure_project_lease(pid) is True

        class Member:
            def __init__(self):
                self.stopped = False

            def stop(self):
                self.stopped = True

        member = Member()
        with orch._lock:
            orch._project_leases[stopped] = "stale-token"
            orch._members[pid] = {"pearl": member}
        monkeypatch.setattr(orch, "_claim_project_engine_lease", lambda project_id: False)

        orch._heartbeat_project_leases()

        assert member.stopped is True
        assert pid not in orch._project_leases
        assert stopped not in orch._project_leases
        assert "project_lease_lost" in _events(state, pid)
    finally:
        orch.shutdown()


def test_ensure_project_lease_releases_a_stale_task_lease(state, monkeypatch):
    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        monkeypatch.setattr(orch, "_claim_project_engine_lease", lambda project_id: False)
        with orch._lock:
            orch._project_leases[pid] = "stale-token"

        assert orch._ensure_project_lease(pid) is False

        with orch._lock:
            assert pid not in orch._project_leases
        assert pid not in orch._engine_leases
    finally:
        orch.shutdown()


def test_ensure_project_lease_releases_the_engine_lease_when_the_task_lease_is_taken(state):
    pid = _make_project(state)
    with state.db.connect() as conn:
        project_store.claim_project_lease(conn, pid, "other-instance", timeout=60)
    orch = Orchestrator(state, max_workers=1)
    try:
        assert orch._ensure_project_lease(pid) is False
        assert pid not in orch._project_leases
        assert pid not in orch._engine_leases
    finally:
        orch.shutdown()


def test_heartbeat_renews_a_stopped_project_while_its_startup_is_pending(state):
    pid = _make_project(state)
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "stopped")
    orch = Orchestrator(state, max_workers=1)
    try:
        assert orch._ensure_project_lease(pid) is True
        with orch._lock:
            token = orch._project_leases[pid]
            orch._startup_project_ids.add(pid)

        orch._heartbeat_project_leases()

        with orch._lock:
            assert orch._project_leases.get(pid) == token
        with state.db.connect() as conn:
            row = conn.execute(
                "SELECT lease_owner, lease_token FROM projects WHERE id=%s", (pid,)
            ).fetchone()
        assert row["lease_owner"] == state.instance_id
        assert row["lease_token"] == token

        with orch._lock:
            orch._startup_project_ids.discard(pid)
        orch._heartbeat_project_leases()
        with orch._lock:
            assert pid not in orch._project_leases
        with state.db.connect() as conn:
            row = conn.execute(
                "SELECT lease_owner, lease_token FROM projects WHERE id=%s", (pid,)
            ).fetchone()
        assert row["lease_owner"] is None
        assert row["lease_token"] is None
    finally:
        orch.shutdown()


def test_release_project_lease_serializes_with_a_concurrent_claim(state, monkeypatch):
    from backend.core.orchestration import leases as leases_module

    pid = _make_project(state)
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "stopped")
    orch = Orchestrator(state, max_workers=1)
    entered = threading.Event()
    allow = threading.Event()
    errors: list[BaseException] = []
    results: list[bool] = []
    release_thread = None
    claim_thread = None
    original_release = project_store.release_project_lease

    def blocking_release(connection, project_id, owner, token):
        entered.set()
        assert allow.wait(5)
        return original_release(connection, project_id, owner, token)

    monkeypatch.setattr(
        leases_module.project_store, "release_project_lease", blocking_release
    )
    try:
        assert orch._ensure_project_lease(pid) is True

        def release():
            try:
                orch._release_project_lease(pid)
            except BaseException as exc:
                errors.append(exc)

        def claim():
            try:
                results.append(orch._ensure_project_lease(pid))
            except BaseException as exc:
                errors.append(exc)

        release_thread = threading.Thread(target=release)
        release_thread.start()
        assert entered.wait(5)
        claim_thread = threading.Thread(target=claim)
        claim_thread.start()
        time.sleep(0.1)
        assert claim_thread.is_alive()
        assert results == []
        allow.set()
        release_thread.join(5)
        claim_thread.join(5)
        assert not release_thread.is_alive()
        assert not claim_thread.is_alive()
        assert errors == []
        assert results == [True]
        with orch._lock:
            assert pid in orch._project_leases
    finally:
        allow.set()
        if release_thread is not None:
            release_thread.join(5)
        if claim_thread is not None:
            claim_thread.join(5)
        orch.shutdown()


def test_assign_initial_is_gone():
    """The code-level bootstrap hand-off was removed, not renamed at the call site."""

    assert not hasattr(Diamond, "assign_initial")


def test_five_consecutive_empty_turns_hit_the_limit(state):
    pid = _make_project(state, "web")
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "running")
        work_id = foundation_store.ensure_work(conn, pid, "flag", "empty turns")
    key = (pid, str(work_id))
    orch = Orchestrator(state, max_workers=1)

    def finish(result):
        future = Future()
        future.set_result(result)
        with orch._lock:
            orch._task_index[key] = future
        orch._reap_finished_futures()

    def empty():
        return SolveResult(
            status="stalled", steps=0,
            error="empty turn: no tool action and minimal text (idle)",
            retryable=True, error_kind="empty_turn",
        )

    try:
        finish(empty())
        finish(empty())
        assert orch._member_empty_streaks[key] == 2

        finish(SolveResult(status="done", steps=1))
        assert key not in orch._member_empty_streaks

        for attempt in range(1, 5):
            finish(empty())
            assert orch._member_empty_streaks[key] == attempt

        finish(empty())
        assert key not in orch._member_empty_streaks
        entries = state.logger.read_log("project", pid, None)
        assert any(
            entry["event"] == "member_empty_turn_limit"
            and entry.get("consecutive") == 5
            for entry in entries
        )
    finally:
        orch.shutdown()
