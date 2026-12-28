from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

from backend.persistence.database import Database
from backend.projects.ids import next_project_id, utcnow
from backend.workers.advisor import AdviceError, AdvisorService, SYSTEM_PROMPT, validate_advice
from backend.workers.service import WorkerService

pytestmark = pytest.mark.postgres

BASE = datetime(2026, 3, 1, 8, 0, 0, tzinfo=timezone.utc)
MEMBERS = ("alpha", "beta", "gamma")
FORBIDDEN_KEYS = {
    "actions",
    "action",
    "command",
    "goal",
    "add_goal",
    "plan_work",
    "add_intent",
    "dispatch_member",
    "stop_member",
    "goaler",
    "planner",
}
PAYLOAD_KEYS = {
    "slot",
    "direction",
    "next_question",
    "hypotheses",
    "probes",
    "dead_ends",
    "goal_proposals",
    "untrusted_advice",
    "source",
    "request_id",
}


class Clock:
    def __init__(self, now: datetime = BASE):
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta) -> datetime:
        self.now = self.now + timedelta(**delta)
        return self.now


@pytest.fixture
def db():
    database = Database().configure(skip_if_migrated=True)
    try:
        yield database
    finally:
        database.close()


def _runtime(**overrides):
    values = {
        "max_members_per_project": 3,
        "worker_capacity": 3,
        "worker_stall_seconds": 1800,
        "worker_stall_turns": 6,
        "worker_stall_cooldown_seconds": 1800,
        "worker_stall_episodes": 3,
        "worker_advisor_lease_seconds": 300,
        "worker_advisor_retry_seconds": 15,
    }
    values.update(overrides)
    return SimpleNamespace(runtime=SimpleNamespace(**values))


def _make(db, clock, *, generator=None, probe=None, **overrides):
    config = _runtime(**overrides)
    service = WorkerService(db, config, clock=clock, active_jobs_probe=probe)
    advisor = AdvisorService(db, service, config, clock=clock, generator=generator)
    return service, advisor


def _project(conn, title="advisor") -> str:
    pid = next_project_id(conn)
    now = utcnow()
    conn.execute(
        "INSERT INTO projects (id, title, category, status, log_filename, created_at, updated_at) "
        "VALUES (%s, %s, 'web', 'created', %s, %s, %s)",
        (pid, title, f"{pid}.jsonl", now, now),
    )
    return pid


def _contract(conn, pid) -> None:
    now = utcnow()
    conn.execute(
        "INSERT INTO foundation_contracts "
        "(project_id, version, objective, scope, policy, permissions, budget, stop_conditions, "
        "created_by, change_reason, created_at) "
        "VALUES (%s, 1, 'Find the flag', 'web target', 'read-only first', %s, %s, %s, "
        "'operator', 'advisor test', %s)",
        (
            pid,
            Jsonb({"scope_epoch": 1}),
            Jsonb({"tokens": 10000}),
            Jsonb(["stop when flag verified"]),
            now,
        ),
    )
    for key, kind, required, description in (
        ("flag", "flag", True, "flag"),
        ("web", "goal", True, "prove the web login"),
        ("api", "goal", False, "optional api check"),
    ):
        conn.execute(
            "INSERT INTO foundation_items "
            "(project_id, contract_version, item_key, kind, required, target, criteria, created_at) "
            "VALUES (%s, 1, %s, %s, %s, %s, %s, %s)",
            (
                pid,
                key,
                kind,
                required,
                Jsonb({"host": "target.test"}),
                Jsonb({"description": description}),
                now,
            ),
        )


def _new_project(conn) -> str:
    pid = _project(conn)
    _contract(conn, pid)
    return pid


def _advice(slots, *, prefix="Explore", goal_proposals=None):
    return {
        "reason": "test advice",
        "workers": [
            {
                "slot": slot,
                "direction": f"{prefix} slot {slot}",
                "hypotheses": [{"claim": f"claim {slot}", "why": "needs evidence", "refs": []}],
                "probes": [{"probe": f"probe {slot}", "why": "discriminate", "refs": []}],
                "dead_ends": [],
                "goal_proposals": list(goal_proposals or []),
                "next_question": f"next question {slot}",
            }
            for slot in slots
        ],
    }


def _bootstrap_generator(calls=None):
    def generator(prompt, system_prompt):
        if calls is not None:
            calls.append((prompt, system_prompt))
        return json.dumps(_advice([0, 1, 2]))

    return generator


def _scripted_generator(calls=None, *, stalled=None):
    def generator(prompt, system_prompt):
        if calls is not None:
            calls.append((prompt, system_prompt))
        if prompt.startswith("bootstrap:"):
            return json.dumps(_advice([0, 1, 2]))
        return json.dumps(stalled if stalled is not None else _advice([0]))

    return generator


def _complete_turns(service, pid, slot, count):
    for _ in range(count):
        state = service.begin_turn(pid, slot)
        assert state is not None
        service.finish_turn(pid, slot, state.generation, completed=True)


def _state_row(conn, pid, slot=0):
    return conn.execute(
        "SELECT * FROM worker_states WHERE project_id=%s AND slot=%s", (pid, slot)
    ).fetchone()


def _dt(value):
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value


