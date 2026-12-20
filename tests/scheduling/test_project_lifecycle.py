"""Project lifecycle and the Member/curator surface around it.

The facade owns one lifecycle per project: a queued startup (workspace,
challenge environment, sandbox preflight, first dispatch), a capacity queue,
failure fencing that never downgrades a discovered flag, the postprocess jobs
that write a found flag out to disk, and the members and curators that run
inside that lifecycle.  These tests drive a real Orchestrator against a real
database and pin the ordering each step depends on.
"""

from __future__ import annotations

import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.core.lifecycle import Lifecycle, LifecycleError
from backend.core.orchestrator import Orchestrator
from backend.core.postprocess_store import (
    claim_next_job,
    complete_existing_job,
    complete_job,
    enqueue_postprocess,
    fail_job,
    recover_expired_jobs,
)
from backend.core.state import AppState
from backend.members.base_member import SolveResult
from backend.foundation import controller as foundation_controller
from backend.foundation import store as foundation_store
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


def _make_project(state, category="web"):
    with state.db.connect() as conn:
        pid = project_store.create_project(
            conn, "Demo", "http://target", "capture the flag", category,
        )
    return pid


def _events(state, project_id):
    return [entry["event"] for entry in state.logger.read_log("project", project_id, None)]


def test_real_orchestrator_starts_local_and_remote_tasks_with_independent_capacity(state):
    import hashlib
    import json

    from psycopg.types.json import Jsonb

    from backend.competition.fixture import FixturePlatform
    from backend.competition.service import CompetitionService
    from backend.platform.mapping import PlatformChallenge
    from tests.support.competition import FixtureOps, fixture_spec

    state.config.limits.max_concurrent_tasks = 1
    state.limiter.update_limits(max_concurrent_tasks=1)
    orch = Orchestrator(state, scripts={name: [
        {"action": "bash", "command": 'python -c "import time; time.sleep(2)"'},
        {"action": "done", "reason": "capacity fixture complete"},
    ] for name in (m.name for m in state.config.available_members())})
    state.orchestrator = orch
    spec = fixture_spec()
    digest = hashlib.sha256(
        json.dumps(spec.model_dump(mode="json"), sort_keys=True).encode(),
    ).hexdigest()
    with state.db.connect() as connection:
        connection.execute(
            """INSERT INTO workflows (id,source,name,spec_json,spec_digest,status,confirmed_digest,created_at,updated_at)
               VALUES ('capacity-workflow','fixture',%s,%s,%s,'confirmed',%s,now(),now())""",
            (spec.name, Jsonb(spec.model_dump(mode="json")), digest, digest),
        )
    workflow = {"id": "capacity-workflow", "status": "confirmed", "spec_digest": digest,
                "confirmed_digest": digest, "spec": spec}
    platform = FixturePlatform([
        PlatformChallenge(external_id="local", title="Local", category="misc", description="capacity"),
        PlatformChallenge(external_id="remote", title="Remote", category="web", description="capacity", remote=True),
    ], remote_limit=1)
    service = CompetitionService(state, platform_factory=lambda *_args: platform,
                                 ops_service=FixtureOps(state.db, workflow))
    state.competition = service
    try:
        run_id = service.start(workflow["id"], "capacity-start")["run"]["id"]
        service.tick()
        projects = {row["project_id"] for row in service.store.challenges(run_id)}
        until = time.monotonic() + 10
        while time.monotonic() < until:
            _owners = orch.active_member_owners()
            if projects.issubset({p for ps in _owners.values() for p in ps}):
                break
            time.sleep(0.02)
        _owners = orch.active_member_owners()
        assert projects.issubset({p for ps in _owners.values() for p in ps})
        assert projects.issubset(set(state.limiter.active_tasks()))
        until = time.monotonic() + 30
        remote = next(row for row in service.store.challenges(run_id) if row["external_id"] == "remote")
        seat = next(row for row in service.store.assignments(run_id, active_only=True) if row["challenge_id"] == remote["id"])
        while time.monotonic() < until:
            events = service.store.events(seat["session_id"], limit=500)
            tools = [row for row in events if row["kind"] == "tool_call"]
            if tools:
                break
            time.sleep(0.02)
        target = next(row for row in events if row["event_key"].startswith("recon:") and "target_instance" in str(row["payload"]))
        assert tools and target["sequence"] < tools[0]["sequence"]
        run = service.store.get_run(run_id)
        service.control(run_id, "stop", run["revision"])
        assert not projects.intersection(state.limiter.active_tasks())
    finally:
        service.shutdown()


