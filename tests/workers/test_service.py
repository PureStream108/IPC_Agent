from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

from backend.foundation import ledger, shadow
from backend.foundation import store as foundation
from backend.persistence.database import Database
from backend.projects.ids import next_project_id, utcnow
from backend.workers.attribution import worker_observation_scope
from backend.workers.models import StateConflict
from backend.workers.service import WorkerService

pytestmark = pytest.mark.postgres

OWNER = "service-tests"
MEMBERS = ("alpha", "beta", "gamma")
CANDIDATES = [
    {"claim": "admin login is reachable", "why": "highest value surface", "refs": ["asset:web"]}
]
PLAN = {
    "action": "send one login probe",
    "expected_observation": "401 vs 302",
    "success": "302 with a session",
    "failure": "401 again",
    "stop_condition": "after one probe",
}
EXECUTE_ARTIFACT = {"receipt": "request-7", "observation_refs": ["obs:7"]}
RESEARCH_ARTIFACT = {
    "conclusion": "supported",
    "evidence_refs": ["evidence:1"],
    "impact": "probe the session cookie next",
}


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds=0):
        self.now += timedelta(seconds=seconds)
        return self.now


@pytest.fixture(autouse=True)
def _shadow_off(monkeypatch):
    monkeypatch.setattr(shadow, "ledger", lambda: None)


@pytest.fixture
def db():
    database = Database().configure(skip_if_migrated=True)
    try:
        yield database
    finally:
        database.close()


@pytest.fixture
def clock():
    return Clock(datetime.now(timezone.utc))


@pytest.fixture
def service(db, clock):
    return WorkerService(db, clock=clock, owner=OWNER)


def _dt(value):
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value


def _project(db, title="service") -> str:
    with db.connect() as conn:
        pid = next_project_id(conn)
        now = utcnow()
        conn.execute(
            "INSERT INTO projects (id, title, category, status, log_filename, created_at, updated_at) "
            "VALUES (%s, %s, 'web', 'created', %s, %s, %s)",
            (pid, title, f"{pid}.jsonl", now, now),
        )
        return pid


def _begin(service, pid, slot=0):
    state = service.begin_turn(pid, slot)
    assert state is not None
    return state


def _add_work(db, pid, item_key, question=None):
    with db.connect() as conn:
        wid = foundation.ensure_work(conn, pid, item_key, question or f"Investigate {item_key}")
        assert wid is not None
        return int(wid)


def _work_row(db, pid, wid):
    with db.connect() as conn:
        return conn.execute(
            "SELECT * FROM foundation_work WHERE project_id=%s AND id=%s", (pid, int(wid))
        ).fetchone()


def _coverage(db, pid, cid, *, state="tested", evidence_ids=("evidence:1",), data=None):
    payload = (
        {"asset_id": "asset:web", "test": "http probe", "evidence_ids": list(evidence_ids)}
        if data is None
        else data
    )
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO pentest_records (project_id, id, kind, dedupe_key, state, data, revision, "
            "created_at, updated_at) VALUES (%s, %s, 'coverage', %s, %s, %s, 1, %s, %s)",
            (pid, cid, cid, state, Jsonb(payload), utcnow(), utcnow()),
        )


def _judgment(db, pid, item_key, result, watermark, contract_version=1):
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO foundation_judgments "
            "(project_id, item_key, contract_version, result, refs, gaps, watermark, evaluated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (project_id, item_key) DO UPDATE SET contract_version=EXCLUDED.contract_version, "
            "result=EXCLUDED.result, refs=EXCLUDED.refs, gaps=EXCLUDED.gaps, "
            "watermark=EXCLUDED.watermark, evaluated_at=EXCLUDED.evaluated_at",
            (pid, item_key, contract_version, result, Jsonb([]), Jsonb([]), int(watermark), utcnow()),
        )


def test_bootstrap_creates_three_explorer_slots(db, service):
    pid = _project(db)
    boot = service.bootstrap(pid, list(MEMBERS))
    assert boot["project_id"] == pid
    assert boot["capacity"] == 3
    assert boot["started_slots"] == [0, 1, 2]
    assert boot["shortfall"] == []
    assert boot["status"] == "pending"
    states = service.list_states(pid)
    assert [s.slot for s in states] == [0, 1, 2]
    assert [s.member for s in states] == list(MEMBERS)
    for state in states:
        assert state.generation == 1
        assert state.phase == "EXPLORER"
        assert state.phase_revision == 1
        assert state.revision == 1
        assert state.status == "active"
        assert state.turn_active is False
        assert state.turns_total == 0
        assert state.idle_turns == 0
        assert state.lease_state == {}
        assert state.current_work_id is None
    with db.connect() as conn:
        runs = conn.execute(
            "SELECT id, slot, generation, member, status FROM worker_runs "
            "WHERE project_id=%s ORDER BY slot",
            (pid,),
        ).fetchall()
    assert [r["id"] for r in runs] == [s.worker_id for s in states]
    assert [r["generation"] for r in runs] == [1, 1, 1]
    assert [r["status"] for r in runs] == ["active", "active", "active"]
    events = service.events(pid)
    assert [e["kind"] for e in events] == ["bootstrap_created"]
    assert events[0]["payload"] == {"capacity": 3, "shortfall": []}


def test_bootstrap_is_idempotent(db, service):
    pid = _project(db)
    first = service.bootstrap(pid, ["alpha", "beta"], capacity=2)
    before = [
        (s.worker_id, s.slot, s.member, s.generation, s.phase, s.revision)
        for s in service.list_states(pid)
    ]
    second = service.bootstrap(pid, ["gamma", "delta", "epsilon"], capacity=3)
    assert second["capacity"] == first["capacity"] == 2
    assert second["shortfall"] == first["shortfall"]
    assert second["created_at"] == first["created_at"]
    after = [
        (s.worker_id, s.slot, s.member, s.generation, s.phase, s.revision)
        for s in service.list_states(pid)
    ]
    assert after == before
    with db.connect() as conn:
        assert conn.execute(
            "SELECT count(*) AS n FROM worker_bootstraps WHERE project_id=%s", (pid,)
        ).fetchone()["n"] == 1
        assert conn.execute(
            "SELECT count(*) AS n FROM worker_runs WHERE project_id=%s", (pid,)
        ).fetchone()["n"] == 2
    assert [e["kind"] for e in service.events(pid)] == ["bootstrap_created"]