def _walk_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _walk_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_keys(item)


def _assert_untrusted_brief(payload, *, source):
    assert payload["untrusted_advice"] is True
    assert payload["source"] == source
    assert set(payload) == PAYLOAD_KEYS
    assert not (set(_walk_keys(payload)) & FORBIDDEN_KEYS)


def _foundation_state(conn, pid):
    from backend.foundation import controller as foundation_controller

    return {
        "contracts": conn.execute(
            "SELECT * FROM foundation_contracts WHERE project_id=%s ORDER BY version", (pid,)
        ).fetchall(),
        "items": conn.execute(
            "SELECT * FROM foundation_items WHERE project_id=%s ORDER BY contract_version, item_key",
            (pid,),
        ).fetchall(),
        "judgments": conn.execute(
            "SELECT * FROM foundation_judgments WHERE project_id=%s ORDER BY item_key", (pid,)
        ).fetchall(),
        "observations": conn.execute(
            "SELECT * FROM foundation_observations WHERE project_id=%s ORDER BY id", (pid,)
        ).fetchall(),
        "summary": foundation_controller.summary(conn, pid, read_only=True),
    }


def _record_evidence_outcome(db, service, pid, slot, *, key):
    now = service.clock()
    with db.connect() as conn:
        state = _state_row(conn, pid, slot)
        observation = conn.execute(
            "INSERT INTO foundation_observations "
            "(project_id, contract_version, kind, source_kind, source_ref, payload, observed_at, dedupe_key) "
            "VALUES (%s, 1, 'evidence_recorded', 'tool', %s, %s, %s, %s) RETURNING id",
            (pid, f"probe:{key}", Jsonb({"digest": f"sha256:{key}"}), now, f"obs:{key}"),
        ).fetchone()
        conn.execute(
            "INSERT INTO worker_observation_links (observation_id, worker_id, project_id) "
            "VALUES (%s, %s, %s)",
            (observation["id"], state["worker_id"], pid),
        )
        worker_id = state["worker_id"]
    inserted = service.reconcile_outcomes(pid)
    assert inserted and inserted[0]["worker_id"] == worker_id
    return inserted


# -- advice schema ----------------------------------------------------


def test_validate_advice_requires_exact_slots():
    cleaned = validate_advice(_advice([0, 1, 2]), slots=[0, 1, 2], bootstrap=True)
    assert sorted(cleaned["workers"]) == [0, 1, 2]
    assert cleaned["workers"][1]["direction"] == "Explore slot 1"

    with pytest.raises(AdviceError, match="exactly slots"):
        validate_advice(_advice([0, 1]), slots=[0, 1, 2], bootstrap=True)

    extra = _advice([0, 1, 2, 3])
    with pytest.raises(AdviceError, match="unexpected or duplicate slot"):
        validate_advice(extra, slots=[0, 1, 2], bootstrap=True)

    duplicate = _advice([0, 1, 2])
    duplicate["workers"][2]["slot"] = 1
    with pytest.raises(AdviceError, match="unexpected or duplicate slot"):
        validate_advice(duplicate, slots=[0, 1, 2], bootstrap=True)

    with pytest.raises(AdviceError, match="unexpected or duplicate slot"):
        validate_advice(_advice([0, 1, 2]), slots=[0], bootstrap=False)

    with pytest.raises(AdviceError, match="concrete direction"):
        validate_advice({"workers": [{"slot": 0}]}, slots=[0], bootstrap=False)

    same = _advice([0, 1, 2])
    for item in same["workers"]:
        item["direction"] = "same"
    with pytest.raises(AdviceError, match="distinct"):
        validate_advice(same, slots=[0, 1, 2], bootstrap=True)
    kept = validate_advice(same, slots=[0, 1, 2], bootstrap=False)
    assert kept["workers"][0]["direction"] == "same"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda payload: payload.update({"actions": [{"kind": "add_goal"}]}),
        lambda payload: payload["workers"][0].update({"command": "curl target"}),
        lambda payload: payload["workers"][1]["hypotheses"][0].update({"command": "sqlmap"}),
        lambda payload: payload["workers"][2]["probes"][0].update({"goal": "rewrite contract"}),
        lambda payload: payload["workers"][0]["probes"][0].update({"add_goal": "new goal"}),
        lambda payload: payload["workers"][1]["probes"][0].update({"plan_work": "dispatch"}),
        lambda payload: payload["workers"][2]["probes"][0].update({"dispatch_member": "alpha"}),
        lambda payload: payload["workers"][2]["goal_proposals"].append(
            {"change": "c", "reason": "r", "refs": [], "payload": {"command": "write"}}
        ),
        lambda payload: payload["workers"][0]["probes"][0].update({"nested": {"actions": []}}),
    ],
)
def test_validate_advice_rejects_action_fields_at_any_depth(mutate):
    payload = _advice([0, 1, 2])
    mutate(payload)
    with pytest.raises(AdviceError, match="action fields"):
        validate_advice(payload, slots=[0, 1, 2], bootstrap=True)


