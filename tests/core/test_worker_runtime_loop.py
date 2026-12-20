from __future__ import annotations

import threading
from time import monotonic
from types import SimpleNamespace

import pytest

from backend.foundation import controller as foundation_controller
from backend.foundation import store as foundation_store
from backend.workers.runtime import WorkerRuntime
from tests.core.support import create_project, make_orchestrator


def _seed_contract(state, pid):
    with state.db.connect() as conn:
        foundation_store.create_contract(
            conn, pid,
            objective="Find the flag in the lab",
            scope="http://target.invalid",
            policy="Only test the assigned target.",
            items=[{"key": "goal:flag", "kind": "flag", "required": True,
                    "target": {"description": "Find the flag"}, "criteria": {"description": "Find the flag"}}],
        )


def _runtime_with_launcher(state, monkeypatch):
    orch = make_orchestrator(state)
    pid = create_project(state, category="pentest")
    _seed_contract(state, pid)
    calls = []

    def fake_launch(project_id, member_name, intent_id, category, is_initial, *, reserved=False, worker=None):
        assert project_id == pid
        assert category == "pentest" and is_initial is False
        assert worker is not None and intent_id == f"worker:{worker.slot}"
        calls.append((member_name, intent_id, worker))
        return True

    monkeypatch.setattr(orch, "_launch_member", fake_launch)
    return orch, orch.worker_runtime, pid, calls


@pytest.mark.postgres
def test_bootstrap_starts_three_persistent_workers_and_never_resends_initial_brief(state, monkeypatch):
    orch, runtime, pid, calls = _runtime_with_launcher(state, monkeypatch)
    assert runtime.dispatch(pid) == 3
    assert [call[0] for call in calls] == ["amber", "agate", "topaz"]
    assert [call[1] for call in calls] == ["worker:0", "worker:1", "worker:2"]
    states = runtime.service.list_states(pid)
    assert len(states) == 3
    assert all(s.phase == "EXPLORER" and s.turn_active for s in states)
    assert [s.generation for s in states] == [call[2].generation for call in calls]
    with state.db.connect() as conn:
        briefs = conn.execute("SELECT count(*) AS n FROM advisor_briefs WHERE project_id=%s", (pid,)).fetchone()["n"]
        requests = conn.execute("SELECT count(*) AS n FROM advisor_requests WHERE project_id=%s AND reason='bootstrap'", (pid,)).fetchone()["n"]
    assert briefs == 3 and requests == 1
    assert all(len(runtime.service.inbox(pid, slot)) == 1 for slot in (0, 1, 2))
    boot = runtime.service.get_bootstrap(pid)
    assert boot["status"] == "complete" and boot["capacity"] == 3 and not boot["shortfall"]
    assert boot["fallback"] is True
    # A second tick while those turns are active launches nothing and does not ask again.
    assert runtime.dispatch(pid) == 0 and len(calls) == 3
    for worker_state in states:
        finished = runtime.service.finish_turn(pid, worker_state.slot, worker_state.generation, completed=True)
        assert finished.turns_total == 1 and finished.idle_turns == 1
    assert runtime.dispatch(pid) == 3
    assert len(calls) == 6
    assert all(c[2].generation > 0 for c in calls[3:])
    with state.db.connect() as conn:
        requests = conn.execute("SELECT count(*) AS n FROM advisor_requests WHERE project_id=%s AND reason='bootstrap'", (pid,)).fetchone()["n"]
        inbox_rows = conn.execute("SELECT count(*) AS n FROM worker_inbox WHERE project_id=%s", (pid,)).fetchone()["n"]
    assert requests == 1 and inbox_rows == 3
    # Each turn started with its own state generation; a stale generation cannot complete the next turn.
    assert runtime.service.finish_turn(pid, 0, states[0].generation, completed=True) is None


@pytest.mark.postgres
def test_low_capacity_is_explicit_never_overdispatches(state, monkeypatch):
    monkeypatch.setattr(state.config.runtime, "worker_capacity", 2)
    _, runtime, pid, calls = _runtime_with_launcher(state, monkeypatch)
    assert runtime.dispatch(pid) == 2
    boot = runtime.service.get_bootstrap(pid)
    assert boot["capacity"] == 2 and boot["status"] == "complete"
    assert boot["shortfall"] and boot["shortfall"][0]["wanted"] == 3
    assert len(runtime.service.list_states(pid)) == 2
    assert len(calls) == 2