@pytest.mark.parametrize("mode", ["recovered", "capacity", "sandbox_failure"])


def test_running_project_recovery_preserves_state_and_releases_failed_capacity(state, monkeypatch, mode):
    from backend.sandbox.errors import SandboxStartupError

    pid = _make_project(state)
    with state.db.connect() as connection:
        project_store.set_status(connection, pid, "running")
    orch = Orchestrator(state, max_workers=1)
    state.orchestrator = orch
    dispatched = []
    monkeypatch.setattr(orch, "_dispatch_project", dispatched.append)
    if mode == "capacity":
        monkeypatch.setattr(orch.resources, "acquire_task", lambda _pid: False)
    elif mode == "sandbox_failure":
        def fail_preflight(_pid):
            raise SandboxStartupError("daemon unavailable", operation="recovery preflight")
        monkeypatch.setattr(orch.resources, "preflight_project", fail_preflight)

    orch._startup_project_ids.add(pid)
    orch._recover_running_project(pid)

    assert not orch.startup_in_progress(pid)
    status = orch.runtime_status(pid)
    if mode == "recovered":
        assert dispatched == [pid]
        assert status["status"] == "running" and status["phase"] == "ready"
    elif mode == "capacity":
        assert dispatched == []
        assert status["phase"] == "queued_capacity"
        assert pid in orch._pending_project_ids
        assert pid not in orch._project_leases
    else:
        assert dispatched == []
        assert status["status"] == "infra_error"
        assert pid not in state.limiter.active_tasks()
        assert pid not in orch._project_leases


@pytest.mark.parametrize("status", ["running", "flag_found", "solved", "parked"])


def test_startup_failure_fences_workers_but_preserves_flag_state(state, status):
    from backend.sandbox.errors import SandboxStartupError

    pid = _make_project(state)
    with state.db.connect() as connection:
        project_store.set_status(connection, pid, status)
    orch = Orchestrator(state, max_workers=1)
    state.orchestrator = orch
    assert orch._ensure_project_lease(pid)
    orch.resources.acquire_task(pid)
    orch._mark_project_startup_failure(
        pid, SandboxStartupError("cannot start", operation="preflight"), event="startup.failed",
    )
    assert orch.runtime_status(pid)["status"] == ("infra_error" if status == "running" else status)
    assert pid not in state.limiter.active_tasks()
    assert pid not in orch._project_leases
    if status != "running":
        entries = state.logger.read_log("project", pid, None)
        preserved = [
            entry for entry in entries
            if entry["event"] == "startup.failed_flag_preserved"
        ]
        assert preserved and preserved[-1]["status"] == status


def test_start_async_ignores_a_project_under_a_stopped_run(state, monkeypatch):
    """The competition coordinator owns a challenge whose run is not running."""

    pid = _make_project(state)
    with state.db.connect() as connection:
        project_store.set_status(connection, pid, "created")
    orch = Orchestrator(state, max_workers=1)
    try:
        monkeypatch.setattr(orch, "_competition_project", lambda project_id: True)
        monkeypatch.setattr(orch, "_competition_running", lambda project_id: False)

        result = orch.start_project_async(pid)

        assert result["status"] == "created"
        assert pid not in orch._startup_project_ids
        assert orch._startup_futures.get(pid) is None
        assert orch.runtime_status(pid)["phase"] == "idle"
    finally:
        orch.shutdown()


def test_lifecycle_transitions(state):
    pid = _make_project(state)
    lc = Lifecycle(state.db)
    assert lc.status(pid) == "created"
    lc.transition(pid, "running")
    assert lc.status(pid) == "running"
    lc.transition(pid, "flag_found")
    with pytest.raises(LifecycleError):
        lc.transition(pid, "completed")


def test_lifecycle_allows_parked_round_trip(state):
    """Parking is a terminal state the scheduler may explicitly resume."""

    with state.db.connect() as conn:
        pid = project_store.create_project(
            conn, "Park round trip", "http://target", "capture the flag", "web",
        )
    lifecycle = Lifecycle(state.db)

    assert lifecycle.transition(pid, "running") == "running"
    assert lifecycle.transition(pid, "parked") == "parked"
    assert lifecycle.transition(pid, "running") == "running"
    assert lifecycle.transition(pid, "parked") == "parked"
    assert lifecycle.transition(pid, "stopped") == "stopped"