def test_validate_advice_goal_proposals_are_text_only():
    proposals = [
        {"change": "drop the flag item", "reason": "cheaper path", "refs": ["flag"], "apply": True}
    ]
    payload = _advice([0, 1, 2])
    payload["workers"][0]["goal_proposals"] = proposals
    cleaned = validate_advice(payload, slots=[0, 1, 2], bootstrap=True)["workers"][0]["goal_proposals"]
    assert cleaned == [{"change": "drop the flag item", "reason": "cheaper path", "refs": ["flag"]}]


# -- bootstrap --------------------------------------------------------


def test_bootstrap_request_is_created_and_processed_once(db):
    clock = Clock()
    calls = []
    service, advisor = _make(db, clock, generator=_bootstrap_generator(calls))
    with db.connect() as conn:
        pid = _new_project(conn)
    boot = service.bootstrap(pid, list(MEMBERS))
    assert boot["status"] == "pending"

    first = advisor.enqueue_bootstrap(pid)
    assert isinstance(first, int)
    assert advisor.enqueue_bootstrap(pid) == first
    with db.connect() as conn:
        requests = conn.execute(
            "SELECT * FROM advisor_requests WHERE project_id=%s", (pid,)
        ).fetchall()
        assert [row["id"] for row in requests] == [first]
        pending = requests[0]
        assert pending["reason"] == "bootstrap"
        assert pending["episode"] == 0
        assert pending["worker_slot"] == -1
        assert pending["worker_id"] is None
        assert pending["status"] == "pending"
        assert [row["slot"] for row in pending["snapshot"]["workers"]] == [0, 1, 2]
        assert "outcome_watermark" in pending["input_revision"]

    result = advisor.process_next(pid)
    assert result == {"id": first, "status": "delivered", "fallback": False, "slots": [0, 1, 2]}
    assert len(calls) == 1
    prompt, system_prompt = calls[0]
    assert prompt.startswith("bootstrap:")
    assert system_prompt == SYSTEM_PROMPT

    assert advisor.process_next(pid) is None
    assert len(calls) == 1
    assert advisor.enqueue_bootstrap(pid) == first

    _, restarted = _make(db, clock, generator=_bootstrap_generator(calls))
    assert restarted.process_next(pid) is None
    assert restarted.enqueue_bootstrap(pid) == first
    assert len(calls) == 1

    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM advisor_requests WHERE project_id=%s", (pid,)
            ).fetchone()["n"]
            == 1
        )
        request = conn.execute("SELECT * FROM advisor_requests WHERE id=%s", (first,)).fetchone()
        assert request["status"] == "delivered"
        assert request["attempt_count"] == 1
        assert request["lease_owner"] is None
        assert request["lease_expires_at"] is None
        assert request["delivered_at"] is not None
        assert request["error"] is None
        boot = conn.execute(
            "SELECT * FROM worker_bootstraps WHERE project_id=%s", (pid,)
        ).fetchone()
        assert boot["status"] == "complete"
        assert boot["fallback"] is False
        assert boot["request_id"] == first


def test_bootstrap_success_writes_untrusted_briefs_and_completes(db):
    clock = Clock()
    directions = ["Map the login surface", "Probe the api", "Review flag evidence"]
    calls = []

    def generator(prompt, system_prompt):
        calls.append(prompt)
        payload = _advice([0, 1, 2])
        for index, item in enumerate(payload["workers"]):
            item["direction"] = directions[index]
        return json.dumps(payload)

    service, advisor = _make(db, clock, generator=generator)
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    with db.connect() as conn:
        before_states = conn.execute(
            "SELECT * FROM worker_states WHERE project_id=%s ORDER BY slot", (pid,)
        ).fetchall()
    result = advisor.process_next(pid)
    assert result["status"] == "delivered" and result["fallback"] is False
    assert len(calls) == 1

    with db.connect() as conn:
        states = conn.execute(
            "SELECT * FROM worker_states WHERE project_id=%s ORDER BY slot", (pid,)
        ).fetchall()
        briefs = conn.execute(
            "SELECT * FROM advisor_briefs WHERE project_id=%s ORDER BY worker_slot", (pid,)
        ).fetchall()
        inbox = conn.execute(
            "SELECT * FROM worker_inbox WHERE project_id=%s ORDER BY worker_slot", (pid,)
        ).fetchall()
        boot = conn.execute(
            "SELECT * FROM worker_bootstraps WHERE project_id=%s", (pid,)
        ).fetchone()
        request = conn.execute(
            "SELECT * FROM advisor_requests WHERE id=%s", (result["id"],)
        ).fetchone()
        events = conn.execute(
            "SELECT kind FROM worker_events WHERE project_id=%s AND kind='advisor_delivered'",
            (pid,),
        ).fetchall()
    assert len(states) == 3 and len(briefs) == 3 and len(inbox) == 3
    assert len(events) == 1
    for index in range(3):
        state = states[index]
        brief = briefs[index]
        box = inbox[index]
        payload = brief["payload"]
        assert brief["kind"] == "bootstrap"
        assert brief["request_id"] == result["id"]
        assert brief["worker_slot"] == index
        assert payload["slot"] == index
        assert payload["direction"] == directions[index]
        _assert_untrusted_brief(payload, source="bootstrap_advisor")
        assert payload["request_id"] == result["id"]
        assert payload["hypotheses"][0]["claim"] == f"claim {index}"
        assert payload["next_question"] == f"next question {index}"
        assert box["worker_id"] == state["worker_id"]
        assert box["brief_id"] == brief["id"]
        assert box["status"] == "unread"
        assert box["decision"] is None
        assert state["phase"] == before_states[index]["phase"] == "EXPLORER"
        assert state["focus_question"] == before_states[index]["focus_question"] == ""
        assert state["next_action"] == before_states[index]["next_action"]
        assert state["status"] == before_states[index]["status"] == "active"
        assert state["revision"] == before_states[index]["revision"] + 1
    assert boot["status"] == "complete" and boot["fallback"] is False
    assert boot["request_id"] == result["id"]
    assert request["status"] == "delivered" and request["attempt_count"] == 1