@pytest.mark.postgres
def test_worker_turn_launch_failure_releases_turn_without_starting_stalled_loop(state, monkeypatch):
    orch, runtime, pid, calls = _runtime_with_launcher(state, monkeypatch)
    def fail(*args, **kwargs):
        raise RuntimeError("launch failed")
    # Replace only after bootstrap is known to use the same function.
    monkeypatch.setattr(orch, "_launch_member", fail)
    assert runtime.dispatch(pid) == 0
    states = runtime.service.list_states(pid)
    assert all(not s.turn_active for s in states)
    assert all(s.status == "active" for s in states)
    assert all(s.generation == 2 for s in states)


@pytest.mark.postgres
def test_runtime_restart_rehydrates_state_and_does_not_bootstrap_again(state, monkeypatch):
    orch, runtime, pid, calls = _runtime_with_launcher(state, monkeypatch)
    assert runtime.dispatch(pid) == 3
    first = runtime.service.list_states(pid)
    for item in first:
        runtime.service.finish_turn(pid, item.slot, item.generation, completed=True)
    orch.worker_runtime.close()
    restarted = WorkerRuntime(orch)
    restarted.recover()
    monkeypatch.setattr(orch, "_launch_member", lambda *args, **kwargs: calls.append(args) or True)
    assert restarted.dispatch(pid) == 3
    states = restarted.service.list_states(pid)
    assert [s.slot for s in states] == [0, 1, 2]
    assert all(s.turn_active for s in states)
    with state.db.connect() as conn:
        reqs = conn.execute("SELECT count(*) AS n FROM advisor_requests WHERE project_id=%s", (pid,)).fetchone()["n"]
        boot = conn.execute("SELECT count(*) AS n FROM worker_bootstraps WHERE project_id=%s", (pid,)).fetchone()["n"]
    assert reqs == 1 and boot == 1


@pytest.mark.postgres
def test_live_legacy_work_lease_is_adopted_without_initial_brief(state, monkeypatch):
    orch = make_orchestrator(state)
    pid = create_project(state, category="pentest")
    _seed_contract(state, pid)
    with state.db.connect() as conn:
        foundation_controller.settle(conn, pid)
        work = foundation_store.open_work(conn, pid)[0]
        token = foundation_store.claim_work(
            conn, pid, work.id, "amber", lease_owner="legacy:amber:run", timeout=600,
        )
    assert token
    calls = []
    monkeypatch.setattr(orch, "_launch_member", lambda *args, **kwargs: calls.append((args, kwargs)) or True)

    runtime = orch.worker_runtime
    assert runtime.dispatch(pid) == 1
    boot = runtime.service.get_bootstrap(pid)
    assert boot["adopted"] is True and boot["capacity"] == 1 and boot["fallback"] is False
    workers = runtime.service.list_states(pid)
    assert len(workers) == 1 and workers[0].member == "amber"
    adopted = workers[0]
    assert adopted.phase == "EXPLORER" and adopted.turn_active
    assert adopted.focus_question == work.question
    assert adopted.current_work_id == work.id
    assert adopted.lease_state["lease_owner"] == "legacy:amber:run"
    assert adopted.lease_state["lease_token"] == token
    assert adopted.initial_brief_consumed_at is not None
    with state.db.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM advisor_requests WHERE project_id=%s", (pid,)).fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM advisor_briefs WHERE project_id=%s", (pid,)).fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM worker_inbox WHERE project_id=%s", (pid,)).fetchone()["n"] == 0
    assert len(calls) == 1
    # Restarting or ticking again cannot turn an adopted seat into a new run.
    runtime.close()
    restarted = WorkerRuntime(orch)
    restarted.recover()
    # A recovered worker resumes its own next turn, not a new bootstrap.
    assert restarted.dispatch(pid) == 1
    assert len(calls) == 2
    assert restarted.service.get_bootstrap(pid)["adopted"] is True


