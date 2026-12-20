"""CompetitionService close-out: drain, summary and the parked-challenge handoff.

``run.finished`` used to land before the instances were stopped, so a finished
run kept producing events for hours.  These tests pin the drain ordering
(drain -> summary -> finished), the timeout/abandon accounting, the
platform-closed fast path and the terminal sweeper gate.  The summary half pins
the operator-facing scorecard written before ``run.finished``, and the park
half pins the bounded model digest that must never delay a slot release.
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.competition.service import CompetitionService
from backend.platform.mapping import PlatformChallenge
from tests.support.competition import new_fixture_service

pytestmark = pytest.mark.postgres

NOW = datetime(2026, 10, 25, 2, 26, tzinfo=timezone.utc)


def _run_with_instances(tmp_path, *, count=2, suffix="drain"):
    challenges = [
        PlatformChallenge(
            external_id=f"c{index}",
            title=f"Drain {index}",
            category="web",
            description="drain fixture",
            remote=True,
        )
        for index in range(count)
    ]
    from backend.competition.fixture import FixturePlatform

    platform = FixturePlatform(challenges, remote_limit=count)
    db, service, state, _ops, workflow_id = new_fixture_service(
        tmp_path, platform, suffix,
    )
    run_id = service.start(workflow_id, f"{suffix}-run")["run"]["id"]
    rows = service.store.challenges(run_id)
    with db.connect() as connection:
        for index, row in enumerate(rows):
            connection.execute(
                """INSERT INTO competition_instances
                   (challenge_id,run_id,external_id,state,owned,metadata,updated_at)
                   VALUES (%s,%s,%s,'ready',true,'{}'::jsonb,now())""",
                (row["id"], run_id, f"ext-{index}"),
            )
    return db, service, state, platform, run_id, rows


def _event_rows(db, run_id, kind):
    with db.connect() as connection:
        return connection.execute(
            "SELECT event_id,payload FROM competition_run_events "
            "WHERE run_id=%s AND kind=%s ORDER BY event_id",
            (run_id, kind),
        ).fetchall()


def _instance_states(db, run_id):
    with db.connect() as connection:
        return {
            row["state"] for row in connection.execute(
                "SELECT state FROM competition_instances WHERE run_id=%s", (run_id,),
            ).fetchall()
        }


def test_finish_run_drains_every_instance_before_finished(tmp_path):
    db, service, state, platform, run_id, rows = _run_with_instances(tmp_path)
    stopped: list[str] = []
    real_stop = platform.stop_instance

    def record_stop(external_id):
        stopped.append(external_id)
        return real_stop(external_id)

    platform.stop_instance = record_stop
    try:
        service._finish_run(service.store.get_run(run_id), reason="test")

        run = service.store.get_run(run_id)
        assert run["status"] == "finished"
        assert _instance_states(db, run_id) == {"stopped"}
        assert sorted(stopped) == ["ext-0", "ext-1"]
        summaries = _event_rows(db, run_id, "run.drain_summary")
        assert summaries, "drain must leave a durable summary"
        summary = summaries[-1]["payload"]
        assert summary["stopped"] == 2
        assert summary["abandoned"] == 0
        assert summary["timeout"] is False
        finished = _event_rows(db, run_id, "run.finished")
        assert finished
        assert summaries[-1]["event_id"] < finished[-1]["event_id"]
        with db.connect() as connection:
            post = connection.execute(
                "SELECT count(*) AS n FROM competition_run_events "
                "WHERE run_id=%s AND event_id > %s",
                (run_id, finished[-1]["event_id"]),
            ).fetchone()["n"]
        assert post == 0
        with db.connect() as connection:
            summary_event = connection.execute(
                "SELECT event_id,payload FROM competition_run_events "
                "WHERE run_id=%s AND kind='run.summary'", (run_id,),
            ).fetchone()
            assert summary_event["event_id"] < finished[-1]["event_id"]
            assert "exhausted_challenges" in summary_event["payload"]
        summary_json = service._run_summary(service.store.get_run(run_id))
        assert summary_json["post_finish_events"] == 0
        assert summary_json["drain_summary"]["stopped"] == 2
        assert summary_json["instances"]["stop_idempotent"] == 0
        path = (
            Path(state.artifact_root) / "exports" / "competition"
            / f"{run_id}-summary.json"
        )
        assert path.exists()
    finally:
        service.shutdown()
        db.close()


def test_platform_closed_abandons_without_waiting_for_the_platform(tmp_path):
    db, service, state, platform, run_id, rows = _run_with_instances(
        tmp_path, suffix="platform-closed",
    )
    calls: list[str] = []
    platform.stop_instance = lambda external_id: calls.append(external_id)
    try:
        service._close_run(
            service.store.get_run(run_id),
            reason="platform_closed",
            error="task ended",
        )

        assert service.store.get_run(run_id)["status"] == "finished"
        assert calls == []
        assert _instance_states(db, run_id) == {"stop_abandoned"}
        summary = _event_rows(db, run_id, "run.drain_summary")[-1]["payload"]
        assert summary["platform_closed"] is True
        assert summary["abandoned"] == 2
        assert summary["stopped"] == 0
    finally:
        service.shutdown()
        db.close()


def test_drain_budget_timeout_marks_instances_abandoned(tmp_path):
    db, service, state, platform, run_id, rows = _run_with_instances(
        tmp_path, suffix="drain-timeout",
    )
    # Pin the drain budget on this service's own runtime object: the fixture
    # config shares one class-level namespace between tests, so a plain
    # attribute write can be overwritten by another module in the same worker.
    state.config.runtime = SimpleNamespace(
        stop_retry_limit=3,
        run_drain_budget_seconds=0.05,
        run_drain_concurrency=4,
    )
    release = threading.Event()
    platform.stop_instance = lambda external_id: release.wait(0.4)
    try:
        service._finish_run(service.store.get_run(run_id), reason="timeout")

        assert service.store.get_run(run_id)["status"] == "finished"
        assert _instance_states(db, run_id) == {"stop_abandoned"}
        summary = _event_rows(db, run_id, "run.drain_summary")[-1]["payload"]
        assert summary["timeout"] is True
        assert summary["abandoned"] == 2
        assert summary["elapsed_ms"] < 2000
    finally:
        release.set()
        time.sleep(0.3)
        service.shutdown()
        db.close()


def test_stop_retry_limit_abandons_and_terminal_runs_are_gated(tmp_path):
    db, service, state, platform, run_id, rows = _run_with_instances(
        tmp_path, count=1, suffix="retry-limit",
    )
    try:
        with db.connect() as connection:
            connection.execute(
                """UPDATE competition_instances
                   SET state='stop_pending',
                       metadata='{"stop_attempts": 3}'::jsonb,
                       updated_at=now()-interval '2 minutes'
                   WHERE run_id=%s""",
                (run_id,),
            )
        service._retry_pending_instance_stops()
        assert _instance_states(db, run_id) == {"stop_abandoned"}
        abandoned = _event_rows(db, run_id, "instance.stop_abandoned")
        assert abandoned and abandoned[-1]["payload"]["reason"].startswith(
            "stop_retry_limit",
        )

        service._finish_run(service.store.get_run(run_id), reason="test")
        with db.connect() as connection:
            connection.execute(
                "UPDATE competition_instances SET state='stop_pending',"
                " updated_at=now()-interval '2 minutes' WHERE run_id=%s",
                (run_id,),
            )
        service._sweeper_gated_runs.clear()
        service._retry_pending_instance_stops()

        gated = _event_rows(db, run_id, "sweeper.gated")
        assert gated, "a terminal run with a pending stop must raise sweeper.gated"
        assert gated[-1]["payload"]["status"] == "finished"
        assert gated[-1]["payload"]["pending"] == 1
        assert _instance_states(db, run_id) == {"stop_pending"}
    finally:
        service.shutdown()
        db.close()


class _Cursor:
    def __init__(self, one=None, many=None):
        self.one = one
        self.many = many or []

    def fetchone(self):
        return self.one

    def fetchall(self):
        return self.many


class _Connection:
    def __init__(self):
        self.statements: list[str] = []

    def execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        self.statements.append(text)
        if "COUNT(DISTINCT challenge_id)" in text:
            return _Cursor({"attempted": 4})
        if "kind='session.resumed'" in text:
            return _Cursor({"resumed": 2})
        if "slot.turnover_ms" in text:
            return _Cursor(many=[{"ms": 100}, {"ms": 300}, {"ms": 900}])
        if "SUM(EXTRACT(EPOCH" in text:
            return _Cursor({"seconds": 5400})
        return _Cursor()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Db:
    def __init__(self):
        self.connection = _Connection()

    def connect(self):
        return self.connection


def _summary_service(tmp_path=None):
    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(
        db=_Db(),
        artifact_root=tmp_path,
        config=SimpleNamespace(
            member=SimpleNamespace(model="deepseek-v4.1-flash", api_surface="auto"),
            member_backup=None,
        ),
    )
    service.store = SimpleNamespace(
        plan_metrics=lambda run_id: {"exhausted_challenges": 0, "event_counts": {}, "outcomes": {}},
        challenges=lambda run_id: [
            {"id": "a", "state": "solved", "metadata": {"attempts": 0}},
            {"id": "b", "state": "ready", "metadata": {"attempts": 2}},
            {"id": "c", "state": "solving", "metadata": {"attempts": 0}},
            {"id": "d", "state": "ready", "metadata": {}},
        ],
        append_run_event=lambda *args, **kwargs: None,
    )
    service._remote_instance_limit = lambda run, platform: 3
    service._platform_for_run = lambda run: None
    return service


def _run():
    return {
        "id": "run-1",
        "status": "finished",
        "created_at": NOW.isoformat(),
        "config_snapshot": {"workflow_spec": {
            "ends_at": (NOW + timedelta(hours=6)).isoformat(),
            "duration_minutes": 0,
        }},
    }


def test_summary_carries_window_slots_challenges_and_model():
    service = _summary_service()
    summary = service._run_summary(_run())

    assert summary["window"]["source"] == "competition"
    assert summary["window"]["minutes"] == 360.0
    assert summary["window"]["local_guard_minutes"] == 0
    assert summary["slots"]["limit"] == 3
    assert 0 <= summary["slots"]["utilization"] <= 1
    assert summary["slots"]["turnover_p95_ms"] == 900
    assert summary["challenges"] == {
        "total": 4, "attempted": 4, "solved": 1, "running": 1,
        "parked": 1, "resumed": 2,
    }
    assert summary["model"]["id"] == "deepseek-v4.1-flash"
    assert summary["model"]["key_slot"] == "primary"


def test_an_unbounded_run_has_no_window_and_no_utilization_ceiling():
    service = _summary_service()
    run = _run()
    run["config_snapshot"] = {"workflow_spec": {}}
    summary = service._run_summary(run)
    assert summary["window"]["source"] == "unbounded"
    assert summary["window"]["minutes"] is None


def test_write_run_summary_persists_json(tmp_path):
    service = _summary_service(tmp_path)
    service._run_summary = lambda run: {"run_id": run["id"], "ok": True}
    service._write_run_summary({"id": "run-1"})
    path = tmp_path / "exports" / "competition" / "run-1-summary.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"run_id": "run-1", "ok": True}


def test_summary_reads_the_real_assignment_start_time(tmp_path):
    """Utilisation needs a real created_at column on competition_assignments.

    An earlier version computed ``now() - a.created_at`` while the table had
    no such column; the query raised inside a ``suppress()`` and every run
    reported zero utilisation. This pins the real schema end to end.
    """

    from backend.competition.fixture import FixturePlatform

    platform = FixturePlatform(
        [
            PlatformChallenge(
                external_id="remote",
                title="Remote",
                category="web",
                description="summary created_at",
                remote=True,
            )
        ],
        remote_limit=1,
    )
    db, service, _state, _ops, workflow_id = new_fixture_service(
        tmp_path, platform, "summary-created-at",
    )
    try:
        run_id = service.start(workflow_id, "summary-created-at-run")["run"]["id"]
        service.tick()
        with db.connect() as connection:
            row = connection.execute(
                "SELECT count(*) AS n FROM competition_assignments WHERE run_id=%s",
                (run_id,),
            ).fetchone()
            assert int(row["n"]) >= 1
            connection.execute(
                "UPDATE competition_assignments "
                "SET created_at=now()-interval '60 seconds' WHERE run_id=%s",
                (run_id,),
            )
        service._remote_instance_limit = lambda run, platform=None: 1
        summary = service._run_summary(service.store.get_run(run_id))
        assert summary["slots"]["limit"] == 1
        assert summary["slots"]["utilization"] > 0.0
    finally:
        service.shutdown()
        db.close()


class _RunEventLog:
    """Records the run events a park digest emits, in order."""

    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def append_run_event(self, run_id, kind, payload):
        self.events.append((kind, payload))


def _park_digest_service(*, enabled=True, timeout=0.05, future=None):
    """A CompetitionService whose digest path never touches the database."""

    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace()
    service.store = _RunEventLog()
    service.park_digests_enabled = enabled
    service.park_digest_timeout = timeout
    service._digest_futures = {}
    written: list[str] = []
    service._write_park_fallback = (
        lambda run, row, attempts, backoff, *, reason="": written.append(reason) or True
    )
    if future is not None:
        service._digest_pool = SimpleNamespace(submit=lambda *args, **kwargs: future)
    return service, written


@pytest.mark.parametrize(
    "outcome, expected_reason",
    [("timeout", "timeout"), ("declined", "digest_not_written")],
)


def test_a_slow_or_declining_digest_falls_back_to_the_template(outcome, expected_reason):
    """A model that is late or says no must not leave the park without a note.

    The digest is the handoff the next attempt reads; when the bounded wait
    expires or the model path returns False, the deterministic template is
    written instead and the reason is recorded for the operator.
    """

    future: Future = Future()
    if outcome == "declined":
        future.set_result(False)
    service, written = _park_digest_service(future=future)

    result = service._queue_park_digest(
        {"id": "run-1"}, {"id": "ch-1", "project_id": "proj-1"}, 2, 10,
    )

    assert result is True
    assert written == [expected_reason]
    timeout_events = [
        payload for kind, payload in service.store.events
        if kind == "challenge.summary_timeout"
    ]
    if outcome == "timeout":
        assert timeout_events and timeout_events[0]["challenge_id"] == "ch-1"
    else:
        assert service.store.events == []


def test_a_disabled_digest_never_blocks_the_park():
    service, written = _park_digest_service(enabled=False)
    assert service._queue_park_digest(
        {"id": "run-1"}, {"id": "ch-1", "project_id": "proj-1"}, 1, 5,
    ) is False
    assert written == []


@pytest.mark.parametrize(
    "meta, replies, expected_text, expected_calls",
    [
        # A reasoning model can spend the whole budget thinking and return an
        # empty body: one retry with room for thinking plus the handoff.
        (
            {"reasoning_present": True, "content_length": 0},
            ["", "handoff body"],
            "handoff body",
            [2048, 4096],
        ),
        # A silent model that was not reasoning gave no signal to retry on.
        (
            {"reasoning_present": False, "content_length": 0},
            [""],
            "",
            [2048],
        ),
    ],
    ids=["reasoning-only", "silent"],
)


def test_only_a_reasoning_only_digest_is_retried_with_a_larger_budget(
    monkeypatch, meta, replies, expected_text, expected_calls,
):
    from backend.competition.services import artifacts as artifacts_module

    calls: list[int] = []

    class _Adapter:
        def __init__(self):
            self._last_response_meta = dict(meta)
            self._replies = list(replies)

        def chat(self, messages, *, system_prompt="", temperature=0.2, max_tokens=None):
            calls.append(max_tokens)
            return self._replies.pop(0) if self._replies else "handoff body"

    monkeypatch.setattr(
        artifacts_module, "make_adapter", lambda config, name="": _Adapter(),
    )
    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(config=SimpleNamespace(
        member=SimpleNamespace(configured=True, api_format="openai")))
    service._recall_tactics = lambda row: []

    assert service._ask_for_park_digest({"external_id": "a-1"}, [], 1, 5) == expected_text
    assert calls == expected_calls