# -- bootstrap fallback ----------------------------------------------


def _bootstrap_with_generator(db, clock, generator):
    service, advisor = _make(db, clock, generator=generator)
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    result = advisor.process_next(pid)
    return pid, service, advisor, result


def _fallback_directions(db, pid):
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT payload FROM advisor_briefs WHERE project_id=%s ORDER BY worker_slot", (pid,)
        ).fetchall()
    return [row["payload"]["direction"] for row in rows]


def _assert_fallback_delivery(db, pid, result):
    assert result["status"] == "delivered"
    assert result["fallback"] is True
    assert result["slots"] == [0, 1, 2]
    with db.connect() as conn:
        briefs = conn.execute(
            "SELECT * FROM advisor_briefs WHERE project_id=%s ORDER BY worker_slot", (pid,)
        ).fetchall()
        inbox = conn.execute(
            "SELECT * FROM worker_inbox WHERE project_id=%s ORDER BY worker_slot", (pid,)
        ).fetchall()
        boot = conn.execute(
            "SELECT * FROM worker_bootstraps WHERE project_id=%s", (pid,)
        ).fetchone()
        request = conn.execute(
            "SELECT * FROM advisor_requests WHERE project_id=%s", (pid,)
        ).fetchone()
        states = conn.execute(
            "SELECT * FROM worker_states WHERE project_id=%s ORDER BY slot", (pid,)
        ).fetchall()
    assert len(briefs) == 3 and len(inbox) == 3 and len(states) == 3
    directions = []
    for index, brief in enumerate(briefs):
        payload = brief["payload"]
        _assert_untrusted_brief(payload, source="bootstrap_fallback")
        assert brief["worker_slot"] == index
        assert brief["kind"] == "bootstrap"
        assert brief["request_id"] == request["id"]
        assert payload["slot"] == index
        assert payload["direction"].strip()
        directions.append(payload["direction"])
        assert inbox[index]["worker_slot"] == index
        assert inbox[index]["brief_id"] == brief["id"]
        assert inbox[index]["worker_id"] == states[index]["worker_id"]
        assert inbox[index]["status"] == "unread"
        assert states[index]["phase"] == "EXPLORER"
        assert states[index]["focus_question"] == ""
    assert len(set(directions)) == 3
    assert boot["status"] == "complete" and boot["fallback"] is True
    assert boot["request_id"] == request["id"]
    assert request["status"] == "delivered" and request["attempt_count"] == 1
    return directions


def test_bootstrap_generator_error_delivers_distinct_fallback(db):
    clock = Clock()
    calls = []

    def failing(prompt, system_prompt):
        calls.append(prompt)
        raise RuntimeError("model offline")

    pid, service, advisor, result = _bootstrap_with_generator(db, clock, failing)
    assert len(calls) == 1
    directions = _assert_fallback_delivery(db, pid, result)
    assert all(isinstance(direction, str) for direction in directions)
    assert advisor.process_next(pid) is None
    assert len(calls) == 1


def test_bootstrap_invalid_schema_delivers_deterministic_fallback(db):
    clock = Clock()
    calls = []

    def invalid(prompt, system_prompt):
        calls.append(prompt)
        return json.dumps({"workers": [{"slot": 0, "direction": "only one"}]})

    pid, service, advisor, result = _bootstrap_with_generator(db, clock, invalid)
    assert len(calls) == 1
    directions = _assert_fallback_delivery(db, pid, result)

    def failing(prompt, system_prompt):
        raise RuntimeError("model offline")

    other_pid, _, _, other_result = _bootstrap_with_generator(db, Clock(), failing)
    assert _assert_fallback_delivery(db, other_pid, other_result) == directions
    assert len(set(directions)) == 3


# -- goal proposals --------------------------------------------------