def test_bootstrap_shortfall_reports_capacity_without_phantom_slot(db, service):
    pid = _project(db)
    boot = service.bootstrap(pid, list(MEMBERS), capacity=2)
    assert boot["capacity"] == 2
    assert boot["started_slots"] == [0, 1]
    assert len(boot["shortfall"]) == 1
    entry = boot["shortfall"][0]
    assert entry["wanted"] == 3
    assert entry["capacity"] == 2
    assert entry["reason"]
    assert [s.slot for s in service.list_states(pid)] == [0, 1]
    with pytest.raises(KeyError):
        service.get_state(pid, 2)
    assert service.begin_turn(pid, 2) is None
    with db.connect() as conn:
        assert conn.execute(
            "SELECT count(*) AS n FROM worker_runs WHERE project_id=%s", (pid,)
        ).fetchone()["n"] == 2
        assert conn.execute(
            "SELECT count(*) AS n FROM worker_states WHERE project_id=%s", (pid,)
        ).fetchone()["n"] == 2


def test_bootstrap_configured_capacity_is_honoured(db, clock):
    config = SimpleNamespace(runtime=SimpleNamespace(worker_capacity=1, max_members_per_project=1))
    constrained = WorkerService(db, config, clock=clock, owner=OWNER)
    pid = _project(db)
    boot = constrained.bootstrap(pid, list(MEMBERS))
    assert boot["capacity"] == 1
    assert boot["started_slots"] == [0]
    assert [s.slot for s in constrained.list_states(pid)] == [0]
    assert len(boot["shortfall"]) == 1
    assert "configured capacity is 1" in boot["shortfall"][0]["reason"]


def test_bootstrap_shortfall_reports_fewer_usable_members(db, service):
    pid = _project(db)
    boot = service.bootstrap(pid, ["alpha", "beta"])
    assert boot["capacity"] == 2
    assert len(boot["shortfall"]) == 1
    entry = boot["shortfall"][0]
    assert entry["wanted"] == 3
    assert entry["capacity"] == 2
    assert "usable members" in entry["reason"]
    assert "2" in entry["reason"]
    assert [s.member for s in service.list_states(pid)] == ["alpha", "beta"]
    with pytest.raises(KeyError):
        service.get_state(pid, 2)


def test_bootstrap_deduplicates_members(db, service):
    pid = _project(db)
    boot = service.bootstrap(pid, ["alpha", "alpha", "beta", "gamma"])
    assert boot["capacity"] == 3
    assert boot["shortfall"] == []
    states = service.list_states(pid)
    assert [s.slot for s in states] == [0, 1, 2]
    assert [s.member for s in states] == ["alpha", "beta", "gamma"]
    second_pid = _project(db)
    dup = service.bootstrap(second_pid, ["alpha", "alpha", "beta"])
    assert dup["capacity"] == 2
    assert [s.member for s in service.list_states(second_pid)] == ["alpha", "beta"]
    assert len(dup["shortfall"]) == 1
    assert "usable members" in dup["shortfall"][0]["reason"]


def test_bootstrap_ignores_blank_members(db, service):
    pid = _project(db)
    boot = service.bootstrap(pid, ["", "   "])
    assert boot["capacity"] == 0
    assert len(boot["shortfall"]) == 1
    assert service.list_states(pid) == []
    with pytest.raises(KeyError):
        service.get_state(pid, 0)