def test_ctf_project_gets_an_independent_sugilite_curator(state):
    pid = _make_project(state, "web")
    orch = Orchestrator(state, scripts={})
    try:
        curator = orch._ensure_curator(pid)
        assert curator is not None
        assert orch._curators[pid] is curator
        assert orch._ensure_curator(pid) is curator
        entries = state.logger.read_log("project", pid, None)
        assert any(
            entry["event"] == "curator_started" and entry["member"] == "sugilite"
            for entry in entries
        )
        assert "sugilite" not in {member.name for member in orch.diamond._solver_members(pid)}
    finally:
        orch._dispose_curator(pid)
        orch.shutdown()


def test_full_solve_pipeline_to_solved(state):
    """End-to-end: start -> solver -> verified Flag -> asynchronous postprocess."""

    pid = _make_project(state, "web")
    scripts = {
        member.name: [
            {"action": "bash", "command": "echo recon on web challenge"},
            {"action": "memory", "query": "web capture the flag"},
            {"action": "flag", "flag": "flag{mock_solved}",
             "description": "Captured flag via the scripted mock arc."},
        ]
        for member in state.config.available_members()
    }
    orch = Orchestrator(state, max_workers=4, scripts=scripts)
    state.orchestrator = orch
    orch.start_project(pid)
    orch.wait(pid, timeout=20)
    for _ in range(40):
        if Lifecycle(state.db).status(pid) == "solved":
            break
        time.sleep(0.1)
    status = Lifecycle(state.db).status(pid)
    assert status == "solved", f"status was {status}"
    deadline = time.monotonic() + 10
    row = None
    broadcasts = []
    while time.monotonic() < deadline:
        with state.db.connect() as conn:
            row = project_store.get_project_row(conn, pid)
            broadcasts = project_store.list_broadcasts(conn)
        if row is not None and row["postprocess_status"] == "completed":
            break
        time.sleep(0.05)
    assert row is not None
    assert row["flag"]
    assert row["wp_path"]
    assert row["postprocess_status"] == "completed"
    assert any(b.project_id == pid for b in broadcasts)
    assert Path(row["wp_path"]).exists()
    assert Path(row["wp_path"]).name == "Demo.md"
    wp_content = Path(row["wp_path"]).read_text(encoding="utf-8")
    assert "```python" in wp_content
    assert row["flag"] in wp_content
    assert "The CTF challenge is complete" not in wp_content
    assert (state.wp_export_dir / "Demo.md").is_file()
    for folder in state.logger.KINDS.values():
        assert (state.log_export_dir / folder / "Demo.jsonl").is_file()
    assert len(state.memory.all()) >= 1
    with state.db.connect() as conn:
        verdict = foundation_store.verdict(conn, pid)
    assert verdict == "supported"
    orch.shutdown()
    state.orchestrator = None


@pytest.mark.parametrize("other_project", [False, True])


def test_postprocess_claim_skips_a_project_locked_by_completion(state, other_project):
    project_id = _make_project(state)
    other_id = _make_project(state) if other_project else None
    with state.db.connect() as connection:
        enqueue_postprocess(connection, project_id)
        if other_id:
            enqueue_postprocess(connection, other_id)

    def claim():
        with state.db.connect() as connection:
            return claim_next_job(connection, "concurrent-worker")

    with ThreadPoolExecutor(max_workers=1) as executor, state.db.connect() as completion:
        completion.execute("SELECT id FROM projects WHERE id=%s FOR UPDATE", (project_id,))
        claimed = executor.submit(claim).result(timeout=5)
        assert (claimed.project_id if claimed else None) == other_id
        completion.execute("SET LOCAL lock_timeout='2s'")
        enqueue_postprocess(completion, project_id)
    with state.db.connect() as connection:
        assert connection.execute(
            "SELECT count(*) AS n FROM postprocess_jobs WHERE project_id=%s", (project_id,),
        ).fetchone()["n"] == 3