def test_goal_proposals_are_text_only_and_leave_foundation_untouched(db):
    clock = Clock()
    proposals = [
        {
            "change": "Drop the required flag item and accept a screenshot.",
            "reason": "The evidence is hard to collect.",
            "refs": ["flag"],
        }
    ]
    stalled = _advice([0], goal_proposals=proposals)

    def generator(prompt, system_prompt):
        if prompt.startswith("bootstrap:"):
            return json.dumps(_advice([0, 1, 2]))
        return json.dumps(stalled)

    service, advisor = _make(db, clock, generator=generator)
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)
    clock.advance(minutes=30)
    created = advisor.schedule_stall_requests(pid)
    assert len(created) == 1
    with db.connect() as conn:
        before = _foundation_state(conn, pid)
        before_state = _state_row(conn, pid)

    result = advisor.process_next(pid)
    assert result["status"] == "delivered" and result["fallback"] is False

    with db.connect() as conn:
        after = _foundation_state(conn, pid)
        state = _state_row(conn, pid)
        briefs = conn.execute(
            "SELECT * FROM advisor_briefs WHERE request_id=%s", (created[0],)
        ).fetchall()
        inbox = conn.execute(
            "SELECT * FROM worker_inbox WHERE brief_id=%s", (briefs[0]["id"],)
        ).fetchall()
    assert after == before
    assert [brief["worker_slot"] for brief in briefs] == [0]
    assert len(inbox) == 1 and inbox[0]["status"] == "unread"
    payload = briefs[0]["payload"]
    _assert_untrusted_brief(payload, source="stall_advisor")
    assert payload["goal_proposals"] == proposals
    assert payload["direction"] == "Explore slot 0"
    assert state["phase"] == before_state["phase"] == "EXPLORER"
    assert state["focus_question"] == before_state["focus_question"] == ""
    assert state["last_outcome_at"] == before_state["last_outcome_at"] is None
    assert state["consecutive_stall_episodes"] == 1
    assert state["status"] == "active"
    assert _dt(state["last_advisor_at"]) == clock.now
    assert _dt(state["next_advisor_eligible_at"]) == clock.now + timedelta(minutes=30)


# -- stall gate ------------------------------------------------------


def test_stall_gate_requires_six_completed_turns(db):
    clock = Clock()
    service, advisor = _make(db, clock, generator=_scripted_generator())
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    clock.advance(minutes=30)
    assert advisor.schedule_stall_requests(pid) == []
    _complete_turns(service, pid, 0, 5)
    assert advisor.schedule_stall_requests(pid) == []
    with db.connect() as conn:
        state = _state_row(conn, pid)
        assert state["turns_total"] == 5
        assert state["idle_turns"] == 5
        assert state["status"] == "active"
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM advisor_requests WHERE project_id=%s AND reason='stall'",
                (pid,),
            ).fetchone()["n"]
            == 0
        )
    _complete_turns(service, pid, 0, 1)
    created = advisor.schedule_stall_requests(pid)
    assert len(created) == 1
    with db.connect() as conn:
        request = conn.execute(
            "SELECT * FROM advisor_requests WHERE id=%s", (created[0],)
        ).fetchone()
        state = _state_row(conn, pid)
        events = conn.execute(
            "SELECT kind, payload FROM worker_events WHERE project_id=%s AND kind='stall_episode'",
            (pid,),
        ).fetchall()
    assert request["reason"] == "stall"
    assert request["episode"] == 1
    assert request["status"] == "pending"
    assert request["worker_slot"] == 0
    assert request["worker_id"] is not None
    assert request["snapshot"]["target"]["slot"] == 0
    assert state["status"] == "stalled"
    assert len(events) == 1 and events[0]["payload"]["request_id"] == created[0]
    assert advisor.schedule_stall_requests(pid) == []


def test_stall_gate_requires_thirty_minutes_without_outcome(db):
    clock = Clock()
    service, advisor = _make(db, clock, generator=_scripted_generator())
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)
    clock.advance(minutes=29, seconds=59)
    assert advisor.schedule_stall_requests(pid) == []
    clock.advance(seconds=1)
    assert len(advisor.schedule_stall_requests(pid)) == 1


def test_stall_gate_waits_for_active_turn_boundary(db):
    clock = Clock()
    service, advisor = _make(db, clock, generator=_scripted_generator())
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)
    turn = service.begin_turn(pid, 0)
    assert turn is not None and turn.turn_active is True
    clock.advance(minutes=30)
    assert advisor.schedule_stall_requests(pid) == []
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM advisor_requests WHERE project_id=%s AND reason='stall'",
                (pid,),
            ).fetchone()["n"]
            == 0
        )
    service.finish_turn(pid, 0, turn.generation, completed=True)
    assert len(advisor.schedule_stall_requests(pid)) == 1


def test_stall_gate_skips_workers_with_active_job_probe(db):
    clock = Clock()
    busy = {"on": False}
    seen = []

    def probe(project_id, member, intent):
        seen.append((project_id, member, intent))
        return busy["on"]

    service, advisor = _make(db, clock, generator=_scripted_generator(), probe=probe)
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)
    clock.advance(minutes=30)
    busy["on"] = True
    assert advisor.schedule_stall_requests(pid) == []
    busy["on"] = False
    assert len(advisor.schedule_stall_requests(pid)) == 1
    assert (pid, "alpha", "worker:0") in seen