def test_transition_rejects_stale_and_illegal_requests(db, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    initial = service.get_state(pid, 0)
    with pytest.raises(StateConflict, match="worker turn is not active"):
        service.transition(
            pid, 0, initial.generation, "PLAN",
            expected_revision=initial.revision, candidates=CANDIDATES,
        )
    with pytest.raises(StateConflict, match="worker state missing"):
        service.transition(pid, 99, 1, "PLAN", expected_revision=1, candidates=CANDIDATES)
    state = _begin(service, pid, 0)
    with pytest.raises(StateConflict, match="stale worker generation"):
        service.transition(
            pid, 0, state.generation - 1, "PLAN",
            expected_revision=state.revision, candidates=CANDIDATES,
        )
    with pytest.raises(
        StateConflict,
        match=f"stale worker revision {state.revision - 1}; current is {state.revision}",
    ):
        service.transition(
            pid, 0, state.generation, "PLAN",
            expected_revision=state.revision - 1, candidates=CANDIDATES,
        )
    for target in ("BOGUS", "EXECUTE", "RESEARCH", "EXPLORER"):
        expected = (
            "unknown phase: BOGUS"
            if target == "BOGUS"
            else f"illegal transition EXPLORER -> {target}"
        )
        with pytest.raises(ValueError, match=expected):
            service.transition(
                pid, 0, state.generation, target, expected_revision=state.revision
            )
    after = service.get_state(pid, 0)
    assert after.phase == "EXPLORER"
    assert after.phase_revision == initial.phase_revision
    assert after.revision == state.revision


def test_transition_validates_candidate_and_plan_artifacts(db, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    state = _begin(service, pid, 0)
    rev = state.revision
    with pytest.raises(ValueError, match="candidates must contain at least one concrete candidate"):
        service.transition(
            pid, 0, state.generation, "PLAN", expected_revision=rev
        )
    with pytest.raises(ValueError, match="refs needs an item, evidence or State reference"):
        service.transition(
            pid, 0, state.generation, "PLAN", expected_revision=rev,
            candidates=[{"claim": "c", "why": "w", "refs": []}],
        )
    with pytest.raises(ValueError, match="claim is required"):
        service.transition(
            pid, 0, state.generation, "PLAN", expected_revision=rev,
            candidates=[{"why": "w", "refs": ["evidence:1"]}],
        )
    assert service.get_state(pid, 0).revision == rev
    state = service.transition(
        pid, 0, state.generation, "PLAN", expected_revision=rev, candidates=CANDIDATES
    )
    assert state.phase == "PLAN"
    assert state.phase_revision == 2
    assert state.revision == rev + 1
    assert state.candidates == CANDIDATES
    rev = state.revision
    with pytest.raises(ValueError, match="plan must be an object with an executable next probe"):
        service.transition(pid, 0, state.generation, "EXECUTE", expected_revision=rev)
    with pytest.raises(ValueError, match="expected_observation is required"):
        service.transition(
            pid, 0, state.generation, "EXECUTE", expected_revision=rev,
            plan={"action": "probe", "success": "s", "failure": "f", "stop_condition": "stop"},
        )
    unchanged = service.get_state(pid, 0)
    assert unchanged.phase == "PLAN"
    assert unchanged.revision == rev
    state = service.transition(
        pid, 0, state.generation, "EXECUTE", expected_revision=rev, plan=PLAN
    )
    assert state.phase == "EXECUTE"
    assert state.phase_revision == 3
    assert state.revision == rev + 1
    assert state.plan == PLAN
    assert state.candidates == CANDIDATES


def test_research_exit_requires_artifacts_and_research_to_plan_is_allowed(db, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    state = _begin(service, pid, 0)
    state = service.transition(
        pid, 0, state.generation, "PLAN", expected_revision=state.revision, candidates=CANDIDATES
    )
    state = service.transition(
        pid, 0, state.generation, "EXECUTE", expected_revision=state.revision, plan=PLAN
    )
    rev = state.revision
    with pytest.raises(ValueError, match="EXECUTE to RESEARCH requires an actual action receipt"):
        service.transition(
            pid, 0, state.generation, "RESEARCH", expected_revision=rev,
            artifact={"observation_refs": ["obs:1"]},
        )
    with pytest.raises(ValueError, match="EXECUTE to RESEARCH requires observation or evidence refs"):
        service.transition(
            pid, 0, state.generation, "RESEARCH", expected_revision=rev,
            artifact={"receipt": "request-1"},
        )
    with pytest.raises(ValueError) as excinfo:
        service.transition(pid, 0, state.generation, "RESEARCH", expected_revision=rev, artifact={})
    assert "requires an actual action receipt" in str(excinfo.value)
    assert "requires observation or evidence refs" in str(excinfo.value)
    unchanged = service.get_state(pid, 0)
    assert unchanged.phase == "EXECUTE"
    assert unchanged.revision == rev
    state = service.transition(
        pid, 0, state.generation, "RESEARCH", expected_revision=rev, artifact=EXECUTE_ARTIFACT
    )
    assert state.phase == "RESEARCH"
    assert state.phase_revision == 4
    assert state.phase_artifact == EXECUTE_ARTIFACT
    rev = state.revision
    bad_exits = [
        (
            {"conclusion": "maybe", "evidence_refs": ["e"], "impact": "i"},
            "RESEARCH exit requires conclusion supported, refuted or inconclusive",
        ),
        (
            {"conclusion": "supported", "evidence_refs": [], "impact": "i"},
            "RESEARCH exit requires evidence_refs",
        ),
        (
            {"conclusion": "supported", "evidence_refs": ["e"], "impact": ""},
            "RESEARCH exit requires the impact on the next question",
        ),
    ]
    for artifact, message in bad_exits:
        with pytest.raises(ValueError, match=message):
            service.transition(
                pid, 0, state.generation, "PLAN", expected_revision=rev, artifact=artifact
            )
    unchanged = service.get_state(pid, 0)
    assert unchanged.phase == "RESEARCH"
    assert unchanged.revision == rev
    state = service.transition(
        pid, 0, state.generation, "PLAN", expected_revision=rev, artifact=RESEARCH_ARTIFACT
    )
    assert state.phase == "PLAN"
    assert state.phase_revision == 5
    assert state.phase_artifact == RESEARCH_ARTIFACT
    assert state.candidates == CANDIDATES
    event = service.events(pid, limit=1)[0]
    assert event["kind"] == "phase_transition"
    assert event["payload"]["from"] == "RESEARCH"
    assert event["payload"]["to"] == "PLAN"


def test_worker_may_stay_in_phase_across_turns_and_plan_to_explorer(db, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    state = _begin(service, pid, 0)
    state = service.transition(
        pid, 0, state.generation, "PLAN", expected_revision=state.revision, candidates=CANDIDATES
    )
    phase_revision = state.phase_revision
    for _ in range(2):
        state = service.finish_turn(pid, 0, state.generation, completed=True)
        assert state.phase == "PLAN"
        state = _begin(service, pid, 0)
        assert state.phase == "PLAN"
        assert state.phase_revision == phase_revision
    state = service.transition(
        pid, 0, state.generation, "EXPLORER", expected_revision=state.revision
    )
    assert state.phase == "EXPLORER"
    assert state.phase_revision == phase_revision + 1
    assert state.candidates == CANDIDATES


def test_shared_foundation_observation_does_not_switch_phase(db, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    w0 = _begin(service, pid, 0)
    w1 = _begin(service, pid, 1)
    with db.connect() as conn:
        shared = ledger.evidence_recorded(
            conn, pid, key="shared-evidence", digest="sha256:shared"
        )
        with worker_observation_scope(pid, w1.worker_id, w1.slot, w1.generation):
            linked = ledger.evidence_recorded(
                conn, pid, key="w1-evidence", digest="sha256:w1"
            )
    assert shared and linked
    inserted = service.reconcile_outcomes(pid)
    assert [(i["worker_id"], i["kind"]) for i in inserted] == [(w1.worker_id, "new_evidence")]
    states = service.list_states(pid)
    assert [s.phase for s in states] == ["EXPLORER", "EXPLORER", "EXPLORER"]
    assert [s.phase_revision for s in states] == [1, 1, 1]
    assert {o["worker_id"] for o in service.outcomes(pid)} == {w1.worker_id}
    assert service.get_state(pid, 0).revision == w0.revision
    moved = service.transition(
        pid, 0, w0.generation, "PLAN", expected_revision=w0.revision, candidates=CANDIDATES
    )
    assert moved.phase == "PLAN"
    assert service.get_state(pid, 1).phase == "EXPLORER"


def test_begin_turn_advances_generation_and_is_exclusive(db, clock, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    state = service.begin_turn(pid, 0)
    assert state is not None
    assert state.generation == 2
    assert state.revision == 2
    assert state.turn_active is True
    assert _dt(state.turn_started_at) == clock.now
    assert state.turn_start_outcome_id == 0
    assert state.phase == "EXPLORER"
    assert state.phase_revision == 1
    assert service.begin_turn(pid, 0) is None
    assert service.get_state(pid, 0).revision == state.revision
    assert service.begin_turn(pid, 99) is None
    with db.connect() as conn:
        run = conn.execute(
            "SELECT generation FROM worker_runs WHERE project_id=%s AND slot=0", (pid,)
        ).fetchone()
    assert run["generation"] == 2
    finished = service.finish_turn(pid, 0, state.generation, completed=True)
    again = service.begin_turn(pid, 0)
    assert again is not None
    assert again.generation == 3
    assert again.turn_active is True
    assert again.revision == finished.revision + 1


def test_begin_turn_waits_while_a_worker_job_is_active(db, clock):
    seen = []

    def probe(project_id, member, intent_id):
        seen.append((project_id, member, intent_id))
        return True

    guarded = WorkerService(db, clock=clock, owner=OWNER, active_jobs_probe=probe)
    pid = _project(db)
    guarded.bootstrap(pid, list(MEMBERS))
    before = guarded.get_state(pid, 0)
    assert guarded.begin_turn(pid, 0) is None
    assert seen == [(pid, "alpha", "worker:0")]
    after = guarded.get_state(pid, 0)
    assert after.revision == before.revision
    assert after.generation == 1
    assert after.turn_active is False


def test_finish_turn_counts_completed_turns_and_turn_outcomes(db, clock, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    state = _begin(service, pid, 0)
    _coverage(db, pid, "cov-1")
    assert service.record_coverage_outcome(pid, 0, state.generation, "cov-1") is True
    before_finish = service.get_state(pid, 0)
    assert before_finish.turn_active is True
    assert before_finish.turns_total == 0
    state = service.finish_turn(pid, 0, state.generation, completed=True)
    assert state.turn_active is False
    assert state.turns_total == 1
    assert state.idle_turns == 0
    assert _dt(state.last_turn_completed_at) == clock.now
    with db.connect() as conn:
        turn_rows = conn.execute(
            "SELECT slot, outcome_count, completed_at FROM worker_turns "
            "WHERE project_id=%s ORDER BY id",
            (pid,),
        ).fetchall()
    assert len(turn_rows) == 1
    assert turn_rows[0]["slot"] == 0
    assert turn_rows[0]["outcome_count"] == 1
    assert _dt(turn_rows[0]["completed_at"]) == clock.now
    same = service.finish_turn(pid, 0, state.generation)
    assert same.revision == state.revision
    assert same.turns_total == 1
    outcome_id = int(service.outcomes(pid)[0]["id"])
    second = _begin(service, pid, 0)
    assert second.generation == 3
    assert second.turn_start_outcome_id == outcome_id
    state = service.finish_turn(pid, 0, second.generation, completed=True)
    assert state.turns_total == 2
    assert state.idle_turns == 1
    with db.connect() as conn:
        turn_rows = conn.execute(
            "SELECT outcome_count FROM worker_turns WHERE project_id=%s ORDER BY id", (pid,)
        ).fetchall()
    assert [r["outcome_count"] for r in turn_rows] == [1, 0]
    latest = service.events(pid, limit=1)[0]
    assert latest["kind"] == "turn_finished"
    assert latest["payload"] == {"completed": True, "outcomes": 0, "error": ""}


def test_incomplete_turn_does_not_increment_turns_total(db, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    state = _begin(service, pid, 0)
    assert service.finish_turn(pid, 0, state.generation - 1, completed=True) is None
    still = service.get_state(pid, 0)
    assert still.turn_active is True
    assert still.turns_total == 0
    assert still.revision == state.revision
    state = service.finish_turn(pid, 0, state.generation, completed=False, error="worker crashed")
    assert state.turn_active is False
    assert state.turns_total == 0
    assert state.idle_turns == 0
    assert state.last_turn_completed_at is None
    assert state.revision == still.revision + 1
    with db.connect() as conn:
        assert conn.execute(
            "SELECT count(*) AS n FROM worker_turns WHERE project_id=%s", (pid,)
        ).fetchone()["n"] == 0
    event = service.events(pid, limit=1)[0]
    assert event["kind"] == "turn_finished"
    assert event["payload"] == {"completed": False, "outcomes": 0, "error": "worker crashed"}
    state = _begin(service, pid, 0)
    state = service.finish_turn(pid, 0, state.generation, completed=True)
    assert state.turns_total == 1
    assert state.idle_turns == 1


def test_idle_turns_grow_without_outcomes_and_reset_on_trusted_outcome(db, clock, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    for _ in range(2):
        state = _begin(service, pid, 0)
        state = service.finish_turn(pid, 0, state.generation, completed=True)
    assert state.turns_total == 2
    assert state.idle_turns == 2
    state = _begin(service, pid, 0)
    assert state.idle_turns == 2
    with db.connect() as conn:
        with worker_observation_scope(pid, state.worker_id, state.slot, state.generation):
            obs_id = ledger.evidence_recorded(
                conn, pid, key="idle-reset-evidence", digest="sha256:idle"
            )
    assert obs_id is not None
    assert service.get_state(pid, 0).idle_turns == 2
    inserted = service.reconcile_outcomes(pid, worker_id=state.worker_id)
    assert [(i["worker_id"], i["kind"]) for i in inserted] == [
        (state.worker_id, "new_evidence")
    ]
    after = service.get_state(pid, 0)
    assert after.idle_turns == 0
    assert after.consecutive_stall_episodes == 0
    assert _dt(after.last_outcome_at) == clock.now
    assert after.last_outcome_watermark == int(obs_id)
    assert after.turn_active is True
    after = service.finish_turn(pid, 0, state.generation, completed=True)
    assert after.turns_total == 3
    assert after.idle_turns == 0
    nxt = _begin(service, pid, 0)
    after = service.finish_turn(pid, 0, nxt.generation, completed=True)
    assert after.turns_total == 4
    assert after.idle_turns == 1


def test_set_status_rejects_stalled_and_stale_revision_and_blocks_turn_start(db, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    state = _begin(service, pid, 0)
    with pytest.raises(ValueError, match="worker tools may only report active, waiting or blocked"):
        service.set_status(
            pid, 0, state.generation, "stalled", expected_revision=state.revision
        )
    assert service.get_state(pid, 0).revision == state.revision
    with pytest.raises(StateConflict, match="stale worker revision"):
        service.set_status(
            pid, 0, state.generation, "waiting", expected_revision=state.revision - 1
        )
    state = service.set_status(
        pid, 0, state.generation, "blocked", expected_revision=state.revision, reason="needs network"
    )
    assert state.status == "blocked"
    assert state.blockers == ["needs network"]
    assert state.waiting_reason == "needs network"
    state = service.set_status(
        pid, 0, state.generation, "active", expected_revision=state.revision
    )
    assert state.status == "active"
    assert state.blockers == []
    assert state.waiting_reason == ""
    state = service.set_status(
        pid, 0, state.generation, "waiting",
        expected_revision=state.revision, reason="operator input",
    )
    assert state.status == "waiting"
    assert state.waiting_reason == "operator input"
    state = service.finish_turn(pid, 0, state.generation, completed=False)
    assert state.turn_active is False
    assert service.begin_turn(pid, 0) is None
    assert service.get_state(pid, 0).status == "waiting"


def test_claim_work_leases_foundation_work_exclusively_to_one_worker(db, clock, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    wa = _add_work(db, pid, "asset:admin", "Where is the admin login?")
    wb = _add_work(db, pid, "asset:api", "Which API leaks tokens?")
    w0 = _begin(service, pid, 0)
    w1 = _begin(service, pid, 1)
    claim = service.claim_work(pid, 0, w0.generation, work_id=wa)
    assert claim["work_id"] == wa
    assert claim["item_key"] == "asset:admin"
    assert claim["question"] == "Where is the admin login?"
    assert claim["already_held"] is False
    assert claim["lease_owner"].startswith(f"{OWNER}:{pid}:0:{w0.generation}:")
    assert claim["lease_token"]
    row = _work_row(db, pid, wa)
    assert row["status"] == "claimed"
    assert row["member"] == "alpha"
    assert row["lease_owner"] == claim["lease_owner"]
    assert row["lease_token"] == claim["lease_token"]
    assert row["attempts"] == 1
    assert _dt(row["lease_expires_at"]) > clock.now
    held = service.get_state(pid, 0)
    assert held.current_work_id == wa
    assert held.lease_state == {
        "lease_owner": claim["lease_owner"],
        "lease_token": claim["lease_token"],
        "work_id": wa,
        "slot": 0,
        "generation": w0.generation,
    }
    assert held.revision == w0.revision + 1
    assert held.phase == "EXPLORER"
    assert held.phase_revision == w0.phase_revision
    again = service.claim_work(pid, 0, w0.generation)
    assert again["already_held"] is True
    assert again["work_id"] == wa
    assert again["lease_token"] == claim["lease_token"]
    assert again["lease_owner"] == claim["lease_owner"]
    assert again["item_key"] == "asset:admin"
    assert again["question"] == "Where is the admin login?"
    assert service.get_state(pid, 0).revision == held.revision
    assert _work_row(db, pid, wa)["attempts"] == 1
    before = service.get_state(pid, 1)
    with pytest.raises(ValueError, match="no claimable Foundation work is available"):
        service.claim_work(pid, 1, w1.generation, work_id=wa)
    after = service.get_state(pid, 1)
    assert after.revision == before.revision
    assert after.current_work_id is None
    assert after.lease_state == {}
    assert _work_row(db, pid, wa)["lease_owner"] == claim["lease_owner"]
    other = service.claim_work(pid, 1, w1.generation)
    assert other["work_id"] == wb
    assert other["item_key"] == "asset:api"
    assert other["already_held"] is False
    assert other["lease_owner"].startswith(f"{OWNER}:{pid}:1:{w1.generation}:")
    assert other["lease_token"] != claim["lease_token"]
    assert service.get_state(pid, 1).current_work_id == wb
    assert _work_row(db, pid, wb)["member"] == "beta"


def test_release_work_reopens_foundation_item_and_preserves_phase_and_question(db, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    wa = _add_work(db, pid, "asset:admin", "Where is the admin login?")
    wb = _add_work(db, pid, "asset:api", "Which API leaks tokens?")
    state = _begin(service, pid, 0)
    state = service.set_focus(
        pid, 0, state.generation, expected_revision=state.revision,
        focus_question="Where is the admin login?", next_action="Probe /login once",
    )
    state = service.transition(
        pid, 0, state.generation, "PLAN", expected_revision=state.revision, candidates=CANDIDATES
    )
    phase_revision = state.phase_revision
    before_claim_revision = state.revision
    service.claim_work(pid, 0, state.generation, work_id=wa)
    assert service.get_state(pid, 0).revision == before_claim_revision + 1
    state = service.release_work(pid, 0, state.generation)
    assert state.current_work_id is None
    assert state.lease_state == {}
    assert state.phase == "PLAN"
    assert state.focus_question == "Where is the admin login?"
    assert state.next_action == "Probe /login once"
    assert state.candidates == CANDIDATES
    assert state.phase_revision == phase_revision
    assert state.revision == before_claim_revision + 2
    row = _work_row(db, pid, wa)
    assert row["status"] == "open"
    assert row["member"] is None
    assert row["lease_owner"] is None
    assert row["lease_token"] is None
    assert row["lease_expires_at"] is None
    same = service.release_work(pid, 0, state.generation)
    assert same.revision == state.revision
    assert same.current_work_id is None
    w1 = _begin(service, pid, 1)
    other = service.claim_work(pid, 1, w1.generation, work_id=wa)
    assert other["work_id"] == wa
    assert other["already_held"] is False
    assert other["lease_owner"].startswith(f"{OWNER}:{pid}:1:{w1.generation}:")
    assert service.get_state(pid, 1).current_work_id == wa
    nxt = service.claim_work(pid, 0, state.generation, work_id=wb)
    assert nxt["work_id"] == wb
    assert nxt["lease_owner"].startswith(f"{OWNER}:{pid}:0:{state.generation}:")
    after = service.get_state(pid, 0)
    assert after.current_work_id == wb
    assert after.phase == "PLAN"
    assert after.focus_question == "Where is the admin login?"
    assert after.phase_revision == phase_revision
    assert after.candidates == CANDIDATES


def test_heartbeat_work_renews_lease_and_is_noop_without_work(db, clock, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    state = _begin(service, pid, 0)
    rev = state.revision
    assert service.heartbeat_work(pid, 0, state.generation) is True
    assert service.get_state(pid, 0).revision == rev
    wa = _add_work(db, pid, "asset:admin", "Where is the admin login?")
    claim = service.claim_work(pid, 0, state.generation, work_id=wa)
    held = service.get_state(pid, 0)
    rev = held.revision
    with db.connect() as conn:
        conn.execute(
            "UPDATE foundation_work SET lease_expires_at=%s WHERE project_id=%s AND id=%s",
            (clock.now + timedelta(seconds=30), pid, wa),
        )
    assert service.heartbeat_work(pid, 0, state.generation) is True
    row = _work_row(db, pid, wa)
    assert _dt(row["lease_expires_at"]) > clock.now + timedelta(seconds=60)
    assert row["lease_owner"] == claim["lease_owner"]
    assert row["lease_token"] == claim["lease_token"]
    after = service.get_state(pid, 0)
    assert after.revision == rev
    assert after.current_work_id == wa
    assert after.lease_state["lease_token"] == claim["lease_token"]
    with pytest.raises(StateConflict, match="stale worker generation"):
        service.heartbeat_work(pid, 0, state.generation - 1)


def test_heartbeat_after_lease_stolen_clears_worker_lease(db, clock, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    w0 = _begin(service, pid, 0)
    w1 = _begin(service, pid, 1)
    wa = _add_work(db, pid, "asset:admin", "Where is the admin login?")
    claim = service.claim_work(pid, 0, w0.generation, work_id=wa)
    with db.connect() as conn:
        conn.execute(
            "UPDATE foundation_work SET lease_expires_at=%s WHERE project_id=%s AND id=%s",
            (clock.now - timedelta(minutes=5), pid, wa),
        )
    stolen = service.claim_work(pid, 1, w1.generation, work_id=wa)
    assert stolen["work_id"] == wa
    assert stolen["already_held"] is False
    assert stolen["lease_owner"].startswith(f"{OWNER}:{pid}:1:{w1.generation}:")
    assert stolen["lease_token"] != claim["lease_token"]
    before = service.get_state(pid, 0)
    assert service.heartbeat_work(pid, 0, w0.generation) is False
    after = service.get_state(pid, 0)
    assert after.current_work_id is None
    assert after.lease_state == {}
    assert after.revision == before.revision + 1
    assert after.phase == "EXPLORER"
    assert after.phase_revision == w0.phase_revision
    latest = service.events(pid, limit=1)[0]
    assert latest["kind"] == "lease_lost"
    assert latest["payload"] == {"work_id": wa}
    assert latest["worker_id"] == w0.worker_id
    row = _work_row(db, pid, wa)
    assert row["lease_owner"] == stolen["lease_owner"]
    assert row["lease_token"] == stolen["lease_token"]
    alive = service.get_state(pid, 1)
    assert alive.current_work_id == wa
    assert alive.lease_state["lease_token"] == stolen["lease_token"]
    wb = _add_work(db, pid, "asset:next", "What should we probe next?")
    got = service.claim_work(pid, 0, w0.generation, work_id=wb)
    assert got["work_id"] == wb
    assert got["already_held"] is False
    assert service.get_state(pid, 0).current_work_id == wb


def test_begin_turn_keeps_live_lease_and_drops_expired_lease(db, clock, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    state = _begin(service, pid, 0)
    wa = _add_work(db, pid, "asset:admin", "Where is the admin login?")
    claim = service.claim_work(pid, 0, state.generation, work_id=wa)
    state = service.finish_turn(pid, 0, state.generation, completed=True)
    clock.advance(seconds=60)
    state = service.begin_turn(pid, 0)
    assert state is not None
    assert state.generation == 3
    assert state.current_work_id == wa
    assert state.lease_state["lease_token"] == claim["lease_token"]
    state = service.finish_turn(pid, 0, state.generation, completed=False)
    assert state.current_work_id == wa
    with db.connect() as conn:
        conn.execute(
            "UPDATE foundation_work SET lease_expires_at=%s WHERE project_id=%s AND id=%s",
            (clock.now - timedelta(seconds=1), pid, wa),
        )
    rev = state.revision
    state = service.begin_turn(pid, 0)
    assert state is not None
    assert state.generation == 4
    assert state.current_work_id is None
    assert state.lease_state == {}
    assert state.revision == rev + 2
    events = service.events(pid, limit=2)
    assert events[0]["kind"] == "turn_started"
    assert events[1]["kind"] == "lease_lost"
    assert events[1]["payload"] == {"work_id": wa}
    assert events[1]["worker_id"] == state.worker_id
    row = _work_row(db, pid, wa)
    assert row["status"] == "claimed"
    assert row["lease_owner"] == claim["lease_owner"]


def test_record_coverage_outcome_records_valid_tested_coverage_once(db, clock, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    state = _begin(service, pid, 0)
    _coverage(
        db, pid, "cov-pending", state="pending",
        data={"asset_id": "asset:web", "test": "http probe", "evidence_ids": ["evidence:1"]},
    )
    _coverage(
        db, pid, "cov-empty", state="tested",
        data={"asset_id": "asset:web", "test": "http probe", "evidence_ids": []},
    )
    _coverage(
        db, pid, "cov-blank", state="tested",
        data={"asset_id": "asset:web", "test": "http probe", "evidence_ids": [" ", None]},
    )
    before = service.get_state(pid, 0)
    for cid in ("cov-pending", "cov-empty", "cov-blank", "cov-missing"):
        assert service.record_coverage_outcome(pid, 0, state.generation, cid) is False
    unchanged = service.get_state(pid, 0)
    assert unchanged.revision == before.revision
    assert service.outcomes(pid) == []
    _coverage(
        db, pid, "cov-evidence", state="tested",
        data={"asset_id": "asset:web", "test": "http probe", "evidence_ids": ["evidence:1"]},
    )
    assert service.record_coverage_outcome(pid, 0, state.generation, "cov-evidence") is True
    after = service.get_state(pid, 0)
    assert after.revision == before.revision + 1
    assert _dt(after.last_outcome_at) == clock.now
    assert after.idle_turns == 0
    assert after.last_outcome_watermark == 0
    rows = service.outcomes(pid)
    assert len(rows) == 1
    outcome = rows[0]
    assert outcome["kind"] == "coverage_tested"
    assert outcome["source_kind"] == "pentest_record"
    assert outcome["source_ref"] == "cov-evidence"
    assert outcome["observation_id"] is None
    assert outcome["dedupe_key"] == "coverage:cov-evidence"
    assert outcome["worker_id"] == state.worker_id
    assert outcome["slot"] == 0
    assert outcome["payload"] == {
        "state": "tested", "asset_id": "asset:web", "test": "http probe"
    }
    event = service.events(pid, limit=1)[0]
    assert event["kind"] == "outcome_recorded"
    assert event["payload"]["kind"] == "coverage_tested"
    rev = after.revision
    assert service.record_coverage_outcome(pid, 0, state.generation, "cov-evidence") is False
    assert service.get_state(pid, 0).revision == rev
    assert len(service.outcomes(pid)) == 1
    _coverage(
        db, pid, "cov-fallback", state="tested",
        data={"asset_id": "asset:api", "test": "token probe", "evidence": ["evidence:2"]},
    )
    assert service.record_coverage_outcome(pid, 0, state.generation, "cov-fallback") is True
    fallback = service.outcomes(pid, limit=1)[0]
    assert fallback["source_ref"] == "cov-fallback"
    assert fallback["payload"] == {
        "state": "tested", "asset_id": "asset:api", "test": "token probe"
    }


def test_reconcile_outcomes_uses_only_attributed_trusted_observations(db, clock, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    w0 = _begin(service, pid, 0)
    w1 = _begin(service, pid, 1)
    with db.connect() as conn:
        with worker_observation_scope(pid, w0.worker_id, w0.slot, w0.generation):
            ev_w0 = ledger.evidence_recorded(
                conn, pid, key="evidence-w0", digest="sha256:aaa"
            )
            finding_conf = ledger.finding_recorded(conn, pid, key="finding-1", state="confirmed")
            ledger.finding_recorded(conn, pid, key="finding-2", state="candidate")
            finding_rej = ledger.finding_rejected(
                conn, pid, key="finding-3", review_id="review-3"
            )
            flag = ledger.flag_accepted(
                conn, pid, candidate="flag{test}", source="member:alpha", submission_id="sub-1"
            )
            ledger.evidence_recorded(conn, pid, key="evidence-blank", digest="")
            note = foundation.record(
                conn, pid, kind="worker_note", source_kind="test", source_ref="note:1",
                payload={"text": "hello"}, dedupe_key="note:1",
            )
        with worker_observation_scope(pid, w1.worker_id, w1.slot, w1.generation):
            ev_w1 = ledger.evidence_recorded(
                conn, pid, key="evidence-w1", digest="sha256:bbb"
            )
        shared = ledger.evidence_recorded(
            conn, pid, key="evidence-shared", digest="sha256:ccc"
        )
    assert all(value is not None for value in (
        ev_w0, finding_conf, finding_rej, flag, note, ev_w1, shared
    ))
    with db.connect() as conn:
        linked_w0 = conn.execute(
            "SELECT count(*) AS n FROM worker_observation_links WHERE worker_id=%s",
            (w0.worker_id,),
        ).fetchone()["n"]
        linked_w1 = conn.execute(
            "SELECT count(*) AS n FROM worker_observation_links WHERE worker_id=%s",
            (w1.worker_id,),
        ).fetchone()["n"]
    assert linked_w0 == 7
    assert linked_w1 == 1
    only_w0 = service.reconcile_outcomes(pid, worker_id=w0.worker_id)
    got = {(i["worker_id"], i["kind"], i["source_ref"], i["observation_id"]) for i in only_w0}
    assert got == {
        (w0.worker_id, "new_evidence", "evidence-w0", ev_w0),
        (w0.worker_id, "finding_confirmed", "finding-1", finding_conf),
        (w0.worker_id, "finding_rejected", "review-3", finding_rej),
        (w0.worker_id, "flag_accepted", "member:alpha", flag),
    }
    assert service.outcomes(pid, worker_id=w1.worker_id) == []
    assert service.get_state(pid, 1).revision == w1.revision
    rows0 = service.outcomes(pid, worker_id=w0.worker_id)
    assert len(rows0) == 4
    by_kind = {row["kind"]: row for row in rows0}
    assert by_kind["new_evidence"]["source_kind"] == "foundation_observation"
    assert by_kind["new_evidence"]["observation_id"] == ev_w0
    assert by_kind["new_evidence"]["dedupe_key"] == f"obs:{ev_w0}:evidence_recorded"
    assert by_kind["new_evidence"]["payload"] == {
        "observation_kind": "evidence_recorded", "digest": "sha256:aaa"
    }
    assert by_kind["finding_confirmed"]["observation_id"] == finding_conf
    assert by_kind["finding_confirmed"]["source_ref"] == "finding-1"
    assert by_kind["finding_confirmed"]["dedupe_key"] == f"obs:{finding_conf}:finding_recorded"
    assert by_kind["finding_confirmed"]["payload"] == {
        "observation_kind": "finding_recorded", "digest": None
    }
    assert by_kind["finding_rejected"]["observation_id"] == finding_rej
    assert by_kind["finding_rejected"]["payload"] == {
        "observation_kind": "finding_rejected", "digest": None
    }
    assert by_kind["flag_accepted"]["observation_id"] == flag
    assert by_kind["flag_accepted"]["payload"] == {
        "observation_kind": "flag_accepted", "digest": None
    }
    assert all(row["source_kind"] == "foundation_observation" for row in rows0)
    w0_after = service.get_state(pid, 0)
    assert w0_after.last_outcome_watermark in {ev_w0, finding_conf, finding_rej, flag}
    assert w0_after.last_outcome_watermark > 0
    inserted = service.reconcile_outcomes(pid)
    assert {(i["worker_id"], i["kind"], i["source_ref"], i["observation_id"]) for i in inserted} == {
        (w1.worker_id, "new_evidence", "evidence-w1", ev_w1),
    }
    rows1 = service.outcomes(pid, worker_id=w1.worker_id)
    assert len(rows1) == 1
    assert rows1[0]["kind"] == "new_evidence"
    assert rows1[0]["payload"] == {
        "observation_kind": "evidence_recorded", "digest": "sha256:bbb"
    }
    assert service.get_state(pid, 1).last_outcome_watermark == ev_w1
    assert service.reconcile_outcomes(pid) == []
    assert service.reconcile_outcomes(pid, worker_id=w1.worker_id) == []
    assert len(service.outcomes(pid)) == 5
    excluded_sources = {"evidence-blank", "note:1", "evidence-shared", "finding-2"}
    assert not ({row["source_ref"] for row in service.outcomes(pid)} & excluded_sources)


def test_reconcile_outcomes_records_supported_required_judgments(db, clock, service):
    pid = _project(db)
    with db.connect() as conn:
        foundation.create_contract(
            conn, pid, objective="Find the flag", policy="verified_flag",
            items=[
                {"key": "flag", "kind": "flag", "required": True},
                {"key": "goal", "kind": "goal", "required": True},
                {"key": "optional", "kind": "goal", "required": False},
                {"key": "other", "kind": "goal", "required": True},
                {"key": "weak", "kind": "goal", "required": True},
                {"key": "zero", "kind": "goal", "required": True},
                {"key": "unlinked", "kind": "goal", "required": True},
            ],
        )
    service.bootstrap(pid, list(MEMBERS))
    w0 = _begin(service, pid, 0)
    w1 = _begin(service, pid, 1)
    with db.connect() as conn:
        with worker_observation_scope(pid, w0.worker_id, w0.slot, w0.generation):
            obs0 = ledger.evidence_recorded(conn, pid, key="ev-judge-0", digest="sha256:j0")
        with worker_observation_scope(pid, w1.worker_id, w1.slot, w1.generation):
            obs1 = ledger.evidence_recorded(conn, pid, key="ev-judge-1", digest="sha256:j1")
        shared = ledger.evidence_recorded(conn, pid, key="ev-shared", digest="sha256:shared")
    _judgment(db, pid, "flag", "supported", obs0)
    _judgment(db, pid, "goal", "supported", obs0)
    _judgment(db, pid, "optional", "supported", obs0)
    _judgment(db, pid, "other", "supported", obs1)
    _judgment(db, pid, "weak", "insufficient", obs0)
    _judgment(db, pid, "zero", "supported", 0)
    _judgment(db, pid, "unlinked", "supported", shared)
    only_w0 = service.reconcile_outcomes(pid, worker_id=w0.worker_id)
    assert {
        (i["worker_id"], i["kind"], i["source_ref"], i["observation_id"]) for i in only_w0
    } == {
        (w0.worker_id, "new_evidence", "ev-judge-0", obs0),
        (w0.worker_id, "required_item_supported", "flag", obs0),
        (w0.worker_id, "required_item_supported", "goal", obs0),
    }
    rows0 = service.outcomes(pid, worker_id=w0.worker_id)
    assert len(rows0) == 3
    judgments0 = {r["source_ref"]: r for r in rows0 if r["kind"] == "required_item_supported"}
    assert set(judgments0) == {"flag", "goal"}
    for key, row in judgments0.items():
        assert row["source_kind"] == "foundation_judgment"
        assert row["observation_id"] == obs0
        assert row["dedupe_key"] == f"judgment:{key}:{obs0}"
        assert row["payload"] == {"item_key": key}
    assert service.get_state(pid, 0).last_outcome_watermark == obs0
    inserted = service.reconcile_outcomes(pid)
    assert {
        (i["worker_id"], i["kind"], i["source_ref"], i["observation_id"]) for i in inserted
    } == {
        (w1.worker_id, "new_evidence", "ev-judge-1", obs1),
        (w1.worker_id, "required_item_supported", "other", obs1),
    }
    all_rows = service.outcomes(pid)
    assert len(all_rows) == 5
    judgment_sources = {
        r["source_ref"] for r in all_rows if r["kind"] == "required_item_supported"
    }
    assert judgment_sources == {"flag", "goal", "other"}
    assert service.get_state(pid, 1).last_outcome_watermark == obs1
    assert service.reconcile_outcomes(pid) == []
    assert len(service.outcomes(pid)) == 5


def test_trusted_outcome_resets_idle_cooldown_and_stall_episode(db, clock, service):
    pid = _project(db)
    service.bootstrap(pid, list(MEMBERS))
    state = _begin(service, pid, 0)
    stalled_until = clock.now + timedelta(minutes=30)
    with db.connect() as conn:
        row = conn.execute(
            "SELECT worker_id FROM worker_states WHERE project_id=%s AND slot=0", (pid,)
        ).fetchone()
        worker_id = int(row["worker_id"])
        conn.execute(
            "UPDATE worker_states SET idle_turns=4, consecutive_stall_episodes=2, "
            "next_advisor_eligible_at=%s, status='stalled' WHERE worker_id=%s",
            (stalled_until, worker_id),
        )
        request = conn.execute(
            "INSERT INTO advisor_requests "
            "(project_id, worker_slot, worker_id, reason, episode, status, created_at, updated_at) "
            "VALUES (%s, 0, %s, 'stall', 0, 'pending', %s, %s) RETURNING id",
            (pid, worker_id, clock.now, clock.now),
        ).fetchone()
        request_id = int(request["id"])
    stalled = service.get_state(pid, 0)
    assert stalled.idle_turns == 4
    assert stalled.consecutive_stall_episodes == 2
    assert _dt(stalled.next_advisor_eligible_at) == stalled_until
    assert stalled.status == "stalled"
    _coverage(db, pid, "cov-invalid", evidence_ids=())
    assert service.record_coverage_outcome(pid, 0, state.generation, "cov-invalid") is False
    unchanged = service.get_state(pid, 0)
    assert unchanged.idle_turns == 4
    assert unchanged.consecutive_stall_episodes == 2
    assert unchanged.status == "stalled"
    assert _dt(unchanged.next_advisor_eligible_at) == stalled_until
    with db.connect() as conn:
        assert conn.execute(
            "SELECT status FROM advisor_requests WHERE id=%s", (request_id,)
        ).fetchone()["status"] == "pending"
    _coverage(db, pid, "cov-valid")
    before_rev = unchanged.revision
    assert service.record_coverage_outcome(pid, 0, state.generation, "cov-valid") is True
    after = service.get_state(pid, 0)
    assert after.idle_turns == 0
    assert after.consecutive_stall_episodes == 0
    assert after.next_advisor_eligible_at is None
    assert after.status == "active"
    assert _dt(after.last_outcome_at) == clock.now
    assert after.last_outcome_watermark == 0
    assert after.revision == before_rev + 1
    with db.connect() as conn:
        assert conn.execute(
            "SELECT status FROM advisor_requests WHERE id=%s", (request_id,)
        ).fetchone()["status"] == "abandoned"
    after = service.finish_turn(pid, 0, state.generation, completed=True)
    assert after.turns_total == 1
    assert after.idle_turns == 0
    nxt = _begin(service, pid, 0)
    after = service.finish_turn(pid, 0, nxt.generation, completed=True)
    assert after.idle_turns == 1