def test_expired_postprocess_recovery_skips_an_active_completion_transaction(state):
    project_id = _make_project(state)
    with state.db.connect() as connection:
        enqueue_postprocess(connection, project_id)
        stale = claim_next_job(connection, "stale-worker")
        connection.execute(
            "UPDATE postprocess_jobs SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
            (stale.id,),
        )

    def recover():
        with state.db.connect() as connection:
            return recover_expired_jobs(connection)

    with ThreadPoolExecutor(max_workers=1) as executor, state.db.connect() as completion:
        completion.execute("SELECT id FROM projects WHERE id=%s FOR UPDATE", (project_id,))
        assert executor.submit(recover).result(timeout=5) == 0
        completion.execute("SET LOCAL lock_timeout='2s'")
        enqueue_postprocess(completion, project_id)
    with state.db.connect() as connection:
        assert recover_expired_jobs(connection) == 1
        assert claim_next_job(connection, "replacement-worker").id == stale.id


def test_postprocess_worker_fencing_rejects_stale_completion(state):
    """A reclaimed postprocess job cannot be completed by its old worker."""

    pid = _make_project(state, "web")
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "solved")
        enqueue_postprocess(conn, pid)
        stale = claim_next_job(conn, "worker-old", lease_seconds=120)
        assert stale is not None
        conn.execute(
            "UPDATE postprocess_jobs SET lease_expires_at = '2000-01-01T00:00:00Z' "
            "WHERE id = %s",
            (stale.id,),
        )
        assert complete_job(conn, stale) is False
        assert complete_existing_job(
            conn, pid, stale.kind, lease_token=stale.lease_token
        ) is False
        assert fail_job(conn, stale, "late worker failure") is False
        expired = conn.execute(
            "SELECT status, locked_by, lease_token FROM postprocess_jobs WHERE id = %s",
            (stale.id,),
        ).fetchone()
        assert expired["status"] == "running"
        assert expired["locked_by"] == "worker-old"
        assert expired["lease_token"] == stale.lease_token

        assert recover_expired_jobs(conn) == 1
        replacement = claim_next_job(conn, "worker-new", lease_seconds=120)
        assert replacement is not None
        assert replacement.id == stale.id
        assert replacement.lease_token != stale.lease_token

        assert complete_job(conn, stale) is False
        row = conn.execute(
            "SELECT status, locked_by, lease_token FROM postprocess_jobs WHERE id = %s",
            (stale.id,),
        ).fetchone()
        assert row["status"] == "running"
        assert row["locked_by"] == "worker-new"
        assert row["lease_token"] == replacement.lease_token

        assert complete_job(conn, replacement) is True
        completed = conn.execute(
            "SELECT status, locked_by, lease_token, lease_expires_at "
            "FROM postprocess_jobs WHERE id = %s",
            (stale.id,),
        ).fetchone()
    assert completed == {
        "status": "completed",
        "locked_by": None,
        "lease_token": None,
        "lease_expires_at": None,
    }


def test_stop_project_leaves_durable_stopped_status(state):
    pid = _make_project(state)
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "running")
    orch = Orchestrator(state, max_workers=1)
    try:
        orch.stop_project(pid)

        assert Lifecycle(state.db).status(pid) == "stopped"
        orch._tick()
        assert Lifecycle(state.db).status(pid) == "stopped"
    finally:
        orch.shutdown()


def test_stop_project_preserves_solved_status(state):
    pid = _make_project(state)
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "running")
        project_store.set_status(conn, pid, "flag_found")
        project_store.set_status(conn, pid, "solved")
    orch = Orchestrator(state, max_workers=1)
    try:
        orch.stop_project(pid)

        assert Lifecycle(state.db).status(pid) == "solved"
    finally:
        orch.shutdown()


def test_task_slot_queue_starts_next_project_after_release(state):
    project_ids = [_make_project(state, "web") for _ in range(3)]
    state.limiter.max_concurrent_tasks = 2
    orch = Orchestrator(state, max_workers=1)
    try:
        orch._launch_member = lambda *args, **kwargs: True

        for project_id in project_ids:
            orch.start_project(project_id)

        assert Lifecycle(state.db).status(project_ids[0]) == "running"
        assert Lifecycle(state.db).status(project_ids[1]) == "running"
        assert Lifecycle(state.db).status(project_ids[2]) == "created"
        assert list(orch._pending_projects) == [project_ids[2]]

        with state.db.connect() as conn:
            project_store.set_status(conn, project_ids[0], "stopped")
        orch.stop_project(project_ids[0])
        orch._tick()

        deadline = time.time() + 2
        while Lifecycle(state.db).status(project_ids[2]) != "running" and time.time() < deadline:
            time.sleep(0.01)
        assert Lifecycle(state.db).status(project_ids[2]) == "running"
        assert state.limiter.active_tasks() == sorted(project_ids[1:])
        assert list(orch._pending_projects) == []
    finally:
        orch.shutdown()