def test_stall_gate_skips_workers_with_active_agent_job(db):
    clock = Clock()
    service, advisor = _make(db, clock, generator=_scripted_generator())
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)
    clock.advance(minutes=30)
    state = service.list_states(pid)[0]
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO agent_sessions (id, kind, task_key, state) VALUES (%s, 'project', %s, 'idle')",
            (f"adv-sess-{pid}", f"adv-task-{pid}"),
        )
        conn.execute(
            "INSERT INTO agent_jobs "
            "(id, session_id, project_id, member, intent_id, kind, command, state) "
            "VALUES (%s, %s, %s, %s, %s, 'probe', 'sleep 60', 'running')",
            (f"adv-job-{pid}", f"adv-sess-{pid}", pid, state.member, f"worker:{state.slot}"),
        )
    assert advisor.schedule_stall_requests(pid) == []
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM advisor_requests WHERE project_id=%s AND reason='stall'",
                (pid,),
            ).fetchone()["n"]
            == 0
        )
        conn.execute("UPDATE agent_jobs SET state='exited' WHERE id=%s", (f"adv-job-{pid}",))
    assert len(advisor.schedule_stall_requests(pid)) == 1


def test_stall_gate_skips_blocked_and_needs_operator_workers(db):
    clock = Clock()
    service, advisor = _make(db, clock, generator=_scripted_generator())
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)
    clock.advance(minutes=30)
    for status in ("blocked", "waiting", "needs_operator"):
        with db.connect() as conn:
            conn.execute(
                "UPDATE worker_states SET status=%s WHERE project_id=%s AND slot=0",
                (status, pid),
            )
        assert advisor.schedule_stall_requests(pid) == []
        with db.connect() as conn:
            assert _state_row(conn, pid)["status"] == status
            assert (
                conn.execute(
                    "SELECT count(*) AS n FROM advisor_requests WHERE project_id=%s AND reason='stall'",
                    (pid,),
                ).fetchone()["n"]
                == 0
            )
    with db.connect() as conn:
        conn.execute(
            "UPDATE worker_states SET status='active' WHERE project_id=%s AND slot=0", (pid,)
        )
    assert len(advisor.schedule_stall_requests(pid)) == 1


def test_stall_episodes_respect_cooldown_and_escalate_to_needs_operator(db):
    clock = Clock()
    service, advisor = _make(db, clock, generator=_scripted_generator())
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)

    episode_ids = []
    for episode in (1, 2, 3):
        clock.advance(minutes=30)
        created = advisor.schedule_stall_requests(pid)
        assert len(created) == 1
        episode_ids.append(created[0])
        with db.connect() as conn:
            request = conn.execute(
                "SELECT * FROM advisor_requests WHERE id=%s", (created[0],)
            ).fetchone()
        assert request["episode"] == episode
        assert request["status"] == "pending"
        result = advisor.process_next(pid)
        assert result["status"] == "delivered" and result["fallback"] is False
        with db.connect() as conn:
            state = _state_row(conn, pid)
            assert state["status"] == "active"
            assert state["consecutive_stall_episodes"] == episode
            assert _dt(state["last_advisor_at"]) == clock.now
            assert _dt(state["next_advisor_eligible_at"]) == clock.now + timedelta(minutes=30)
        assert advisor.schedule_stall_requests(pid) == []
        clock.advance(minutes=29, seconds=59)
        assert advisor.schedule_stall_requests(pid) == []
        clock.advance(seconds=1)

    assert advisor.schedule_stall_requests(pid) == []
    with db.connect() as conn:
        state = _state_row(conn, pid)
        request_rows = conn.execute(
            "SELECT id, status FROM advisor_requests WHERE project_id=%s AND reason='stall' ORDER BY id",
            (pid,),
        ).fetchall()
        events = conn.execute(
            "SELECT payload FROM worker_events WHERE project_id=%s AND kind='needs_operator'",
            (pid,),
        ).fetchall()
    assert [row["id"] for row in request_rows] == episode_ids
    assert state["status"] == "needs_operator"
    assert state["waiting_reason"] == "stall advisor episodes exhausted"
    assert state["consecutive_stall_episodes"] == 3
    assert len(events) == 1
    assert events[0]["payload"]["reason"] == "stall_advisor_exhausted"
    assert events[0]["payload"]["episodes"] == 3
    clock.advance(hours=2)
    assert advisor.schedule_stall_requests(pid) == []
    assert advisor.process_next(pid) is None


# -- outcome invalidates old requests --------------------------------


def test_outcome_abandons_pending_request_and_resets_stall_counter(db):
    clock = Clock()
    service, advisor = _make(db, clock, generator=_scripted_generator())
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)
    clock.advance(minutes=30)
    created = advisor.schedule_stall_requests(pid)
    assert len(created) == 1

    _record_evidence_outcome(db, service, pid, 0, key="ev-1")
    with db.connect() as conn:
        request = conn.execute(
            "SELECT * FROM advisor_requests WHERE id=%s", (created[0],)
        ).fetchone()
        state = _state_row(conn, pid)
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM advisor_briefs WHERE request_id=%s", (created[0],)
            ).fetchone()["n"]
            == 0
        )
        assert conn.execute(
            "SELECT count(*) AS n FROM worker_inbox WHERE project_id=%s", (pid,)
        ).fetchone()["n"] == 3
    assert request["status"] == "abandoned"
    assert request["delivered_at"] is None
    assert request["lease_owner"] is None
    assert state["status"] == "active"
    assert state["idle_turns"] == 0
    assert state["consecutive_stall_episodes"] == 0
    assert state["next_advisor_eligible_at"] is None
    assert _dt(state["last_outcome_at"]) == clock.now
    assert advisor.process_next(pid) is None

    clock.advance(minutes=30)
    _complete_turns(service, pid, 0, 6)
    second = advisor.schedule_stall_requests(pid)
    assert len(second) == 1
    with db.connect() as conn:
        request = conn.execute(
            "SELECT * FROM advisor_requests WHERE id=%s", (second[0],)
        ).fetchone()
        state = _state_row(conn, pid)
    assert request["episode"] == 1
    assert request["status"] == "pending"
    assert state["status"] == "stalled"


