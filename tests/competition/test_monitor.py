"""Competition oversight: the platform watcher and the read-only run monitor.

A run imports every challenge it discovers on each sync, so the watcher's only
window is "no run exists yet": it must start exactly one run, must not select a
subset (a selected run ignores later releases), and must not resurrect a run
while another is active. The monitor observes a live run read-only and exports
redacted evidence.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.competition.watcher import PlatformWatcher
from backend.ops.models import PlatformWorkflowSpec
from backend.platform.mapping import PlatformChallenge
from scripts import monitor_real_competition as monitor

BASE = datetime(2026, 10, 14, tzinfo=timezone.utc)


def at(seconds):
    return BASE + timedelta(seconds=seconds)


def snapshot():
    return {
        "challenges": [{"id": "c1", "external_id": "1", "project_id": "p1", "state": "solved",
                        "metadata": {"category": "web", "ready_at": at(0).isoformat()}, "first_assigned_at": at(2)}],
        "assignment_rows": [{"session_id": "s1", "challenge_id": "c1", "role": "primary", "released_at": at(10)}],
        "submission_rows": [{"id": "f1", "challenge_id": "c1", "status": "correct", "created_at": at(4), "submitted_at": at(5), "candidate": "private-answer"}],
        "wp_jobs": [{"challenge_id": "c1", "status": "done", "attempts": 1}],
        "instance_rows": [], "messages": {"total": 0, "backlog": 0, "member_messages": 0},
        "agent_sessions": [], "events": [], "agent_events": [],
    }


def event(kind, seconds, **payload):
    return {"kind": kind, "created_at": at(seconds), "payload": payload}


def test_selection_is_exact_unique_unsolved_and_covers_categories():
    challenges = [{"external_id": str(i), "category": monitor.REQUIRED_CATEGORIES[i % 6], "solved": False}
                  for i in range(24)]
    challenges.append({**challenges[0]})
    challenges.append({"external_id": "solved", "category": "web", "solved": True})
    selected = monitor.choose_challenges(challenges)
    assert len(selected) == len(set(selected)) == 20
    assert "solved" not in selected
    with pytest.raises(RuntimeError, match="unsolved ai"):
        monitor.choose_challenges([row for row in challenges if row["category"] != "ai"])
    with pytest.raises(RuntimeError, match="unique unsolved"):
        monitor.choose_challenges(challenges[:7])


def test_redaction_handles_nested_native_messages_and_known_nonstandard_flags(tmp_path):
    report = {"run_id": "run", "status": "finished", "latency": {},
              "logs": [{"content": json.dumps({"flag": "nonstandard-answer", "api_key": "provider-key"})},
                       {"text": "URL https://user:secret@host/?token=abc and private-answer and flag{hidden}"}],
              "final_resources": {}, "anomalies": [], "recoveries": []}
    paths = monitor.export_report(report, tmp_path, ("provider-key", "private-answer"))
    for path in paths:
        content = path.read_text(encoding="utf-8")
        for secret in ("nonstandard-answer", "provider-key", "private-answer", "hidden", "token=abc", "user:secret"):
            assert secret not in content
    exported = json.loads(paths[0].read_text(encoding="utf-8"))
    assert exported["status"] == "finished"
    assert json.loads((tmp_path / "real_competition_run.json").read_text(encoding="utf-8")) == exported
    assert (tmp_path / "real_competition_run.md").is_file()
    with pytest.raises(ValueError, match="run id"):
        monitor.export_report({"run_id": "../escape"}, tmp_path)


def test_concurrent_timings_match_session_call_and_submission_ids():
    data = snapshot()
    data["submission_rows"].append({"id": "f2", "challenge_id": "c1", "status": "correct", "submitted_at": at(50)})
    run_events = [event("assignment.started", 2, challenge_id="c1", session_id="s1"),
                  event("member.started", 3, challenge_id="c1", session_id="s1"),
                  event("submission.verdict", 8, submission_id="f1"),
                  event("submission.verdict", 51, submission_id="f2")]
    agent_events = [
        {**event("tool_call", 4, id="same", name="mcp_tool"), "session_id": "s1"},
        {**event("tool_call", 100, id="same", name="mcp_tool"), "session_id": "s2"},
        {**event("tool_result", 6, id="same", message={"content": '{"status":"ok"}'}), "session_id": "s1"},
        {**event("tool_result", 107, id="same", message={"content": '{"error":"failed"}'}), "session_id": "s2"},
    ]
    measured = monitor.metrics(data, run_events, agent_events, [], [])
    assert measured["latency"]["flag_submit_to_verdict"] == {"count": 2, "p50": 2.0, "p95": 2.9, "max": 3.0}
    assert measured["latency"]["mcp_call_to_result"]["max"] == 7.0
    assert measured["latency"]["assignment_to_member_start"]["p50"] == 1.0
    assert measured["mcp"]["error_rate"] == 0.5
    assert measured["latency"]["provider_time_to_first_response"]["count"] == 0


def test_lowering_capacity_grandfathers_existing_instances_and_checks_new_admission():
    events = [event("instance.started", 1, challenge_id="a"), event("instance.started", 2, challenge_id="b"),
              event("run.limits_updated", 3, limits={"remote_concurrency": 1})]
    assert monitor.capacity_violations(events, 2) == []
    events.append(event("instance.started", 4, challenge_id="c"))
    assert monitor.capacity_violations(events, 2)[0]["previously_active"] == 2


def test_logged_start_index_matches_first_nonnegative_per_assignment():
    events = [event('assignment.started', n, challenge_id=f'c{n}', session_id='s') for n in (2,4,9)]
    logs = [dict(event='member_start', session_id='s', ts=at(n)) for n in (7,2,7,1)]
    logs.append(dict(event='member_start', session_id='other', ts=at(4)))
    measured = monitor.metrics(snapshot(), events, [], logs, [])
    assert measured['latency']['assignment_to_logged_member_start'] == monitor.distribution([0,3])


def test_target_delivery_and_terminal_cleanup_are_checked_from_evidence():
    data = snapshot()
    data["challenges"][0]["metadata"]["remote"] = True
    data["agent_events"] = [{"session_id": "s1", "kind": "tool_call", "sequence": 1, "event_key": "call:1", "payload": {}}]
    measured = monitor.metrics(data, [], [], [], [])
    checks = monitor.acceptance_checks(data, measured, "finished", [])
    assert checks["target_before_first_tool"]["status"] == "fail"
    data["agent_events"].insert(0, {"session_id": "s1", "kind": "provider_messages", "sequence": 0,
                                  "event_key": "recon:1", "payload": {"kind": "target_instance"}})
    data["messages"]["backlog"] = 1
    measured = monitor.metrics(data, [], [], [], [])
    checks = monitor.acceptance_checks(data, measured, "finished", [])
    assert checks["target_before_first_tool"]["status"] == "pass"
    assert checks["collaboration_cleanup"]["status"] == "fail"


def test_monitor_uses_only_get_and_readonly_sql_and_saves_completed_evidence(tmp_path, monkeypatch):
    queries = []
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def execute(self, sql): queries.append(sql)
    class Session:
        def get(self, url, **kwargs):
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"run": {"status": "finished"}})
        def post(self, *_args, **_kwargs):
            pytest.fail("observation must not mutate the live application")
    monkeypatch.setattr(monitor.psycopg, "connect", lambda *args, **kwargs: Connection())
    monkeypatch.setattr(monitor, "db_snapshot", lambda *args, **kwargs: copy.deepcopy(snapshot()))
    monkeypatch.setattr(monitor, "log_rows", lambda *args, **kwargs: [])
    report = monitor.monitor("http://local", "run", 1, "postgresql://unused", export=tmp_path, session=Session())
    assert report["termination_reason"] == "terminal_run"
    assert report["read_only_observation"] is True
    assert "SET default_transaction_read_only TO on" in queries
    assert report["checks"]["assignment_cleanup"]["status"] == "pass"
    assert (tmp_path / "real_competition_run_monitor.md").exists()


@pytest.mark.parametrize("resumed_successfully", [False, True])
def test_recovery_requires_a_successful_result_after_the_recovery_signal(tmp_path, monkeypatch, resumed_successfully):
    data = snapshot()
    data["events"] = [{**event("session.rebuilt", 5, session_id="s1"), "event_id": 1}]
    output = {"status": "ok"} if resumed_successfully else {"status": "unknown"}
    data["agent_events"] = [{**event("tool_result", 6, id="call", message={"content": json.dumps(output)}),
                             "event_id": 2, "session_id": "s1", "sequence": 1, "event_key": "tool-result:call"}]
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def execute(self, sql): return None
    class Session:
        def get(self, url, **kwargs):
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"run": {"status": "finished"}})
    monkeypatch.setattr(monitor.psycopg, "connect", lambda *args, **kwargs: Connection())
    monkeypatch.setattr(monitor, "db_snapshot", lambda *args, **kwargs: copy.deepcopy(data))
    monkeypatch.setattr(monitor, "log_rows", lambda *args, **kwargs: [])
    report = monitor.monitor("http://local", "run", 1, "postgresql://unused", export=tmp_path, session=Session())
    assert len(report["recoveries"]) == 1
    assert report["self_recovery_observed"] is resumed_successfully


@pytest.mark.postgres
def test_snapshot_reads_real_postgres_rows_under_readonly_transaction(tmp_path):
    import os

    import psycopg

    from backend.competition.fixture import FixturePlatform
    from backend.platform.mapping import PlatformChallenge
    from tests.support.competition import new_fixture_service

    platform = FixturePlatform([PlatformChallenge(external_id="read", title="Read", category="misc", description="monitor")])
    db, service, _state, _ops, workflow_id = new_fixture_service(tmp_path, platform, "monitor")
    try:
        run_id = service.start(workflow_id, "monitor")['run']['id']
        service.tick()
        with psycopg.connect(os.environ["IPC_DATABASE_URL"], row_factory=psycopg.rows.dict_row, autocommit=True) as connection:
            connection.execute("SET default_transaction_read_only TO on")
            data = monitor.db_snapshot(connection, run_id)
        assert data["challenges"][0]["external_id"] == "read"
        assert data["assignment_rows"]
        assert data["events"]
    finally:
        service.shutdown()
        db.close()

def workflow(workflow_id: str = "wf_watch", *, attachments_only: bool = True, status: str = "confirmed"):
    spec = PlatformWorkflowSpec.model_validate(
        {
            "name": "watch fixture",
            "competition_id": "match",
            "team_id": "team",
            "challenges": {
                "platform": "ichunqiu",
                "list_url": "https://match.example.test",
                "attachments_only": attachments_only,
            },
        }
    )
    return {"id": workflow_id, "status": status, "spec": spec}


def challenge(external_id: str = "1001", *, remote: bool = False, solved: bool = False):
    return PlatformChallenge(
        external_id=external_id,
        title=f"challenge {external_id}",
        category="misc",
        description="",
        remote=remote,
        solved=solved,
    )


class FakeStore:
    def __init__(self, active=None):
        self.active = active

    def active_run(self):
        return self.active


class FakeOpsStore:
    def __init__(self, workflows):
        self.workflows = workflows

    def list_workflows(self):
        return list(self.workflows)


class FakeOps:
    def __init__(self, workflows):
        self.store = FakeOpsStore(workflows)


class FakePlatform:
    def __init__(self, challenges=(), error=None):
        self._challenges = list(challenges)
        self._error = error
        self.calls = 0

    def challenges(self):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return list(self._challenges)


class FakeService:
    def __init__(self, workflows, platform, active=None):
        self.store = FakeStore(active)
        self.ops = FakeOps(workflows)
        self.platform = platform
        self.started: list[tuple[str, str, list[str] | None]] = []
        self.refreshed: list[str] = []

    def platform_for_workflow(self, workflow_id):
        return self.platform

    def start(self, workflow_id, idempotency_key, select=None):
        self.started.append((workflow_id, idempotency_key, select))
        return {"run": {"id": "run_new"}}

    def refresh(self, run_id):
        self.refreshed.append(run_id)
        return {"challenge_count": 2, "new_count": 1}


def test_starts_one_run_for_the_first_takeable_challenge():
    service = FakeService([workflow()], FakePlatform([challenge("1001")]))

    result = PlatformWatcher(service, interval=60).tick()

    assert result["ok"] is True
    assert service.started == [("wf_watch", service.started[0][1], None)]
    # A selected run would freeze its challenge set and ignore later releases.
    assert service.started[0][2] is None
    assert service.started[0][1].startswith("watch-wf_watch-")
    assert "started run run_new" in result["action"]


def test_idles_while_the_platform_exposes_nothing_takeable():
    service = FakeService([workflow()], FakePlatform([]))

    result = PlatformWatcher(service, interval=60).tick()

    assert result["action"] == "no takeable challenge"
    assert service.started == []


def test_ignores_a_workflow_that_is_not_attachment_only():
    service = FakeService([workflow(attachments_only=False)], FakePlatform([challenge()]))

    result = PlatformWatcher(service, interval=60).tick()

    assert service.started == []
    assert result["action"] == "no takeable challenge"


def test_ignores_an_unconfirmed_workflow():
    service = FakeService([workflow(status="draft")], FakePlatform([challenge()]))

    PlatformWatcher(service, interval=60).tick()

    assert service.started == []


def test_workflow_allowlist_excludes_other_workflows():
    service = FakeService(
        [workflow("wf_a"), workflow("wf_b")], FakePlatform([challenge()])
    )

    PlatformWatcher(service, interval=60, workflow_ids=["wf_b"]).tick()

    assert [item[0] for item in service.started] == ["wf_b"]


def test_active_run_is_refreshed_instead_of_starting_a_second():
    active = {"id": "run_live", "workflow_id": "wf_watch", "status": "running"}
    service = FakeService([workflow()], FakePlatform([challenge()]), active=active)

    result = PlatformWatcher(service, interval=60).tick()

    assert service.started == []
    assert service.refreshed == ["run_live"]
    assert "2 visible, 1 new" in result["action"]


def test_active_run_of_another_workflow_is_left_alone():
    active = {"id": "run_other", "workflow_id": "wf_other", "status": "running"}
    service = FakeService([workflow()], FakePlatform([challenge()]), active=active)

    result = PlatformWatcher(service, interval=60).tick()

    assert service.started == []
    assert service.refreshed == []
    assert "owns another workflow" in result["action"]


def test_paused_run_is_not_refreshed():
    active = {"id": "run_live", "workflow_id": "wf_watch", "status": "paused"}
    service = FakeService([workflow()], FakePlatform([challenge()]), active=active)

    result = PlatformWatcher(service, interval=60).tick()

    assert service.refreshed == []
    assert "is paused" in result["action"]


def test_platform_error_is_reported_and_the_loop_survives():
    service = FakeService([workflow()], FakePlatform(error=RuntimeError("token expired")))
    watcher = PlatformWatcher(service, interval=60)

    first = watcher.tick()
    second = watcher.tick()

    assert first["ok"] is False
    assert "token expired" in first["error"]
    assert second["ok"] is False
    assert watcher.snapshot()["last_error"].endswith("token expired")
    assert watcher.snapshot()["ticks"] == 2


def test_snapshot_reports_the_watch_targets():
    service = FakeService([workflow()], FakePlatform([]))
    watcher = PlatformWatcher(service, interval=90, workflow_ids=["wf_watch"])

    watcher.tick()

    snapshot = watcher.snapshot()
    assert snapshot["interval_seconds"] == 90
    assert snapshot["workflows"] == ["wf_watch"]
    assert snapshot["ticks"] == 1
    assert snapshot["enabled"] is False


def test_lifecycle_supports_idempotent_start_wake_and_stop():
    import time

    service = FakeService([workflow()], FakePlatform([]))
    watcher = PlatformWatcher(service, interval=10)
    try:
        watcher.start()
        watcher.start()
        watcher.wake()
        for _ in range(100):
            if watcher.snapshot()["ticks"]:
                break
            time.sleep(0.01)
        assert watcher.snapshot()["ticks"] >= 1
        assert watcher.snapshot()["enabled"] is True
    finally:
        watcher.stop()

    assert watcher.snapshot()["enabled"] is False
    assert service.started == []


def test_busy_tick_leaves_discovery_to_the_active_pass():
    service = FakeService([workflow()], FakePlatform([challenge()]))
    watcher = PlatformWatcher(service, interval=60)
    watcher._tick_lock.acquire()
    try:
        result = watcher.tick()
    finally:
        watcher._tick_lock.release()

    assert result == {"ok": True, "action": "busy", "ticks": 0}
    assert service.started == []
    assert service.platform.calls == 0


def test_refresh_conflict_is_a_nonfatal_coordinator_state():
    from backend.competition.store import CompetitionConflict

    class ConflictingService(FakeService):
        def refresh(self, run_id):
            raise CompetitionConflict("coordinator owns the run")

    active = {"id": "run_live", "workflow_id": "wf_watch", "status": "running"}
    service = ConflictingService([workflow()], FakePlatform([challenge()]), active=active)
    watcher = PlatformWatcher(service, interval=60, workflow_ids=["wf_watch"])

    result = watcher.tick()

    assert result["ok"] is True
    assert result["action"] == "run run_live is being refreshed"
    assert watcher.snapshot()["refreshes"] == 0
    assert watcher.snapshot()["last_error"] == ""