def _stub_project_start(orch, monkeypatch, *, seats, dispatched, preferred="amber"):
    orch.state.competition_engine_owner = "seat-test-coordinator"
    monkeypatch.setattr(orch, "_competition_project", lambda project_id: True)
    monkeypatch.setattr(orch, "_competition_members", lambda project_id: set(seats))
    monkeypatch.setattr(orch, "_competition_preferred_member", lambda project_id: preferred)
    monkeypatch.setattr(
        orch, "_dispatch_project",
        lambda project_id: dispatched.append(project_id) or len(dispatched),
    )
    monkeypatch.setattr(orch.resources, "acquire_coordinated_task", lambda _pid: True)
    monkeypatch.setattr(orch.resources, "preflight_project", lambda *args, **kwargs: None)
    monkeypatch.setattr(orch, "_ensure_curator", lambda _pid: None)
    monkeypatch.setattr(orch.projects, "start_challenge_env", lambda _pid: None)


def test_project_start_dispatches_the_foundation_contract_once(state, monkeypatch):
    """Startup runs the contract's work; it never invents a legacy bootstrap."""

    pid = _make_project(state)
    with state.db.connect() as connection:
        project_store.set_status(connection, pid, "created")
    orch = Orchestrator(state, max_workers=1)
    state.orchestrator = orch
    dispatched: list[str] = []
    _stub_project_start(orch, monkeypatch, seats={"amber", "agate"}, dispatched=dispatched)
    launched: list[tuple] = []
    monkeypatch.setattr(
        orch, "_launch_member",
        lambda *args, **kwargs: launched.append(args) or True,
    )

    orch.start_project(pid)

    assert dispatched == [pid], orch.runtime_status(pid)
    assert launched == []
    assert orch.runtime_status(pid)["phase"] == "ready"


class _StoppableMember:
    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


def test_dispatch_guards_refuse_a_project_that_is_not_running(state):
    """Redispatch and recovery are no-ops once the lifecycle closed the project."""

    pid = _make_project(state, "web")
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "created")
    orch = Orchestrator(state, max_workers=1)
    try:
        with orch._lock:
            orch._startup_project_ids.add(pid)
        orch._submit_redispatch(pid)
        assert pid in orch._startup_project_ids
        assert orch._startup_futures.get(pid) is None

        orch._redispatch_project(pid)
        assert pid not in orch._startup_project_ids

        with orch._lock:
            orch._startup_project_ids.add(pid)
        orch._recover_running_project(pid)
        assert pid not in orch._startup_project_ids
        assert orch.runtime_status(pid)["phase"] == "idle"
    finally:
        with orch._lock:
            orch._startup_project_ids.discard(pid)
        orch.shutdown()



def test_stop_member_only_cancels_the_named_member(state):
    first = _make_project(state, "web")
    second = _make_project(state, "pwn")
    pearl = _StoppableMember()
    jade = _StoppableMember()
    orch = Orchestrator(state, max_workers=1)
    try:
        with orch._lock:
            orch._members[first] = {"pearl": pearl}
            orch._members[second] = {"jade": jade}

        assert orch.stop_member("pearl") is True
        assert pearl.stopped is True
        assert jade.stopped is False
        assert orch.stop_member("nobody") is False
    finally:
        with orch._lock:
            orch._members.clear()
        orch.shutdown()


def test_curator_tick_disposes_terminal_and_observes_live_projects(state):
    """The curator follows the project status, not the scheduler loop."""

    live = _make_project(state, "web")
    done = _make_project(state, "web")
    with state.db.connect() as conn:
        project_store.set_status(conn, done, "solved")

    class Curator:
        def __init__(self):
            self.observed = 0
            self.closed = False

        def observe(self):
            self.observed += 1

        def close(self):
            self.closed = True

    live_curator, done_curator, missing_curator = Curator(), Curator(), Curator()
    orch = Orchestrator(state, max_workers=1)
    try:
        with orch._lock:
            orch._curators[live] = live_curator
            orch._curators[done] = done_curator
            orch._curators["proj_missing"] = missing_curator
        with state.db.connect() as conn:
            summaries = project_store.project_summaries(conn)

        orch._tick_curators(summaries)

        assert live_curator.observed == 1 and not live_curator.closed
        assert done_curator.closed
        assert missing_curator.closed
        assert done not in orch._curators
        assert "proj_missing" not in orch._curators
    finally:
        with orch._lock:
            orch._curators.clear()
        orch.shutdown()