def test_outcome_during_model_call_abandons_delivery(db):
    clock = Clock()
    service, advisor = _make(db, clock, generator=_scripted_generator())
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)
    clock.advance(minutes=30)
    created = advisor.schedule_stall_requests(pid)
    assert len(created) == 1
    calls = []

    def generator(prompt, system_prompt):
        calls.append(prompt)
        _record_evidence_outcome(db, service, pid, 0, key="during-call")
        return json.dumps(_advice([0]))

    advisor.generator = generator
    result = advisor.process_next(pid)
    assert result == {"id": created[0], "status": "abandoned"}
    assert len(calls) == 1
    with db.connect() as conn:
        request = conn.execute(
            "SELECT * FROM advisor_requests WHERE id=%s", (created[0],)
        ).fetchone()
        state = _state_row(conn, pid)
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM advisor_briefs WHERE request_id=%s", (created[0],)
            ).fetchone()["n"]
            == 0
        )
    assert request["status"] == "abandoned"
    assert request["error"] == "effective outcome arrived before delivery"
    assert request["delivered_at"] is None
    assert request["attempt_count"] == 1
    assert state["status"] == "active"
    assert state["consecutive_stall_episodes"] == 0
    assert _dt(state["last_outcome_at"]) == clock.now
    assert advisor.schedule_stall_requests(pid) == []


def test_outcome_after_failed_request_abandons_retry(db):
    clock = Clock()
    stall_calls = []

    def generator(prompt, system_prompt):
        if prompt.startswith("bootstrap:"):
            return json.dumps(_advice([0, 1, 2]))
        stall_calls.append(prompt)
        raise RuntimeError("model down")

    service, advisor = _make(db, clock, generator=generator)
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)
    clock.advance(minutes=30)
    created = advisor.schedule_stall_requests(pid)
    assert len(created) == 1
    first = advisor.process_next(pid)
    assert first["status"] == "failed"
    assert len(stall_calls) == 1

    _record_evidence_outcome(db, service, pid, 0, key="after-failure")
    clock.advance(seconds=15)
    second = advisor.process_next(pid)
    assert second == {"id": created[0], "status": "abandoned"}
    assert len(stall_calls) == 1
    with db.connect() as conn:
        request = conn.execute(
            "SELECT * FROM advisor_requests WHERE id=%s", (created[0],)
        ).fetchone()
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM advisor_briefs WHERE request_id=%s", (created[0],)
            ).fetchone()["n"]
            == 0
        )
    assert request["status"] == "abandoned"
    assert request["attempt_count"] == 2
    assert request["error"] == "effective outcome arrived before advice started"
    assert request["delivered_at"] is None
    assert advisor.process_next(pid) is None


# -- claim leases and retries ----------------------------------------


def test_claim_lease_is_exclusive_and_reclaims_expired_request(db):
    clock = Clock()
    service, advisor = _make(db, clock, generator=_scripted_generator())
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)
    clock.advance(minutes=30)
    created = advisor.schedule_stall_requests(pid)
    assert len(created) == 1
    request_id = created[0]

    first = advisor._claim_next(pid)
    assert first is not None
    assert first["id"] == request_id
    assert first["status"] == "running"
    assert first["attempt_count"] == 1
    assert first["lease_owner"].startswith("advisor:")
    assert _dt(first["lease_expires_at"]) == clock.now + timedelta(seconds=300)
    assert advisor._claim_next(pid) is None

    clock.advance(seconds=300)
    assert advisor._claim_next(pid) is None
    clock.advance(seconds=1)
    second = advisor._claim_next(pid)
    assert second is not None
    assert second["id"] == request_id
    assert second["attempt_count"] == 2
    assert second["lease_owner"] != first["lease_owner"]
    assert _dt(second["lease_expires_at"]) == clock.now + timedelta(seconds=300)

    parsed = validate_advice(_advice([0]), slots=[0], bootstrap=False)
    stale = advisor._deliver(first, parsed, is_fallback=False, slots=[0])
    assert stale == {"id": request_id, "status": "lease-lost"}
    advisor._finish_request(
        request_id, lease_owner=first["lease_owner"], status="failed", error="late"
    )
    with db.connect() as conn:
        request = conn.execute(
            "SELECT * FROM advisor_requests WHERE id=%s", (request_id,)
        ).fetchone()
        assert request["status"] == "running"
        assert request["lease_owner"] == second["lease_owner"]
        assert request["attempt_count"] == 2
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM advisor_briefs WHERE request_id=%s", (request_id,)
            ).fetchone()["n"]
            == 0
        )

    delivered = advisor._deliver(second, parsed, is_fallback=False, slots=[0])
    assert delivered["status"] == "delivered" and delivered["fallback"] is False
    again = advisor._deliver(second, parsed, is_fallback=False, slots=[0])
    assert again == {"id": request_id, "status": "lease-lost"}
    with db.connect() as conn:
        request = conn.execute(
            "SELECT * FROM advisor_requests WHERE id=%s", (request_id,)
        ).fetchone()
        assert request["status"] == "delivered"
        assert request["attempt_count"] == 2
        assert request["lease_owner"] is None
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM advisor_briefs WHERE request_id=%s", (request_id,)
            ).fetchone()["n"]
            == 1
        )
        state = _state_row(conn, pid)
    assert state["status"] == "active"
    assert state["consecutive_stall_episodes"] == 1


