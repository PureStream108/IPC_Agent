"""Competition service façade: submissions, closeout, instance allocation and guards.

The closeout path must be recoverable: a verification or writeup failure leaves
the submission correct and the run blocked, and a retry finishes it without
resubmitting the flag or releasing the solver early. The unit guards pin the
capacity and instance helpers and the control/rotation seams around the façade.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.competition.fixture import FixturePlatform
from backend.competition.service import CompetitionService
from backend.competition.store import CompetitionConflict
from backend.platform.mapping import PlatformChallenge
from backend.projects import store as project_store
from tests.support.competition import new_fixture_service


@pytest.mark.postgres
def test_partial_correct_keeps_solver_and_survives_closeout_recovery(tmp_path, monkeypatch):
    platform = FixturePlatform([
        PlatformChallenge(external_id="multi-flag", title="Multi flag", category="pentest", description="Two objectives"),
    ], flags={"multi-flag": "fixture-two"})
    def submit(external_id, flag):
        platform.calls.append((external_id, flag))
        final = flag == "fixture-two"
        return {"verdict": "correct", "challenge_complete": final, "correct_flag_count": 2 if final else 1,
                "total_flag_count": 2, "matched_flag_index": 1 if final else 0}
    monkeypatch.setattr(platform, "submit", submit)
    db, service, _state, _ops, workflow_id = new_fixture_service(tmp_path, platform, "multi-flag")
    try:
        run_id = service.start(workflow_id, "multi-flag-run")["run"]["id"]
        service.tick()
        challenge = service.store.challenges(run_id)[0]
        seat = service.store.assignments(run_id, active_only=True)[0]
        service.submit_candidate(run_id, challenge["id"], seat["session_id"], "fixture-one", "first objective evidence", 0)
        service.tick()
        service.tick()
        current = service.store.challenges(run_id)[0]
        assert current["state"] != "solved"
        assert current["metadata"]["flag_progress"]["correct_flag_count"] == 1
        assert service.store.assignments(run_id, active_only=True)
        with db.connect() as connection:
            assert project_store.get_project_row(connection, current["project_id"])["status"] != "solved"
        service.submit_candidate(run_id, challenge["id"], seat["session_id"], "fixture-two", "second objective evidence", 0)
        service.tick()
        assert service.store.challenges(run_id)[0]["state"] == "solved"
        assert platform.calls == [("multi-flag", "fixture-one"), ("multi-flag", "fixture-two")]
    finally:
        service.shutdown()
        db.close()

@pytest.mark.postgres
@pytest.mark.parametrize("failure_stage", ["verification", "writeup"])
def test_correct_closeout_recovers_without_resubmitting_or_releasing_early(tmp_path, monkeypatch, failure_stage):
    import backend.competition.services.submissions as service_module

    platform = FixturePlatform([
        PlatformChallenge(external_id="closeout", title="Closeout", category="misc", description="fixture"),
    ], flags={"closeout": "fixture:correct"})
    db, service, _state, _ops, workflow_id = new_fixture_service(tmp_path, platform, "closeout-fault")
    try:
        run_id = service.start(workflow_id, "closeout-fault-run")["run"]["id"]
        service.tick()
        challenge = service.store.challenges(run_id)[0]
        seat = service.store.assignments(run_id, active_only=True)[0]

        original_accept = service_module.accept_verified_flag
        original_closeout = service.store.finalize_correct_challenge

        def unavailable(*_args, **_kwargs):
            raise OSError("temporary closeout storage failure")

        def unavailable_writeup(connection, owner_run_id, challenge_id):
            original_closeout(connection, owner_run_id, challenge_id)
            raise OSError("writeup persistence failed after flag verification")

        if failure_stage == "verification":
            monkeypatch.setattr(service_module, "accept_verified_flag", unavailable)
        else:
            monkeypatch.setattr(service.store, "finalize_correct_challenge", unavailable_writeup)
        service.submit_candidate(run_id, challenge["id"], seat["session_id"], "fixture:correct", "verified evidence", 0)
        service.tick()
        assert service.store.get_run(run_id)["status"] == "blocked"
        assert service.store.assignments(run_id, active_only=True)
        with db.connect() as connection:
            submission = connection.execute("SELECT status FROM competition_submissions WHERE run_id=%s", (run_id,)).fetchone()
            assert submission["status"] == "correct"
            assert connection.execute("SELECT 1 FROM competition_wp_jobs WHERE run_id=%s", (run_id,)).fetchone() is None
            assert connection.execute("SELECT flag FROM projects WHERE id=%s", (challenge["project_id"],)).fetchone()["flag"] is None

        monkeypatch.setattr(service_module, "accept_verified_flag", original_accept)
        monkeypatch.setattr(service.store, "finalize_correct_challenge", original_closeout)
        service._process_submissions(service.store.get_run(run_id), allow_new=False)
        assert platform.calls == [("closeout", "fixture:correct")]
        assert all(row["role"] == "wp" for row in service.store.assignments(run_id, active_only=True))
        with db.connect() as connection:
            project = connection.execute("SELECT status,flag FROM projects WHERE id=%s", (challenge["project_id"],)).fetchone()
            assert project["status"] == "solved" and project["flag"] == "fixture:correct"
            assert connection.execute("SELECT count(*) AS n FROM competition_wp_jobs WHERE run_id=%s", (run_id,)).fetchone()["n"] == 1
        service._process_submissions(service.store.get_run(run_id), allow_new=False)
        assert platform.calls == [("closeout", "fixture:correct")]
    finally:
        service.shutdown()
        db.close()

@pytest.mark.postgres
def test_external_solve_refresh_releases_solver_and_instance_once(tmp_path, monkeypatch):
    item = PlatformChallenge(external_id="external", title="External", category="web", description="fixture", remote=True)
    platform = FixturePlatform([item], remote_limit=1)
    db, service, state, _ops, workflow_id = new_fixture_service(tmp_path, platform, "external-solve")
    try:
        run_id = service.start(workflow_id, "external-solve-run")["run"]["id"]
        service.tick()
        challenge = service.store.challenges(run_id)[0]
        assert service.store.assignments(run_id, active_only=True)
        assert platform.instances()
        stopped = []
        original_stop = platform.stop_instance

        def stop(external_id):
            stopped.append(external_id)
            original_stop(external_id)

        monkeypatch.setattr(platform, "stop_instance", stop)
        platform.replace_challenges([item.model_copy(update={"solved": True})])
        service.control(run_id, "refresh", service.store.get_run(run_id)["revision"])
        assert service.store.challenges(run_id)[0]["state"] == "solved"
        assert service.store.assignments(run_id, active_only=True) == []
        assert platform.instances() == []
        assert challenge["project_id"] in state.orchestrator.stopped
        service.control(run_id, "refresh", service.store.get_run(run_id)["revision"])
        assert stopped == ["external"]
        with db.connect() as connection:
            assert connection.execute("SELECT flag FROM projects WHERE id=%s", (challenge["project_id"],)).fetchone()["flag"] is None
            assert connection.execute("SELECT 1 FROM competition_wp_jobs WHERE run_id=%s", (run_id,)).fetchone() is None
    finally:
        service.shutdown()
        db.close()

@pytest.mark.postgres
def test_transient_instance_renewal_failure_preserves_target_and_generation(tmp_path):
    platform = FixturePlatform(
        [PlatformChallenge(
            external_id="rebuild-remote", title="Rebuild remote", category="web",
            description="rebuild fixture", remote=True,
        )],
        flags={"rebuild-remote": "fixture:correct"},
        remote_limit=1,
        renew_failures=1,
        rebuild_on_renew_failure=True,
    )
    db, service, _state, _ops, workflow_id = new_fixture_service(
        tmp_path, platform, "rebuild"
    )
    try:
        snapshot = service.start(workflow_id, "rebuild-run")
        run_id = snapshot["run"]["id"]
        service.tick()
        challenge = service.store.challenges(run_id)[0]
        with db.connect() as connection:
            connection.execute(
                "UPDATE competition_instances SET next_renew_at=now()-interval '1 second' WHERE challenge_id=%s",
                (challenge["id"],),
            )
        service.tick()
        current = service.store.challenges(run_id)[0]
        assert current["instance_generation"] == challenge["instance_generation"]
        assert platform.rebuilds == []
        assert platform.instances()[0]["generation"] == 1
        events = service.store.run_events(run_id)
        assert any(event["kind"] == "instance.renew_failed" for event in events)
        assert not any(event["kind"] == "instance.rebuild_requested" for event in events)
    finally:
        service.shutdown()
        db.close()

@pytest.mark.postgres
def test_submission_wrong_verdict_keeps_run_retriable(tmp_path):
    platform = FixturePlatform(
        [PlatformChallenge(
            external_id="wrong-remote", title="Wrong", category="web",
            description="wrong fixture", remote=False,
        )],
        flags={"wrong-remote": "fixture:correct"}, remote_limit=0,
    )
    db, service, _state, _ops, workflow_id = new_fixture_service(tmp_path, platform, "wrong")
    try:
        run_id = service.start(workflow_id, "wrong-run")["run"]["id"]
        service.tick()
        challenge = service.store.challenges(run_id)[0]
        seat = service.store.assignments(run_id, active_only=True)[0]
        service.submit_candidate(run_id, challenge["id"], seat["session_id"], "fixture:wrong", "wrong evidence", challenge["instance_generation"])
        service.tick()
        assert platform.calls[-1] == ("wrong-remote", "fixture:wrong")
        assert service.store.get_run(run_id)["status"] == "running"
        assert service.store.challenges(run_id)[0]["state"] == "solving"
    finally:
        service.shutdown()
        db.close()

@pytest.mark.postgres
def test_rate_limited_verdict_is_requeued_with_backoff(tmp_path):
    platform = FixturePlatform(
        [PlatformChallenge(
            external_id="rate-remote", title="Rate", category="web",
            description="rate fixture", remote=False,
        )],
        flags={"rate-remote": "fixture:correct"}, remote_limit=0,
    )
    db, service, _state, _ops, workflow_id = new_fixture_service(tmp_path, platform, "rate")
    try:
        run_id = service.start(workflow_id, "rate-run")["run"]["id"]
        service.tick()
        challenge = service.store.challenges(run_id)[0]
        seat = service.store.assignments(run_id, active_only=True)[0]
        service.submit_candidate(run_id, challenge["id"], seat["session_id"], "fixture:rate-limited", "rate evidence", challenge["instance_generation"])
        service.tick()
        with db.connect() as connection:
            row = connection.execute(
                "SELECT status FROM competition_submissions WHERE challenge_id=%s ORDER BY created_at DESC LIMIT 1",
                (challenge["id"],),
            ).fetchone()
        assert row["status"] == "queued"
    finally:
        service.shutdown()
        db.close()

@pytest.mark.postgres
def test_renewal_failure_without_rebuild_uses_delayed_retry(tmp_path):
    platform = FixturePlatform(
        [PlatformChallenge(
            external_id="retry-remote", title="Retry", category="web",
            description="retry fixture", remote=True,
        )],
        flags={"retry-remote": "fixture:correct"}, remote_limit=1,
        renew_failures=1, rebuild_on_renew_failure=False,
    )
    db, service, _state, _ops, workflow_id = new_fixture_service(tmp_path, platform, "retry")
    try:
        run_id = service.start(workflow_id, "retry-run")["run"]["id"]
        service.tick()
        challenge = service.store.challenges(run_id)[0]
        with db.connect() as connection:
            connection.execute(
                "UPDATE competition_instances SET next_renew_at=now()-interval '1 second' WHERE challenge_id=%s",
                (challenge["id"],),
            )
        service._renew_instances(service.store.get_run(run_id))
        with db.connect() as connection:
            row = connection.execute(
                "SELECT state,next_renew_at>now() AS delayed FROM competition_instances WHERE challenge_id=%s",
                (challenge["id"],),
            ).fetchone()
        assert row["state"] == "ready" and row["delayed"] is True
        assert any(event["kind"] == "instance.renew_failed" for event in service.store.run_events(run_id))
    finally:
        service.shutdown()
        db.close()

def test_quota_probe_failure_preserves_workflow_capacity():
    service = object.__new__(CompetitionService)
    service._instance_capability_warnings = set()
    events = []
    service.store = SimpleNamespace(append_run_event=lambda *args: events.append(args))

    class UnavailableQuota:
        supports_instances = True

        def instance_limit(self):
            raise ConnectionError("platform quota endpoint unavailable")

        def start_instance(self, _external_id):
            return {}

    run = {"id": "run", "limits": {}, "config_snapshot": {"workflow_spec": {"remote_instance_limit": 2}}}
    spec = run["config_snapshot"]["workflow_spec"]
    assert service._resolve_remote_limit(spec, UnavailableQuota()) == (2, "workflow.remote_instance_limit")
    assert service._resolve_remote_limit(spec, UnavailableQuota()) == (2, "workflow.remote_instance_limit")
    assert events == []

def test_redispatch_retries_when_bootstrap_markers_linger():
    service = object.__new__(CompetitionService)
    service.owner = "coordinator"
    service._starting_members = {("proj_1", "amber"), ("proj_1", "jade")}
    service._starting_projects = {"proj_1"}
    service._engine_conflicts = set()
    service._engine_epochs = {}
    service._claim_project_engine = lambda _run, _project_id: True

    class _Orchestrator:
        def __init__(self):
            self.started: list[str] = []
            self._starting: set[str] = set()

        def active_member_owners(self):
            return {}

        def startup_in_progress(self, project_id):
            return project_id in self._starting

        def start_project_async(self, project_id):
            self.started.append(project_id)
            self._starting.add(project_id)
            return {"project_id": project_id, "status": "queued"}

    orchestrator = _Orchestrator()
    service.state = SimpleNamespace(orchestrator=orchestrator)
    service.store = SimpleNamespace(
        challenges=lambda _run_id: [{"id": "challenge_1", "project_id": "proj_1"}],
        assignments=lambda _run_id, active_only=False: [
            {
                "challenge_id": "challenge_1",
                "member": "amber",
                "role": "primary",
                "lease_owner": "coordinator",
                "epoch": 1,
            },
            {
                "challenge_id": "challenge_1",
                "member": "jade",
                "role": "helper",
                "lease_owner": "coordinator",
                "epoch": 1,
            },
        ],
        append_run_event=lambda *_args, **_kwargs: None,
    )
    run = {"id": "run_1"}

    service._sync_orchestrator_assignments(run)
    assert orchestrator.started == ["proj_1"]

    orchestrator._starting.clear()
    service._sync_orchestrator_assignments(run)
    assert orchestrator.started == ["proj_1", "proj_1"]

def test_start_rejects_platform_without_submit_capability_before_persisting_run():
    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(
        config=SimpleNamespace(startup_errors=list),
    )
    service._workflow = lambda _workflow_id: {
        "id": "workflow",
        "spec": SimpleNamespace(),
        "spec_digest": "digest",
    }
    service._platform_for_workflow = lambda _workflow: SimpleNamespace(
        identity="readonly://platform",
        supports_submit=False,
        preflight=list,
    )
    service.store = SimpleNamespace(
        create_run=lambda *_args, **_kwargs: pytest.fail(
            "read-only platform must be rejected before run persistence"
        )
    )

    with pytest.raises(ValueError, match="does not support flag submission"):
        service.start("workflow", "run-key")

def test_capacity_and_instance_helpers_choose_explicit_sources_and_bounds():
    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(
        config=SimpleNamespace(limits=SimpleNamespace(max_concurrent_tasks=3)),
    )
    service._instance_capability_warnings = set()
    events = []
    service.store = SimpleNamespace(append_run_event=lambda *args: events.append(args))
    run = {
        "id": "run",
        "limits": {"remote_concurrency": 4, "max_concurrent_tasks": 2},
        "config_snapshot": {"workflow_spec": {"remote_concurrency": 2}},
    }

    class Reported:
        supports_instances = True

        def instance_limit(self):
            return 9

        def start_instance(self, _external_id):
            return {}

    assert service._remote_instance_limit(run, Reported()) == 4
    assert service._local_task_limit(run) == 2
    assert service._supports_instance_lifecycle(Reported()) is True
    assert service._supports_instance_lifecycle(SimpleNamespace(supports_instances=False)) is False
    assert service._instance_next_renewal({"ttl_seconds": 2})
    assert service._instance_next_renewal({"expires_at": "2099-01-01T00:00:00+00"})
    assert service._instance_next_renewal({"ttl_seconds": "bad"})

    fallback = {"id": "run-2", "limits": {}, "config_snapshot": {"workflow_spec": {}}}
    assert service._remote_instance_limit(fallback, Reported()) == 9
    assert service._remote_instance_limit(fallback, SimpleNamespace(supports_instances=False)) == 0
    assert events and events[-1][1] == "instance.limit_defaulted" or events == []

def test_service_control_and_limit_update_use_revision_and_wake_scheduler():
    service = object.__new__(CompetitionService)
    service._tick_lock = threading.Lock()
    service._refresh_unlocked = lambda _run_id: None
    service.wake = lambda: setattr(service, "woken", True)
    service.store = SimpleNamespace(
        get_run=lambda _run_id: {"id": "run", "revision": 2, "status": "running"},
        run_snapshot=lambda _run_id: {"run": {"id": "run"}},
        update_limits=lambda run_id, limits, revision: {"id": run_id, "revision": revision + 1},
        append_run_event=lambda *_args: None,
    )
    service._teardown_stopped_run = lambda *_args: None
    service.store.transition_run = lambda *args, **kwargs: {"id": "run", "status": "paused"}
    assert service.control("run", "refresh", 2) == {"run": {"id": "run"}}
    with pytest.raises(ValueError, match="unsupported"):
        service.control("run", "unknown", 2)
    result = service.update_limits("run", {"remote_concurrency": 2}, 2)
    assert result == {"run": {"id": "run"}}
    assert service.woken is True

    class BusyLock:
        def acquire(self, **_kwargs):
            return False
        def release(self):
            return None
    service._tick_lock = BusyLock()
    with pytest.raises(CompetitionConflict, match="20 seconds") as caught:
        service.control("run", "refresh", 2)
    assert caught.value.retry_after == 20

def test_service_pair_and_import_compatibility_seams():
    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(competition_message_handler=None)
    message = SimpleNamespace(request_id="req")
    result = service._execute_pair_message(message, object())
    assert result["status"] == "failed"
    service.state.competition_message_handler = lambda msg, cancel: {"request_id": msg.request_id, "cancelled": cancel.is_set()}
    assert service._execute_pair_message(message, SimpleNamespace(is_set=lambda: False))["request_id"] == "req"

    calls = []
    def old_importer(workflow_id, spec, ids):
        calls.append((workflow_id, ids))
        return {"imported": []}
    service._ops_service = SimpleNamespace(_import=old_importer)
    assert service._import_for_run("wf", object(), ["1"], "run") == {"imported": []}
    assert calls == [("wf", ["1"])]

class _RotationConnection:
    def __init__(self, row):
        self._row = row

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, *_args, **_kwargs):
        row = self._row
        return SimpleNamespace(fetchone=lambda: row)


def _rotation_service(idle_member):
    service = object.__new__(CompetitionService)
    service.owner = "coordinator"
    events = []
    calls = []
    service.store = SimpleNamespace(
        get_run=lambda run_id: {"id": run_id, "status": "running"},
        handoff_assignment=lambda *args, **kwargs: (
            calls.append(("handoff", args, kwargs))
            or {"member": "pearl", "epoch": 2, "challenge_id": "c1"}
        ),
        append_run_event=lambda run_id, kind, payload: events.append((kind, payload)),
    )
    service.state = SimpleNamespace(
        db=SimpleNamespace(
            connect=lambda: _RotationConnection(
                {"id": "a1", "member": "amber", "run_id": "r1", "challenge_id": "c1"}
            )
        )
    )
    service._idle_member = lambda _run: idle_member
    service._restart_seat_project = lambda run, moved: calls.append(("restart", moved))
    service._rebuild_stalled_seat = lambda run, row: calls.append(("rebuild", row)) or True
    return service, calls, events


def test_rotation_hands_the_seat_to_an_idle_member():
    service, calls, events = _rotation_service("pearl")

    assert service.rotate_stalled_seat("r1", "c1", "a1", reason="no_progress") is True
    assert ("handoff", ("a1", "pearl", "coordinator"), {"require_stalled": False}) in calls
    assert any(item[0] == "restart" for item in calls)
    assert events[0][0] == "session.rotated"
    assert events[0][1]["reason"] == "no_progress"


def test_rotation_rebuilds_when_no_idle_member_exists():
    service, calls, events = _rotation_service(None)

    assert service.rotate_stalled_seat("r1", "c1", "a1", reason="no_progress") is True
    assert any(item[0] == "rebuild" for item in calls)
    assert events[0][0] == "session.rotation_rebuilt"

def test_control_queue_is_accepted_when_tick_lock_is_busy():
    service = object.__new__(CompetitionService)

    class BusyLock:
        def acquire(self, **_kwargs):
            return False

    service._tick_lock = BusyLock()
    service.wake = lambda: setattr(service, "woken", True)
    service.store = SimpleNamespace(
        queue_control=lambda run_id, action, revision, operation_id: {
            "id": operation_id or "op", "run_id": run_id, "action": action,
            "requested_revision": revision, "status": "queued",
        },
        run_snapshot=lambda _run_id: {"run": {"id": "run"}},
    )
    result = service.control("run", "pause", 2, operation_id="op-1")
    assert result["control_operation"]["id"] == "op-1"
    assert service.woken is True

def test_control_worker_records_success_and_failure_without_holding_tick_lock():
    service = object.__new__(CompetitionService)
    service.owner = "coordinator"
    calls = []
    queue = [
        {"id": "op-1", "run_id": "run", "action": "pause", "owner": "coordinator", "epoch": 1},
        {"id": "op-2", "run_id": "run", "action": "stop", "owner": "coordinator", "epoch": 1},
    ]
    service.store = SimpleNamespace(
        claim_control=lambda _owner: queue.pop(0) if queue else None,
        get_run=lambda _run_id: {"id": "run", "revision": 2},
        finish_control=lambda operation, error=None: calls.append((operation["id"], error)) or True,
        append_run_event=lambda _run_id, kind, payload: calls.append((kind, payload)),
    )
    service._control_unlocked = lambda _run_id, action, _revision: (_ for _ in ()).throw(
        RuntimeError("fixture failure")
    ) if action == "stop" else None
    assert service._process_controls() is True
    assert calls[0] == ("op-1", None)
    assert calls[2][0] == "op-2"
    assert "fixture failure" in calls[2][1]

def test_phase_metrics_record_last_and_max_duration():
    service = object.__new__(CompetitionService)
    service.phase_metrics = {}
    assert service._phase("demo", lambda: 42) == 42
    assert service.phase_metrics["demo"]["calls"] == 1
    assert service.phase_metrics["demo"]["last_seconds"] >= 0
    assert service.phase_metrics["demo"]["max_seconds"] >= 0

def test_control_unlocked_handles_pause_resume_and_stop_branches():
    service = object.__new__(CompetitionService)
    events = []
    service.wake = lambda: events.append("wake")
    service._refresh_unlocked = lambda _run_id: events.append("refresh")
    service._stop_run_projects = lambda _run_id: events.append("projects")
    service._teardown_stopped_run = lambda *_args: events.append("teardown")
    service.store = SimpleNamespace(
        get_run=lambda _run_id: {"id": "run", "revision": 2, "status": "running"},
        transition_run=lambda *_args, **_kwargs: events.append("transition"),
        release_run_assignments=lambda _run_id: events.append("release"),
        append_run_event=lambda _run_id, kind, _payload: events.append(kind),
        run_snapshot=lambda _run_id: {"run": {"id": "run"}},
    )
    assert service._control_unlocked("run", "pause", 2) == {"run": {"id": "run"}}
    assert service._control_unlocked("run", "resume", 2) == {"run": {"id": "run"}}
    assert service._control_unlocked("run", "stop", 2) == {"run": {"id": "run"}}
    assert {"projects", "release", "teardown", "wake"}.issubset(events)

def test_control_operation_id_is_queued_even_when_lock_is_free():
    service = object.__new__(CompetitionService)
    import threading
    service._tick_lock = threading.Lock()
    service.wake = lambda: setattr(service, "woken", True)
    service.store = SimpleNamespace(
        queue_control=lambda run_id, action, revision, operation_id: {"id": operation_id, "action": action},
        run_snapshot=lambda _run_id: {"run": {"id": "run"}},
    )
    result = service.control("run", "refresh", 2, operation_id="op-2")
    assert result["control_operation"]["id"] == "op-2"
    assert service.woken is True

def test_control_worker_without_store_queue_is_a_noop():
    service = object.__new__(CompetitionService)
    service.store = SimpleNamespace()
    assert service._process_controls() is False

def test_control_unlocked_rejects_stale_revision_and_unknown_action():
    service = object.__new__(CompetitionService)
    service.store = SimpleNamespace(get_run=lambda _run_id: {"revision": 3, "status": "running"})
    import pytest
    with pytest.raises(Exception, match="stale"):
        service._control_unlocked("run", "pause", 2)
    service.store = SimpleNamespace(get_run=lambda _run_id: {"revision": 2, "status": "running"})
    with pytest.raises(ValueError, match="unsupported"):
        service._control_unlocked("run", "unknown", 2)

def test_expired_cleanup_is_claimed_once_and_marked_done():
    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(orchestrator=None, db=None)
    service.store = SimpleNamespace(
        challenges=lambda _run_id: [{"id": "challenge", "state": "expired", "project_id": None}],
        append_run_event=lambda *_args, **_kwargs: None,
    )
    service._platform_for_run = lambda _run: object()
    service._instance_ready = lambda _challenge_id: False
    calls = []

    class Connection:
        def execute(self, sql, params=()):
            calls.append((sql, params))
            return SimpleNamespace(fetchone=lambda: {"id": "challenge"})

    class DB:
        def connect(self):
            class Context:
                def __enter__(self): return Connection()
                def __exit__(self, *_args): return None
            return Context()

    service.state.db = DB()
    service._stop_expired_challenges({"id": "run"})
    assert len(calls) == 2
    assert "expiry_cleanup_state" in calls[0][0]
    assert "done" in str(calls[1][1])

def test_expired_cleanup_skips_a_claim_already_owned_by_another_tick():
    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(orchestrator=None, db=None)
    service.store = SimpleNamespace(
        challenges=lambda _run_id: [{"id": "challenge", "state": "expired", "project_id": None}],
        append_run_event=lambda *_args, **_kwargs: None,
    )
    service._platform_for_run = lambda _run: object()
    service._instance_ready = lambda _challenge_id: False

    calls = []

    class DB:
        def connect(self):
            class Context:
                def __enter__(self):
                    return SimpleNamespace(
                        execute=lambda sql, *_args, **_kwargs: (
                            calls.append(sql), SimpleNamespace(fetchone=lambda: None)
                        )[1]
                    )

                def __exit__(self, *_args): return None
            return Context()

    service.state.db = DB()
    service._stop_expired_challenges({"id": "run"})
    assert len(calls) == 1, "a claimed tick must not run the loser's cleanup"
    assert "expiry_cleanup_state" in calls[0]

def test_instance_entry_publish_is_deduplicated_per_assignment_generation():
    service = object.__new__(CompetitionService)
    service._published_instance_entries = set()
    published = []
    service.publish_recon = lambda message: published.append(message)
    service.store = SimpleNamespace(
        assignments=lambda _run_id, active_only=True: [{
            "challenge_id": "challenge", "session_id": "session", "member": "amber",
            "role": "primary", "epoch": 2,
        }],
    )
    service.state = SimpleNamespace(db=None)

    class Connection:
        def execute(self, _sql, _params=()):
            return SimpleNamespace(fetchall=lambda: [{
                "challenge_id": "challenge", "external_id": "1244",
                "metadata": {"entry": "10.0.0.1:31337"}, "instance_generation": 3,
            }])

    class DB:
        def connect(self):
            class Context:
                def __enter__(self): return Connection()
                def __exit__(self, *_args): return None
            return Context()

    service.state.db = DB()
    service._publish_instance_entries({"id": "run"})
    service._publish_instance_entries({"id": "run"})
    assert len(published) == 1
    assert published[0].payload["instance_generation"] == 3

def test_instance_entry_publish_skips_missing_entry_and_wp_and_records_publish_failure():
    service = object.__new__(CompetitionService)
    service._published_instance_entries = set()
    events = []
    service.publish_recon = lambda _message: (_ for _ in ()).throw(RuntimeError("bus down"))
    service.store = SimpleNamespace(
        assignments=lambda _run_id, active_only=True: [
            {"challenge_id": "missing", "session_id": "s1", "member": "amber", "role": "primary", "epoch": 1},
            {"challenge_id": "wp", "session_id": "s2", "member": "topaz", "role": "wp", "epoch": 1},
            {"challenge_id": "good", "session_id": "s3", "member": "agate", "role": "primary", "epoch": 1},
        ],
        append_run_event=lambda _run, kind, payload: events.append((kind, payload)),
    )
    service.state = SimpleNamespace(db=None)

    class DB:
        def connect(self):
            class Context:
                def __enter__(self):
                    return SimpleNamespace(execute=lambda *_args, **_kwargs: SimpleNamespace(fetchall=lambda: [
                        {"challenge_id": "missing", "external_id": "1", "metadata": {}, "instance_generation": 1},
                        {"challenge_id": "wp", "external_id": "2", "metadata": {"entry": "x"}, "instance_generation": 1},
                        {"challenge_id": "good", "external_id": "3", "metadata": {"entry": "x"}, "instance_generation": 1},
                    ]))
                def __exit__(self, *_args): return None
            return Context()
    service.state.db = DB()
    service._publish_instance_entries({"id": "run"})
    assert events and events[-1][0] == "instance.entry_publish_failed"

def test_renewal_transient_retry_and_non_dict_success_paths():
    class DB:
        def connect(self):
            class Context:
                def __enter__(self):
                    return SimpleNamespace(execute=lambda sql, _params=(): SimpleNamespace(
                        fetchall=lambda: [{"challenge_id": "c", "external_id": "3"}] if "SELECT * FROM competition_instances" in sql else [],
                    ))
                def __exit__(self, *_args): return None
            return Context()

    state = SimpleNamespace(db=DB())
    service = object.__new__(CompetitionService)
    service.state = state
    service.store = SimpleNamespace(append_run_event=lambda *_args: None)
    class Failing:
        def renew_instance(self, _external_id):
            error = RuntimeError("temporary")
            error.retry_after = "bad"
            raise error
    service._platform_for_run = lambda _run: Failing()
    service._renew_instances({"id": "run"})

    class NonDict:
        def renew_instance(self, _external_id): return "renewed"
    service._platform_for_run = lambda _run: NonDict()
    service._renew_instances({"id": "run"})

def test_instance_lifecycle_without_platform_support_returns_false():
    service = object.__new__(CompetitionService)
    service._platform_for_run = lambda _run: SimpleNamespace(supports_instances=False)
    assert service._start_instance({"id": "run"}, {"id": "c", "external_id": "3"}) is False

def test_renewal_schedule_uses_explicit_margin():
    now = datetime.now(timezone.utc)
    due = CompetitionService._instance_next_renewal({
        "expires_at": (now + timedelta(seconds=600)).isoformat(), "renew_before_seconds": 300,
    })
    assert 250 <= (due - now).total_seconds() <= 350

def test_expire_at_competition_end_updates_unfinished_challenges():
    service = object.__new__(CompetitionService)
    calls = []
    class DB:
        def connect(self):
            class Context:
                def __enter__(self):
                    return SimpleNamespace(execute=lambda sql, params=(): calls.append((sql, params)))
                def __exit__(self, *_args): return None
            return Context()
    service.state = SimpleNamespace(db=DB())
    service._expire_at_competition_end({"id": "run", "config_snapshot": {"workflow_spec": {"ends_at": "2000-01-01T00:00:00+00:00"}}})
    assert calls and "state='expired'" in calls[0][0]

def test_start_instance_ready_result_persists_metadata_and_bumps_generation():
    service = object.__new__(CompetitionService)
    service.store = SimpleNamespace(append_run_event=lambda *_args: None)
    service.state = SimpleNamespace(db=None)
    class Platform:
        supports_instances = True
        def start_instance(self, _external_id): return {"state": "ready", "entry": "10.0.0.1:31337", "renew_after": 300}
    service._platform_for_run = lambda _run: Platform()
    calls = []
    class DB:
        def connect(self):
            class Context:
                def __enter__(self):
                    return SimpleNamespace(execute=lambda sql, params=(): (calls.append((sql, params)) or SimpleNamespace(fetchone=lambda: None)))
                def __exit__(self, *_args): return None
            return Context()
    service.state.db = DB()
    assert service._start_instance({"id": "run"}, {"id": "c", "external_id": "3"}) is True
    assert len(calls) == 3
    assert "instance_generation=instance_generation+1" in calls[2][0]

def test_start_instance_pending_result_is_recorded_without_admission():
    service = object.__new__(CompetitionService)
    events = []
    service.store = SimpleNamespace(append_run_event=lambda _run, kind, payload: events.append((kind, payload)))
    service.state = SimpleNamespace(db=None)
    class Platform:
        supports_instances = True
        def start_instance(self, _external_id): return {"state": "pending", "entry": ""}
    service._platform_for_run = lambda _run: Platform()
    class DB:
        def connect(self):
            class Context:
                def __enter__(self): return SimpleNamespace(execute=lambda *_args, **_kwargs: SimpleNamespace(fetchone=lambda: None))
                def __exit__(self, *_args): return None
            return Context()
    service.state.db = DB()
    assert service._start_instance({"id": "run"}, {"id": "c", "external_id": "3"}) is False
    assert events[-1][0] == "instance.start_pending"

def test_start_instance_failure_records_expired_repair():
    service = object.__new__(CompetitionService)
    events = []
    service.store = SimpleNamespace(append_run_event=lambda _run, kind, payload: events.append((kind, payload)))
    service.state = SimpleNamespace(db=None)
    class Platform:
        supports_instances = True
        def start_instance(self, _external_id): raise RuntimeError("platform unavailable")
    service._platform_for_run = lambda _run: Platform()
    class DB:
        def connect(self):
            class Context:
                def __enter__(self): return SimpleNamespace(execute=lambda *_args, **_kwargs: SimpleNamespace(fetchone=lambda: None))
                def __exit__(self, *_args): return None
            return Context()
    service.state.db = DB()
    assert service._start_instance({"id": "run"}, {"id": "c", "external_id": "3"}) is False
    assert events[-1][0] == "instance.start_failed"

def test_start_instance_respects_existing_ready_and_deferred_expired_records():
    service = object.__new__(CompetitionService)
    service.store = SimpleNamespace(append_run_event=lambda *_args: None)
    service.state = SimpleNamespace(db=None)
    class Platform:
        supports_instances = True
        def start_instance(self, _external_id): raise AssertionError("must not start")
    service._platform_for_run = lambda _run: Platform()
    class DB:
        def __init__(self, row): self.row = row
        def connect(self):
            row = self.row
            class Context:
                def __enter__(self): return SimpleNamespace(execute=lambda *_args, **_kwargs: SimpleNamespace(fetchone=lambda: row))
                def __exit__(self, *_args): return None
            return Context()
    service.state.db = DB({"state": "ready", "metadata": {}})
    assert service._start_instance({"id": "run"}, {"id": "c", "external_id": "3"}) is True
    service.state.db = DB({"state": "expired", "metadata": {"repair_after": "2099-01-01T00:00:00+00:00"}})
    assert service._start_instance({"id": "run"}, {"id": "c", "external_id": "3"}) is False

def test_capacity_helpers_record_default_and_parse_mutable_limits():
    service = object.__new__(CompetitionService)
    service._instance_capability_warnings = set()
    events = []
    service.store = SimpleNamespace(append_run_event=lambda *args: events.append(args))
    service.state = SimpleNamespace(config=SimpleNamespace(limits=SimpleNamespace(max_concurrent_tasks=7)))
    platform = SimpleNamespace(supports_instances=True, instance_limit=lambda: None, start_instance=lambda _id: {})
    run = {"id": "run", "limits": '{"max_concurrent_tasks": "bad"}', "config_snapshot": {"workflow_spec": {}}}
    assert service._remote_instance_limit(run, platform) == 1
    assert service._remote_instance_limit(run, platform) == 1
    assert events and events[0][1] == "instance.limit_defaulted"
    assert service._local_task_limit(run) == 7
    assert service._local_task_limit({"limits": {"max_concurrent_tasks": 3}}) == 3

def test_renewal_helper_ignores_malformed_expiry_and_uses_default():
    service = object.__new__(CompetitionService)
    before = datetime.now(timezone.utc)
    result = service._instance_next_renewal({"expires_at": "not-a-date"}, default_seconds=17)
    assert 10 <= (result - before).total_seconds() <= 25
    assert service._resolve_remote_limit({"remote_instance_limit": 2}, SimpleNamespace(supports_instances=False)) == (2, "workflow.remote_instance_limit")
    value = datetime.now(timezone.utc)
    assert CompetitionService._instance_next_renewal({"expires_at": value}).tzinfo is not None


@pytest.mark.postgres
def test_wrong_flag_triggers_competition_review_and_correct_does_not(tmp_path):
    platform = FixturePlatform(
        [PlatformChallenge(
            external_id="review-flag", title="Review", category="misc",
            description="review fixture", remote=False,
        )],
        flags={"review-flag": "fixture:correct"}, remote_limit=0,
    )
    db, service, _state, _ops, workflow_id = new_fixture_service(
        tmp_path, platform, "review-flag"
    )
    try:
        run_id = service.start(workflow_id, "review-flag-run")["run"]["id"]
        service.tick()
        challenge = service.store.challenges(run_id)[0]
        seat = service.store.assignments(run_id, active_only=True)[0]
        service.submit_candidate(
            run_id, challenge["id"], seat["session_id"],
            "fixture:wrong", "wrong evidence", challenge["instance_generation"],
        )
        service.tick()

        current = service.store.challenges(run_id)[0]
        assert current["state"] == "solving"
        assert current["wrong_count"] == 1
        assert service.store.get_run(run_id)["status"] == "running"

        events = [e for e in service.store.run_events(run_id)
                  if e["kind"] == "competition_review_triggered"]
        assert len(events) == 1
        assert events[0]["payload"]["challenge_id"] == challenge["id"]
        assert events[0]["payload"]["wrong_count"] == 1
        assert events[0]["payload"]["verdict"] == "wrong"
        assert events[0]["payload"]["plan_id"]

        with db.connect() as connection:
            plans = connection.execute(
                "SELECT * FROM competition_plans WHERE challenge_id=%s ORDER BY seq",
                (challenge["id"],),
            ).fetchall()
            hint = connection.execute(
                "SELECT payload FROM foundation_observations WHERE project_id=%s "
                "AND kind='operator_hint' ORDER BY id DESC LIMIT 1",
                (challenge["project_id"],),
            ).fetchone()
        assert len(plans) == 1
        assert plans[0]["source"] == "policy"
        assert plans[0]["evidence"]["review"] == "wrong_flag"
        assert "复核" in plans[0]["directions"][0]
        assert hint is not None
        assert "FLAG 复核" in hint["payload"]["content"]
        assert "fixture:wrong" in hint["payload"]["content"]

        with db.connect() as connection:
            connection.execute(
                "UPDATE competition_challenges SET next_submission_at=now()-interval '1 second' "
                "WHERE id=%s",
                (challenge["id"],),
            )
        service.submit_candidate(
            run_id, challenge["id"], seat["session_id"],
            "fixture:correct", "correct evidence", challenge["instance_generation"],
        )
        service.tick()
        assert service.store.challenges(run_id)[0]["state"] == "solved"
        assert len([e for e in service.store.run_events(run_id)
                    if e["kind"] == "competition_review_triggered"]) == 1
    finally:
        service.shutdown()
        db.close()


@pytest.mark.postgres
def test_queried_wrong_verdict_also_triggers_competition_review(tmp_path):
    platform = FixturePlatform(
        [PlatformChallenge(
            external_id="queried-wrong", title="Queried wrong", category="misc",
            description="queried wrong fixture", remote=False,
        )],
        flags={"queried-wrong": "fixture:correct"}, remote_limit=0,
    )
    db, service, _state, _ops, workflow_id = new_fixture_service(
        tmp_path, platform, "queried-wrong"
    )
    try:
        run_id = service.start(workflow_id, "queried-wrong-run")["run"]["id"]
        service.tick()
        challenge = service.store.challenges(run_id)[0]
        seat = service.store.assignments(run_id, active_only=True)[0]
        service.submit_candidate(
            run_id, challenge["id"], seat["session_id"],
            "fixture:pending:wrong", "pending evidence",
            challenge["instance_generation"],
        )
        service.tick()
        service.tick()

        assert service.store.challenges(run_id)[0]["wrong_count"] == 1
        events = [e for e in service.store.run_events(run_id)
                  if e["kind"] == "competition_review_triggered"]
        assert len(events) == 1
        assert events[0]["payload"]["verdict"] == "wrong"
        assert "queried" in events[0]["payload"]["reason"]
        with db.connect() as connection:
            plans = connection.execute(
                "SELECT count(*) AS n FROM competition_plans WHERE challenge_id=%s",
                (challenge["id"],),
            ).fetchone()
        assert plans["n"] == 1
    finally:
        service.shutdown()
        db.close()