def test_curator_start_failure_is_logged(state, monkeypatch):
    from backend.core.orchestration import members as members_module

    pid = _make_project(state, "web")
    orch = Orchestrator(state, max_workers=1)

    def explode(*args, **kwargs):
        raise RuntimeError("no curator model configured")

    monkeypatch.setattr(members_module, "SugiliteCurator", explode)
    try:
        assert orch._ensure_curator(pid) is None
        assert pid not in orch._curators
        assert "curator_start_failed" in _events(state, pid)
    finally:
        orch.shutdown()


def test_curator_sandbox_failure_is_contained(state, monkeypatch):
    pid = _make_project(state, "web")
    orch = Orchestrator(state, max_workers=1)

    def explode(*args, **kwargs):
        raise RuntimeError("sandbox pool closed")

    monkeypatch.setattr(state.pool, "get", explode)
    try:
        assert orch._curator_sandbox(pid, "sugilite") is None
    finally:
        orch.shutdown()


def test_send_member_message_requires_a_recipient(state):
    """A message with no durable receipt must raise, not silently vanish."""

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        def no_receipts(*args, **kwargs):
            return []
        orch._publish_competition_recon = no_receipts
        with pytest.raises(ValueError, match="recipient is not an active teammate"):
            orch._send_member_message(pid, "amber", "pearl", {"message": "hi"})
    finally:
        orch.shutdown()


def test_launch_is_refused_once_the_orchestrator_is_stopping(state):
    pid = _make_project(state)
    with state.db.connect() as conn:
        work_id = foundation_store.ensure_work(conn, pid, "flag", "stop before launch")
    orch = Orchestrator(state, max_workers=1)
    try:
        orch._stop.set()

        assert orch._launch_member(pid, "jade", work_id, "web", False) is False

        with state.db.connect() as conn:
            work = foundation_store.work_row(conn, pid, work_id)
        assert work.status == "open"
        assert work.member is None
    finally:
        orch.shutdown()


def test_sugilite_is_refused_as_a_solver_on_a_curator_project(state):
    pid = _make_project(state, "web")
    with state.db.connect() as conn:
        work_id = foundation_store.ensure_work(conn, pid, "flag", "never sugilite")
    orch = Orchestrator(state, max_workers=1)
    try:
        assert orch._launch_member(pid, "sugilite", work_id, "web", False) is False
        entries = state.logger.read_log("project", pid, None)
        assert any(
            entry["event"] == "legacy_member_blocked_by_competition"
            and entry["member"] == "sugilite"
            for entry in entries
        )
    finally:
        orch.shutdown()


def test_a_seat_conflict_is_not_reported_as_missing_member_config(state, monkeypatch):
    """A Member that is busy elsewhere is a seat conflict, not bad config."""

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    try:
        monkeypatch.setattr(orch, "_competition_project", lambda project_id: True)
        monkeypatch.setattr(orch, "_competition_members", lambda project_id: {"amber"})
        monkeypatch.setattr(
            orch, "_project_active_members_locked", lambda project_id: {"amber"},
        )
        assert orch._launch_refusal_reason(pid, "amber").startswith(
            "seat conflict: amber is already running on this project"
        )
        assert "holds no active seat" in orch._launch_refusal_reason(pid, "nobody")

        monkeypatch.setattr(orch, "_competition_project", lambda project_id: False)
        monkeypatch.setattr(
            orch, "_project_active_members_locked", lambda project_id: set(),
        )
        assert "configured member is unavailable" in orch._launch_refusal_reason(
            pid, "nobody"
        )
        assert orch._launch_refusal_reason(pid, "amber").startswith(
            "member launch was refused"
        )
        with orch._lock:
            orch._reserved_members.add((pid, "jade"))
        assert orch._launch_refusal_reason(pid, "jade").startswith(
            "member start already reserved"
        )
    finally:
        orch.shutdown()