def test_concurrent_claim_gives_request_to_single_owner(db):
    clock = Clock()
    service, advisor = _make(db, clock, generator=_scripted_generator())
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)
    clock.advance(minutes=30)
    created = advisor.schedule_stall_requests(pid)
    assert len(created) == 1

    barrier = threading.Barrier(2)

    def claim():
        barrier.wait(timeout=10)
        return advisor._claim_next(pid)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim) for _ in range(2)]
        claims = [future.result(timeout=20) for future in futures]
    winners = [row for row in claims if row]
    assert len(winners) == 1
    assert winners[0]["attempt_count"] == 1
    with db.connect() as conn:
        request = conn.execute(
            "SELECT * FROM advisor_requests WHERE id=%s", (created[0],)
        ).fetchone()
    assert request["status"] == "running"
    assert request["attempt_count"] == 1
    assert request["lease_owner"] == winners[0]["lease_owner"]


def test_failed_request_is_retried_after_backoff(db):
    clock = Clock()
    stall_calls = []

    def generator(prompt, system_prompt):
        if prompt.startswith("bootstrap:"):
            return json.dumps(_advice([0, 1, 2]))
        stall_calls.append(prompt)
        if len(stall_calls) == 1:
            raise RuntimeError("model down")
        return json.dumps(_advice([0]))

    service, advisor = _make(db, clock, generator=generator)
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)
    clock.advance(minutes=30)
    created = advisor.schedule_stall_requests(pid)
    assert len(created) == 1
    request_id = created[0]

    failed = advisor.process_next(pid)
    assert failed["status"] == "failed"
    assert "model down" in failed["error"]
    assert len(stall_calls) == 1
    with db.connect() as conn:
        request = conn.execute(
            "SELECT * FROM advisor_requests WHERE id=%s", (request_id,)
        ).fetchone()
        state = _state_row(conn, pid)
        events = conn.execute(
            "SELECT payload FROM worker_events WHERE project_id=%s AND kind='advisor_failed'",
            (pid,),
        ).fetchall()
    assert request["status"] == "failed"
    assert request["attempt_count"] == 1
    assert request["error"] == "RuntimeError: model down"
    assert request["lease_owner"] is None and request["lease_expires_at"] is None
    assert request["delivered_at"] is None
    assert state["status"] == "stalled"
    assert state["consecutive_stall_episodes"] == 0
    assert len(events) == 1 and events[0]["payload"]["request_id"] == request_id

    assert advisor.process_next(pid) is None
    clock.advance(seconds=14)
    assert advisor.process_next(pid) is None
    clock.advance(seconds=1)
    delivered = advisor.process_next(pid)
    assert delivered["id"] == request_id and delivered["status"] == "delivered"
    assert len(stall_calls) == 2
    with db.connect() as conn:
        request = conn.execute(
            "SELECT * FROM advisor_requests WHERE id=%s", (request_id,)
        ).fetchone()
        state = _state_row(conn, pid)
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM advisor_briefs WHERE request_id=%s", (request_id,)
            ).fetchone()["n"]
            == 1
        )
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM advisor_requests WHERE project_id=%s AND reason='stall'",
                (pid,),
            ).fetchone()["n"]
            == 1
        )
    assert request["status"] == "delivered"
    assert request["attempt_count"] == 2
    assert request["error"] is None
    assert request["delivered_at"] is not None
    assert state["status"] == "active"
    assert state["consecutive_stall_episodes"] == 1
    assert advisor.process_next(pid) is None


def test_same_stall_episode_is_not_requested_twice(db):
    clock = Clock()
    service, advisor = _make(db, clock, generator=_scripted_generator())
    with db.connect() as conn:
        pid = _new_project(conn)
    service.bootstrap(pid, list(MEMBERS))
    assert advisor.process_next(pid)["status"] == "delivered"
    _complete_turns(service, pid, 0, 6)
    clock.advance(minutes=30)
    created = advisor.schedule_stall_requests(pid)
    assert len(created) == 1
    with db.connect() as conn:
        conn.execute(
            "UPDATE worker_states SET status='active' WHERE project_id=%s AND slot=0", (pid,)
        )
    assert advisor.schedule_stall_requests(pid) == []
    _, restarted = _make(db, clock, generator=_scripted_generator())
    assert restarted.schedule_stall_requests(pid) == []
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM advisor_requests WHERE project_id=%s AND reason='stall'",
                (pid,),
            ).fetchone()["n"]
            == 1
        )
        assert _state_row(conn, pid)["status"] == "active"
