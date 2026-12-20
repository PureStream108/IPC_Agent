"""Planning clocks: aging fairness, idle detection, slot turnover and deadlines.

Aging used to be fed by a timestamp the platform sync rewrote, so an old
challenge always looked fresh, and parked_rank sorted first, so a retried
challenge never outranked a new one. A replay of forty tasks over three slots
and six hours proves parking does not starve the queue.
The same file pins declared run ends: a platform-closed signal must not be
swallowed by the generic sync retry, and a short local guard is promoted to the
declared window.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.competition.plans import progress_metadata
from backend.competition.policy import (
    Challenge,
    _priority,
    aging_multiplier,
    expected_minutes,
    phase_for,
    plan_assignments,
    value_density,
    waited_minutes,
)
from backend.competition.service import CompetitionService
from backend.core.config import MEMBER_NAMES
from backend.pentest import guard

AGING_NOW = datetime(2026, 11, 12, 23, 0, tzinfo=timezone.utc)


def _challenge(
    challenge_id: str,
    *,
    score: float = 300.0,
    difficulty: str = "medium",
    first_seen_minutes: int = 0,
    ready_minutes: int = 0,
    attempts: int = 0,
    parked_rank: int = 0,
    parked_minutes: int | None = None,
    retry_minutes: int | None = None,
    members: tuple[str, ...] = (),
) -> Challenge:
    return Challenge(
        challenge_id,
        "web",
        AGING_NOW - timedelta(minutes=ready_minutes),
        remote=False,
        members=members,
        state="ready",
        score=score,
        difficulty=difficulty,
        attempts=attempts,
        parked_rank=parked_rank,
        parked_at=(
            AGING_NOW - timedelta(minutes=parked_minutes) if parked_minutes is not None else None
        ),
        retry_at=(
            AGING_NOW + timedelta(minutes=retry_minutes) if retry_minutes is not None else None
        ),
        first_seen_at=(
            AGING_NOW - timedelta(minutes=first_seen_minutes) if first_seen_minutes else None
        ),
    )


def test_waited_minutes_prefers_first_seen_over_ready_at():
    # ready_at was just refreshed by a sync; first_seen knows the real age
    challenge = _challenge("a", ready_minutes=0, first_seen_minutes=300)

    assert waited_minutes(challenge, AGING_NOW) == 300


def test_waited_minutes_falls_back_to_ready_at():
    challenge = _challenge("a", ready_minutes=45)

    assert waited_minutes(challenge, AGING_NOW) == 45


def test_aging_multiplier_grows_with_wait_and_is_capped():
    fresh = _challenge("fresh", first_seen_minutes=0)
    aged = _challenge("aged", first_seen_minutes=240)
    ancient = _challenge("ancient", first_seen_minutes=60 * 24)

    assert aging_multiplier(fresh, AGING_NOW, aging_per_hour=0.25) == 1.0
    assert aging_multiplier(aged, AGING_NOW, aging_per_hour=0.25) == 2.0
    assert aging_multiplier(aged, AGING_NOW, aging_per_hour=0.25, max_multiplier=1.5) == 1.5
    assert aging_multiplier(ancient, AGING_NOW, aging_per_hour=0.25, max_multiplier=3.0) == 3.0


def test_value_density_follows_the_first_seen_clock():
    aged = _challenge("aged", score=300, first_seen_minutes=240)
    fresh = _challenge("fresh", score=300, first_seen_minutes=0)

    assert value_density(aged, AGING_NOW, aging_per_hour=0.25) == 2 * value_density(
        fresh, AGING_NOW, aging_per_hour=0.25
    )


def test_starved_challenge_preempts_a_richer_fresh_one():
    starved = _challenge(
        "starved", score=100, difficulty="easy", first_seen_minutes=200,
        parked_rank=4, parked_minutes=120, retry_minutes=-60,
    )
    fresh = _challenge("fresh", score=900, difficulty="medium", first_seen_minutes=0)

    plans = plan_assignments(
        [fresh, starved],
        occupied_members=set(),
        remote_capacity=0,
        now=AGING_NOW,
        local_capacity=1,
        available_members=["amber"],
        aging_fix=True,
        starvation_minutes=120,
    )

    assert [plan.challenge_id for plan in plans] == ["starved"]


def test_cooling_retry_still_sorts_last():
    cooling = _challenge(
        "cooling", score=900, first_seen_minutes=200, parked_rank=1,
        parked_minutes=10, retry_minutes=5,
    )
    fresh = _challenge("fresh", score=100, first_seen_minutes=0)

    plans = plan_assignments(
        [cooling, fresh],
        occupied_members=set(),
        remote_capacity=0,
        now=AGING_NOW,
        local_capacity=1,
        available_members=["amber"],
        aging_fix=True,
        starvation_minutes=120,
    )

    assert [plan.challenge_id for plan in plans] == ["fresh"]


def test_legacy_ordering_is_unchanged_without_the_flag():
    parked = _challenge("parked", score=900, parked_rank=2, first_seen_minutes=300)
    fresh = _challenge("fresh", score=100, first_seen_minutes=0)

    plans = plan_assignments(
        [parked, fresh],
        occupied_members=set(),
        remote_capacity=0,
        now=AGING_NOW,
        local_capacity=1,
        available_members=["amber"],
    )

    assert [plan.challenge_id for plan in plans] == ["fresh"]

def test_retry_below_quota_outranks_a_richer_fresh_target():
    retried = _challenge(
        "retried", score=100, difficulty="easy", attempts=1,
        parked_rank=1, parked_minutes=30, retry_minutes=-5,
    )
    fresh = _challenge("fresh", score=900, difficulty="medium", first_seen_minutes=0)

    plans = plan_assignments(
        [fresh, retried],
        occupied_members=set(),
        remote_capacity=0,
        now=AGING_NOW,
        local_capacity=1,
        available_members=["amber"],
        aging_fix=True,
        attempt_quota=2,
    )

    assert [plan.challenge_id for plan in plans] == ["retried"]


def test_exhausted_quota_drops_back_behind_fresh_work():
    exhausted = _challenge(
        "exhausted", score=900, difficulty="easy", attempts=2,
        parked_rank=1, parked_minutes=30, retry_minutes=-5,
    )
    fresh = _challenge("fresh", score=100, difficulty="hard", first_seen_minutes=0)

    plans = plan_assignments(
        [exhausted, fresh],
        occupied_members=set(),
        remote_capacity=0,
        now=AGING_NOW,
        local_capacity=1,
        available_members=["amber"],
        aging_fix=True,
        attempt_quota=2,
    )

    assert [plan.challenge_id for plan in plans] == ["fresh"]


IDLE_NOW = datetime(2026, 11, 15, tzinfo=timezone.utc)
SIG = {"observations": 2, "work": 0, "flags": 0}


def test_six_empty_tasks_and_report_end_dedup():
    meta = {"progress_sig": SIG}
    for n in range(6):
        meta = progress_metadata(meta, SIG, now=IDLE_NOW.isoformat(), task_id=str(n))
        meta = progress_metadata(meta, SIG, now=IDLE_NOW.isoformat(), task_id=str(n))
    assert meta["idle_plans"] == 6
    assert meta["idle_since"] == IDLE_NOW.isoformat()


@pytest.mark.parametrize("signal", ["observations", "work", "flags"])
def test_any_signal_growth_resets_idle(signal):
    meta = {"progress_sig": SIG, "idle_plans": 5, "idle_since": IDLE_NOW.isoformat()}
    after = {**SIG, signal: SIG[signal] + 1}
    result = progress_metadata(meta, after, now=IDLE_NOW.isoformat())
    assert result["idle_plans"] == 0 and result["idle_since"] is None
    assert result["progress_sig"] == after


def test_interleaved_report_helper_and_end_count_once():
    meta = {"progress_sig": SIG}
    for task in ("primary", "helper", "primary"):
        meta = progress_metadata(meta, SIG, now=IDLE_NOW.isoformat(), task_id=task)
    assert meta["idle_plans"] == 2


def test_long_job_exempts_only_this_round():
    meta = progress_metadata(
        {"progress_sig": SIG, "idle_plans": 4}, SIG, now=IDLE_NOW.isoformat(), exempt=True
    )
    assert meta["idle_plans"] == 4
    assert progress_metadata(meta, SIG, now=IDLE_NOW.isoformat())["idle_plans"] == 5


@pytest.mark.parametrize("state,exhausted", [("exhausted", False), ("ready", True)])
def test_exhausted_never_scheduled_or_parked(state, exhausted):
    c = Challenge(
        "dead",
        "web",
        IDLE_NOW,
        state=state,
        exhausted=exhausted,
        first_assigned_at=IDLE_NOW - timedelta(hours=2),
    )
    assert (
        plan_assignments([c], occupied_members=set(), remote_capacity=1, now=IDLE_NOW) == []
    )


def test_live_plan_prefers_owner_and_falls_back_when_busy():
    c = Challenge("live", "web", IDLE_NOW, plan_owner="jade")
    plan = plan_assignments([c], occupied_members=set(), remote_capacity=1, now=IDLE_NOW)
    assert plan[0].member == "jade"
    plan = plan_assignments([c], occupied_members={"jade"}, remote_capacity=1, now=IDLE_NOW)
    assert plan[0].member != "jade"


def test_fresh_challenge_does_not_consume_another_plans_owner():
    fresh = Challenge("fresh", "web", IDLE_NOW, score=1000)
    bound = Challenge("bound", "web", IDLE_NOW, score=10, plan_owner="amber")
    plans = plan_assignments(
        [fresh, bound],
        occupied_members=set(),
        remote_capacity=1,
        now=IDLE_NOW,
        available_members=["amber", "agate"],
    )
    assert next(p for p in plans if p.challenge_id == "bound").member == "amber"
    assert next(p for p in plans if p.challenge_id == "fresh").member == "agate"


START = datetime(2026, 10, 25, 2, 26, tzinfo=timezone.utc)
HORIZON = 360
SLOTS = 3
SOFT = 45

_LEGACY_RANK = {"easy": 0, "medium": 1, "hard": 2}


def board():
    """Forty tasks with a fixed mix of difficulty bands and solve times."""

    tasks = []
    for index, solve in enumerate([246, 184, 10_000], start=1):
        tasks.append({"id": f"long-{index}", "band": "medium", "score": 500.0, "solve": solve})
    for index, solve in enumerate([11, 15, 24, 28, 39, 58, 30, 30, 30], start=1):
        tasks.append({"id": f"mid-{index}", "band": "medium", "score": 400.0, "solve": solve})
    for index in range(1, 21):
        tasks.append({"id": f"easy-{index}", "band": "easy", "score": 250.0, "solve": 6})
    for index in range(1, 9):
        tasks.append({"id": f"hard-{index}", "band": "hard", "score": 800.0, "solve": 10_000})
    return tasks


def _replay_challenge(task, now, attempts=0):
    return Challenge(
        task["id"], "misc", START, remote=True,
        state="ready", difficulty=task["band"], score=task["score"], attempts=attempts,
    )


def replay(*, park: bool) -> int:
    """Run the queue for six hours and return how many tasks ever started."""

    tasks = {task["id"]: task for task in board()}
    ready = {task_id: 0 for task_id in tasks}
    attempts = {task_id: 0 for task_id in tasks}
    running: dict[str, tuple[int, int]] = {}
    started: set[str] = set()

    for minute in range(HORIZON):
        now = START + timedelta(minutes=minute)
        ends = START + timedelta(minutes=HORIZON)

        for task_id, (_started, solve_at) in list(running.items()):
            if minute >= solve_at:
                del running[task_id]

        if park:
            for task_id, (started_at, solve_at) in list(running.items()):
                if solve_at > minute and minute - started_at >= SOFT:
                    del running[task_id]
                    attempts[task_id] += 1
                    ready[task_id] = minute + min(10 * 2 ** (attempts[task_id] - 1), 40)

        while len(running) < SLOTS:
            phase = phase_for(now, START, ends)
            pool = [
                task for task in tasks.values()
                if task["id"] not in running
                and ready[task["id"]] <= minute
                and (task["id"] not in started or attempts[task["id"]] > 0)
            ]
            if not pool:
                break
            if park:
                sweep = [task for task in pool if phase == "assault" or task["band"] != "hard"]
                pool = sweep or pool
                pool.sort(
                    key=lambda task: (
                        -_priority(_replay_challenge(task, now, attempts[task["id"]]), now, phase),
                        task["id"],
                    )
                )
            else:
                pool.sort(key=lambda task: (_LEGACY_RANK.get(task["band"], 3), task["id"]))
            task = pool[0]
            running[task["id"]] = (minute, minute + task["solve"])
            started.add(task["id"])
    return len(started)


def test_parked_slots_start_more_of_the_set():
    """Without parking the long targets hold the only three containers."""

    fifo = replay(park=False)
    parked = replay(park=True)
    assert parked >= 32, parked
    assert parked > fifo + 4, (fifo, parked)


def test_expected_minutes_prefers_cheap_points():
    cheap = Challenge("a", "misc", START, difficulty="easy", score=300.0)
    expensive = Challenge("b", "misc", START, difficulty="hard", score=900.0)
    now = START + timedelta(minutes=10)
    assert value_density(cheap, now) > value_density(expensive, now)
    assert expected_minutes(cheap) < expected_minutes(expensive)

class _Cursor:
    def __init__(self, one=None):
        self.one = one

    def fetchone(self):
        return self.one

    def fetchall(self):
        return []


class _Connection:
    def __init__(self, log, one=None):
        self.log = log
        self.one = one

    def execute(self, sql, params=None):
        self.log.append((" ".join(str(sql).split()), params))
        return _Cursor(self.one)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Db:
    def __init__(self, one=None):
        self.log: list = []
        self.one = one

    def connect(self):
        return _Connection(self.log, self.one)


class _Future:
    def __init__(self):
        self.calls = []

    def done(self):
        return False


def _service(*, count_row=None):
    db = _Db({"active": 0} if count_row is None else count_row)
    events: list = []
    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(
        db=db,
        orchestrator=object(),
        config=SimpleNamespace(
            available_members=lambda: [SimpleNamespace(name=name) for name in MEMBER_NAMES]
        ),
    )
    service.store = SimpleNamespace(
        challenges=lambda run_id: [
            {"id": "c-1", "state": "ready", "metadata": {"remote": True}},
            {"id": "c-2", "state": "ready", "metadata": {"remote": True}},
            {"id": "c-3", "state": "ready", "metadata": {"remote": True}},
        ],
        assignments=lambda run_id, active_only=True: [],
        append_run_event=lambda run_id, kind, payload: events.append((kind, payload)),
    )
    service._platform_for_run = lambda run: SimpleNamespace(
        supports_instances=True, start_instance=lambda external_id: {"state": "ready"},
    )
    service._remote_instance_limit = lambda run, platform: 3
    service._run_ends_at = lambda run: None
    service._instance_ready = lambda challenge_id: False
    service._prestart_futures = {}
    future = _Future()

    class Pool:
        def submit(self, fn, *args, **kwargs):
            future.calls.append((fn, args))
            return future

    service._prestart_pool = Pool()
    service.prestart_future = future
    service.events = events
    service.db = db
    return service


def test_lookahead_warms_at_most_two_containers_without_assigning():
    service = _service()
    service._prestart_lookahead({"id": "run-1"})
    started = service.prestart_future.calls
    assert 1 <= len(started) <= 2
    assert all(call[0] == service._start_instance for call in started)
    assert [kind for kind, _ in service.events].count("instance.prestart") == len(started)
    # Only instance rows are written by the workers; no assignment happens here.
    assert not any("INSERT INTO competition_assignments" in sql for sql, _ in service.db.log)


def test_lookahead_does_nothing_when_the_platform_quota_is_full():
    service = _service(count_row={"active": 3})
    service._prestart_lookahead({"id": "run-1"})
    assert service.prestart_future.calls == []


def test_lookahead_skips_a_challenge_that_already_has_a_warm_instance():
    service = _service()
    service._instance_ready = lambda challenge_id: challenge_id == "c-1"
    service._prestart_lookahead({"id": "run-1"})
    warmed = {args[1]["id"] for _fn, args in service.prestart_future.calls}
    assert "c-1" not in warmed


def test_reuse_renews_a_stopped_container_before_starting_a_new_one():
    service = object.__new__(CompetitionService)
    events: list = []
    service.store = SimpleNamespace(
        append_run_event=lambda run_id, kind, payload: events.append((kind, payload))
    )
    db = _Db()
    service.state = SimpleNamespace(db=db)

    class Platform:
        def renew_instance(self, external_id):
            assert external_id == "3"
            return {"state": "ready", "entry": "10.0.0.1:31337"}

    reused = service._try_reuse_instance(
        {"id": "run-1"}, {"id": "c-1", "external_id": "3"},
        Platform(), {"state": "stopped"},
    )
    assert reused is True
    assert any("UPDATE competition_instances" in sql for sql, _ in db.log)
    assert events[-1][0] == "instance.reused"


def test_reuse_falls_back_to_start_when_renewal_fails():
    service = object.__new__(CompetitionService)
    service.store = SimpleNamespace(append_run_event=lambda *args: None)
    service.state = SimpleNamespace(db=_Db())

    class Platform:
        def renew_instance(self, external_id):
            raise RuntimeError("container is gone")

    assert service._try_reuse_instance(
        {"id": "run-1"}, {"id": "c-1", "external_id": "3"},
        Platform(), {"state": "stopped"},
    ) is False


def test_async_stop_marks_the_row_closing_before_it_returns():
    service = object.__new__(CompetitionService)
    service.store = SimpleNamespace(append_run_event=lambda *args: None)
    db = _Db()
    service.state = SimpleNamespace(db=db)
    service._platform_for_run = lambda run: SimpleNamespace()
    submitted: list = []

    class Pool:
        def submit(self, fn, *args, **kwargs):
            submitted.append((fn, args))
            return _Future()

    service._stop_pool = Pool()
    assert service._submit_stop({"id": "run-1"}, {"id": "c-1", "external_id": "3"}) is True
    assert submitted and submitted[0][1][1]["id"] == "c-1"
    assert any("state='stop_pending'" in sql for sql, _ in db.log)


def test_start_quota_guard_counts_live_containers():
    service = object.__new__(CompetitionService)
    db = _Db({"used": 3})
    service.state = SimpleNamespace(db=db)
    service._platform_for_run = lambda run: SimpleNamespace()
    service._remote_instance_limit = lambda run, platform: 3
    assert service._instance_slot_available(
        {"id": "run-1"}, {"id": "c-1"}, SimpleNamespace()
    ) is False
    db2 = _Db({"used": 2})
    service.state = SimpleNamespace(db=db2)
    assert service._instance_slot_available(
        {"id": "run-1"}, {"id": "c-1"}, SimpleNamespace()
    ) is True


def test_start_quota_guard_allows_when_the_limit_is_unknown():
    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(db=_Db())
    service._platform_for_run = lambda run: SimpleNamespace()
    service._remote_instance_limit = lambda run, platform: 0
    assert service._instance_slot_available(
        {"id": "run-1"}, {"id": "c-1"}, SimpleNamespace()
    ) is True


DEADLINE_NOW = datetime(2026, 10, 25, 2, 26, tzinfo=timezone.utc)


def bare_service(**attrs):
    service = object.__new__(CompetitionService)
    service._closed_runs = {}
    service.deadline_grace_seconds = 120
    for key, value in attrs.items():
        setattr(service, key, value)
    return service


def run_row(**overrides):
    run = {
        "id": "run-1",
        "status": "running",
        "revision": 3,
        "created_at": DEADLINE_NOW.isoformat(),
        "config_snapshot": {"workflow_spec": {}},
    }
    run.update(overrides)
    return run


def test_ends_at_from_an_explicit_timestamp():
    ends = DEADLINE_NOW + timedelta(hours=6)
    service = bare_service()
    assert service._run_ends_at(
        run_row(config_snapshot={"workflow_spec": {"ends_at": ends.isoformat()}})
    ) == ends


def test_ends_at_from_the_task_window():
    """A benchmark task has no timestamp of its own, only a duration."""
    service = bare_service()
    assert service._run_ends_at(
        run_row(config_snapshot={"workflow_spec": {"duration_minutes": 360}})
    ) == DEADLINE_NOW + timedelta(hours=6)


def test_no_declared_end_leaves_the_watchdog_idle():
    assert bare_service()._run_ends_at(run_row()) is None


def test_unparseable_duration_is_ignored():
    service = bare_service()
    run = run_row(config_snapshot={"workflow_spec": {"duration_minutes": "soon"}})
    assert service._run_ends_at(run) is None


def test_zero_duration_disables_the_local_guard():
    service = bare_service()
    run = run_row(config_snapshot={"workflow_spec": {"duration_minutes": 0}})
    assert service._run_ends_at(run) is None


def test_config_guard_applies_only_when_the_spec_has_no_window(monkeypatch):
    service = bare_service()
    service.state = SimpleNamespace(
        config=SimpleNamespace(runtime=SimpleNamespace(run_deadline_guard_minutes=60))
    )
    assert service._run_ends_at(run_row()) == DEADLINE_NOW + timedelta(hours=1)
    explicit = run_row(config_snapshot={"workflow_spec": {"duration_minutes": 180}})
    assert service._run_ends_at(explicit) == DEADLINE_NOW + timedelta(hours=3)


def test_a_declared_end_is_never_shortened_by_a_local_guard():
    ends = DEADLINE_NOW + timedelta(hours=6)
    service = bare_service()
    run = run_row(config_snapshot={"workflow_spec": {
        "ends_at": ends.isoformat(), "duration_minutes": 180,
    }})
    assert service._run_ends_at(run) == ends


def _window_service():
    executed = []
    events = []

    class Cursor:
        def fetchone(self):
            return {"value": 1}

    class Connection:
        def execute(self, sql, params=None):
            executed.append((" ".join(str(sql).split())[:80], params))
            return Cursor()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class Db:
        def connect(self):
            return Connection()

    service = bare_service()
    service.state = SimpleNamespace(db=Db())
    service.store = SimpleNamespace(
        append_run_event=lambda run_id, kind, payload: events.append((kind, payload)),
    )
    return service, executed, events


def test_a_short_local_guard_is_promoted_to_the_declared_window():
    service, executed, events = _window_service()
    ends = DEADLINE_NOW + timedelta(hours=6)
    run = run_row(config_snapshot={"workflow_spec": {
        "ends_at": ends.isoformat(), "duration_minutes": 180,
    }})
    service._validate_run_window(run)
    assert events[0][0] == "run.window_mismatch"
    payload = events[0][1]
    assert payload["local_guard_minutes"] == 180
    assert payload["window_minutes"] == 360
    assert payload["promoted_to_minutes"] == 360
    assert run["config_snapshot"]["workflow_spec"]["duration_minutes"] == 360
    assert any("jsonb_set" in sql for sql, _ in executed)


def test_a_guard_at_least_as_long_as_the_window_is_left_alone():
    service, _executed, events = _window_service()
    ends = DEADLINE_NOW + timedelta(hours=6)
    run = run_row(config_snapshot={"workflow_spec": {
        "ends_at": ends.isoformat(), "duration_minutes": 360,
    }})
    service._validate_run_window(run)
    assert events == []


@pytest.mark.parametrize("reason", ["ended", "closed"])
def test_ended_and_closed_are_terminal(reason):
    error = RuntimeError("task already finished")
    error.reason = reason
    assert CompetitionService._is_platform_closed(error)


@pytest.mark.parametrize("reason", ["transient", "quota", "rate_limited", "missing", ""])
def test_retryable_reasons_are_not_terminal(reason):
    error = RuntimeError("try again")
    error.reason = reason
    assert not CompetitionService._is_platform_closed(error)


def test_a_closed_run_is_handed_to_the_teardown():
    service = bare_service()
    error = RuntimeError("409 invalid_state: task already finished")
    error.reason = "ended"
    service._note_platform_closed("run-1", error)
    assert "run-1" in service._closed_runs


def test_teardown_failure_keeps_the_signal_for_the_next_tick():
    """A failed close must be retried, not lost: the containers stay up."""

    service = bare_service()
    service._closed_runs = {"run-1": "boom"}
    service.store = SimpleNamespace(get_run=lambda run_id: run_row(status="running"))

    def explode(run, **_kwargs):
        raise RuntimeError("teardown fault")

    service._close_run = explode
    service._flush_platform_closed()
    assert "run-1" in service._closed_runs


def test_a_finished_run_is_not_closed_twice():
    service = bare_service()
    service._closed_runs = {"run-1": "boom"}
    service.store = SimpleNamespace(get_run=lambda run_id: run_row(status="finished"))
    calls = []
    service._close_run = lambda run, **kwargs: calls.append(run)
    service._flush_platform_closed()
    assert calls == []
    assert service._closed_runs == {}


def test_writeup_hits_warn_by_default(monkeypatch):
    monkeypatch.delenv(guard.ANSWER_MODE_ENV, raising=False)
    hits = guard.scan('curl "https://example.com/search?q=demo writeup"')
    assert any(hit["kind"] == "answers" for hit in hits)
    assert guard.blocking_hits(hits) == []


def test_writeup_hits_block_when_the_operator_opts_in(monkeypatch):
    monkeypatch.setenv(guard.ANSWER_MODE_ENV, "block")
    hits = guard.scan('curl "https://example.com/search?q=demo writeup"')
    assert guard.blocking_hits(hits)


def test_touching_the_platform_always_blocks(monkeypatch):
    monkeypatch.delenv(guard.ANSWER_MODE_ENV, raising=False)
    hits = guard.scan("curl https://tsecbench.zc.tencent.com/openapi/v1/challenges")
    assert [hit["kind"] for hit in guard.blocking_hits(hits)] == ["platform"]