def test_dispatch_follows_the_foundation_verdict(state, monkeypatch):
    """No contract means no dispatch; a supported verdict closes the project."""

    pid = _make_project(state)
    orch = Orchestrator(state, max_workers=1)
    closed: list[str] = []
    try:
        monkeypatch.setattr(
            foundation_controller, "settle",
            lambda conn, project_id: {"contract": None, "verdict": None},
        )
        assert orch._dispatch_project(pid) == 0
        assert closed == []

        monkeypatch.setattr(
            foundation_controller, "settle",
            lambda conn, project_id: {"contract": {"id": 1}, "verdict": "supported"},
        )
        monkeypatch.setattr(
            orch, "_close_foundation",
            lambda project_id: closed.append(project_id) or True,
        )
        assert orch._dispatch_project(pid) == 0
        assert closed == [pid]
    finally:
        orch.shutdown()


def test_drain_pending_projects_schedules_recovery_for_a_running_project(state, monkeypatch):
    pid = _make_project(state)
    with state.db.connect() as conn:
        project_store.set_status(conn, pid, "running")
    orch = Orchestrator(state, max_workers=1)
    recovered: list[str] = []
    try:
        monkeypatch.setattr(orch, "_schedule_running_recovery", recovered.append)
        orch._queue_project(pid)

        orch._drain_pending_projects()

        assert recovered == [pid]
        assert list(orch._pending_projects) == []
    finally:
        orch.shutdown()


def test_launch_member_refuses_a_busy_or_unknown_member(state):
    """A Member may hold one seat per project; its reservation is also per project."""

    pid = _make_project(state)
    other = _make_project(state)
    with state.db.connect() as conn:
        work_id = foundation_store.ensure_work(conn, pid, "flag", "refuse duplicate seats")

    class BusyMember:
        def stop(self):
            pass

    orch = Orchestrator(state, max_workers=1)
    try:
        with orch._lock:
            orch._members[other] = {"jade": BusyMember()}
        # A busy name in another project's namespace is still selectable here.
        assert orch._pick_idle_member(pid, preferred=["jade"]) == "jade"
        with orch._lock:
            orch._members[pid] = {"jade": BusyMember()}
        assert orch._launch_member(pid, "jade", work_id, "web", False) is False
        assert orch._launch_member(pid, "nobody", work_id, "web", False) is False
        with orch._lock:
            orch._reserved_members.add((pid, "pearl"))
        assert orch._launch_member(pid, "pearl", work_id, "web", False) is False
    finally:
        with orch._lock:
            orch._members.clear()
            orch._reserved_members.clear()
        orch.shutdown()

def test_rotate_hands_a_stalled_seat_to_the_competition_coordinator(state, monkeypatch):
    """Compaction no-progress moves the seat instead of re-running the same Member."""

    pid = _make_project(state)
    real_db = state.db
    rotated: list[tuple] = []
    state.competition = SimpleNamespace(
        rotate_stalled_seat=(
            lambda run_id, challenge_id, assignment_id, *, reason:
            rotated.append((run_id, challenge_id, assignment_id, reason)) or True
        ),
    )

    class _Cursor:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    class _Connection:
        def execute(self, sql, params=None):
            return _Cursor({
                "assignment_id": "assignment-1",
                "run_id": "run-1",
                "challenge_id": "ch-1",
                "member": "pearl",
                "log_filename": f"{pid}.jsonl",
            })

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _Db:
        def connect(self):
            return _Connection()

    future = Future()
    future.set_result(SolveResult(status="rotate", steps=2, error_kind="compaction"))
    orch = Orchestrator(state, max_workers=1)
    try:
        monkeypatch.setattr(state, "db", _Db())
        with orch._lock:
            orch._task_index[(pid, "42")] = future

        orch._reap_finished_futures()

        assert rotated == [("run-1", "ch-1", "assignment-1", "compaction")]
        assert (pid, "42") not in orch._member_stall_counts
        entries = state.logger.read_log("project", pid, None)
        assert any(
            entry["event"] == "member_rotation_requested"
            and entry["assignment"] == "assignment-1"
            for entry in entries
        )
        assert not any(entry["event"] == "member_rotation_fallback" for entry in entries)
    finally:
        state.db = real_db
        state.competition = None
        orch.shutdown()