@pytest.mark.postgres
def test_worker_turn_completion_wakes_scheduler_before_the_idle_interval(state, monkeypatch):
    orch = make_orchestrator(state)
    monkeypatch.setattr(state.config.runtime, "interval", 30)
    ticks = threading.Event()
    monkeypatch.setattr(orch, "_tick", lambda: ticks.set())
    events = []

    class _Service:
        def reconcile_outcomes(self, project_id):
            events.append("reconcile")

        def finish_turn(self, *args, **kwargs):
            events.append("finish")

    class _Member:
        name = "amber"

        async def solve_async(self, *args, **kwargs):
            return None

        def stop(self):
            events.append("stop")

    monkeypatch.setattr(orch.worker_runtime, "service", _Service())
    loop = threading.Thread(target=orch._run_loop, daemon=True)
    loop.start()
    assert ticks.wait(2)
    ticks.clear()
    started = monotonic()
    try:
        orch._run_worker_turn("project", _Member(), "worker:0", "pentest", False,
                              SimpleNamespace(slot=0, generation=1))
        assert ticks.wait(2)
        assert monotonic() - started < 5
        assert events == ["reconcile", "finish", "stop"]
    finally:
        orch._stop.set()
        orch._wake.set()
        loop.join(2)
    assert not loop.is_alive()


@pytest.mark.postgres
def test_worker_turn_completion_continues_without_an_extra_scheduler_wake(state, monkeypatch):
    orch = make_orchestrator(state)
    events = []

    class _Service:
        def reconcile_outcomes(self, project_id):
            events.append("reconcile")

        def finish_turn(self, *args, **kwargs):
            events.append("finish")

    class _Member:
        name = "amber"

        async def solve_async(self, *args, **kwargs):
            return None

        def stop(self):
            events.append("stop")

    monkeypatch.setattr(orch.worker_runtime, "service", _Service())

    def dispatch(project_id):
        events.append(("dispatch", project_id))
        return 1

    monkeypatch.setattr(orch.worker_runtime, "dispatch", dispatch)
    monkeypatch.setattr(orch, "_wake", threading.Event())
    orch._run_worker_turn("project", _Member(), "worker:0", "pentest", False,
                          SimpleNamespace(slot=0, generation=1))
    assert events == ["reconcile", "finish", "stop", ("dispatch", "project")]
    assert not orch._wake.is_set()


@pytest.mark.postgres
def test_worker_turn_completion_does_not_dispatch_during_shutdown(state, monkeypatch):
    orch = make_orchestrator(state)
    events = []

    class _Service:
        def reconcile_outcomes(self, project_id):
            events.append("reconcile")

        def finish_turn(self, *args, **kwargs):
            events.append("finish")

    class _Member:
        name = "amber"

        async def solve_async(self, *args, **kwargs):
            return None

        def stop(self):
            events.append("stop")

    monkeypatch.setattr(orch.worker_runtime, "service", _Service())
    monkeypatch.setattr(orch.worker_runtime, "dispatch", lambda *args: events.append("dispatch") or 1)
    monkeypatch.setattr(orch, "_stop", threading.Event())
    orch._stop.set()
    orch._run_worker_turn("project", _Member(), "worker:0", "pentest", False,
                          SimpleNamespace(slot=0, generation=1))
    assert events == ["reconcile", "finish", "stop"]


@pytest.mark.postgres
def test_expired_legacy_work_is_adopted_by_member_without_forging_live_lease(state, monkeypatch):
    orch = make_orchestrator(state)
    pid = create_project(state, category="pentest")
    _seed_contract(state, pid)
    with state.db.connect() as conn:
        foundation_controller.settle(conn, pid)
        work = foundation_store.open_work(conn, pid)[0]
        assert foundation_store.claim_work(
            conn, pid, work.id, "amber", lease_owner="legacy:amber:old", timeout=600,
        )
        conn.execute(
            "UPDATE foundation_work SET lease_expires_at=now()-interval '5 minutes' WHERE id=%s",
            (work.id,),
        )
    calls = []
    monkeypatch.setattr(orch, "_launch_member", lambda *args, **kwargs: calls.append(args) or True)

    runtime = orch.worker_runtime
    assert runtime.dispatch(pid) == 1
    workers = runtime.service.list_states(pid)
    assert len(workers) == 1 and workers[0].member == "amber"
    adopted = workers[0]
    assert adopted.focus_question == work.question
    assert adopted.current_work_id is None and adopted.lease_state == {}
    assert adopted.initial_brief_consumed_at is not None and adopted.turn_active
    with state.db.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM advisor_requests WHERE project_id=%s", (pid,)).fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM advisor_briefs WHERE project_id=%s", (pid,)).fetchone()["n"] == 0
    assert len(calls) == 1
