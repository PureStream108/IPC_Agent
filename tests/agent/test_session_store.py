"""Agent session store, writer fencing and watchdog grading."""

from __future__ import annotations

import pytest

from backend.agent.session import (
    AgentSessionStore,
    SessionConflict,
    SessionWriterLost,
    competition_task_key,
    ops_task_key,
    project_task_key,
    redact_model_snapshot,
)
from backend.agent.watchdog import (
    CANCEL_AFTER,
    DIAGNOSE_AFTER,
    HANDOFF_AFTER,
    SessionWatchdog,
    classify,
    diagnosis,
)
from backend.persistence.database import Database

pytestmark = pytest.mark.postgres


@pytest.fixture
def store():
    db = Database().configure(skip_if_migrated=True)
    try:
        yield AgentSessionStore(db)
    finally:
        db.close()


def owned(store, task_key="ops:session-1", owner="worker-a", kind="ops"):
    session = store.create_session(kind, task_key)
    store.claim_writer(session["id"], "ops-run", owner)
    return session


def test_event_keys_are_idempotent_and_reuse_with_new_content_is_rejected(store):
    session = owned(store)
    args = {"owner": "worker-a", "epoch": 1}
    first = store.append_event(session["id"], "call-1", "tool_call", {"cmd": "id"}, **args)
    assert store.append_event(session["id"], "call-1", "tool_call", {"cmd": "id"}, **args) == first
    with pytest.raises(SessionConflict, match="different content"):
        store.append_event(session["id"], "call-1", "tool_call", {"cmd": "ls"}, **args)
    assert len(store.events(session["id"])) == 1


def test_writer_fence_rejects_a_stale_owner_and_a_stale_epoch(store):
    session = owned(store)
    with pytest.raises(SessionWriterLost):
        store.append_event(
            session["id"], "e1", "status", {}, owner="other-worker", epoch=1
        )
    with pytest.raises(SessionWriterLost):
        store.append_event(session["id"], "e2", "status", {}, owner="worker-a", epoch=2)
    assert store.events(session["id"]) == []


def test_expired_writer_lease_cannot_append(store):
    session = store.create_session("ops", "ops:expiring")
    store.claim_writer(session["id"], "ops-run", "worker-a", seconds=1)
    with store.db.connect() as connection:
        connection.execute(
            """UPDATE agent_session_writers
               SET lease_expires_at=now()-interval '1 second' WHERE session_id=%s""",
            (session["id"],),
        )
    with pytest.raises(SessionWriterLost):
        store.append_event(session["id"], "e1", "status", {}, owner="worker-a", epoch=1)
    assert store.renew_writer(session["id"], "worker-a", 1) is False


def test_handoff_transfers_write_access_without_starting_a_new_transcript(store):
    session = owned(store)
    store.append_event(
        session["id"], "first", "provider_messages",
        {"messages": [{"role": "user", "content": "start"}]},
        owner="worker-a", epoch=1,
    )

    writer = store.handoff(session["id"], "worker-b", reason="member_handoff")
    assert writer["owner"] == "worker-b"
    assert writer["epoch"] == 2

    with pytest.raises(SessionWriterLost):
        store.append_event(
            session["id"], "stale", "status", {}, owner="worker-a", epoch=1
        )
    store.append_event(
        session["id"], "second", "provider_messages",
        {"messages": [{"role": "assistant", "content": "continuing"}]},
        owner="worker-b", epoch=2,
    )
    events = store.events(session["id"])
    assert [event["kind"] for event in events] == [
        "provider_messages", "handoff", "provider_messages",
    ]
    assert next(event["event_key"] for event in events) == "first"
    assert events[1]["payload"] == {
        "previous_owner": "worker-a", "owner": "worker-b",
        "epoch": 2, "reason": "member_handoff",
    }


def test_handoff_of_a_live_seat_can_be_restricted_to_a_dead_worker(store):
    session = owned(store)
    with pytest.raises(SessionWriterLost, match="still live"):
        store.handoff(session["id"], "worker-b", require_expired=True)
    with store.db.connect() as connection:
        connection.execute(
            """UPDATE agent_session_writers
               SET lease_expires_at=now()-interval '1 second' WHERE session_id=%s""",
            (session["id"],),
        )
    assert store.handoff(session["id"], "worker-b", require_expired=True)["owner"] == "worker-b"


def test_one_active_root_session_per_task(store):
    task = competition_task_key("run-1", "chal-1")
    first = store.create_session("competition", task)
    with pytest.raises(SessionConflict, match="active root session"):
        store.create_session("competition", task)

    helper = store.create_session(
        "competition", task, parent_session_id=first["id"], lineage_reason="helper"
    )
    assert helper["parent_session_id"] == first["id"]
    assert store.active_session_for_task(task)["id"] == first["id"]

    store.set_state(first["id"], "finished")
    replacement = store.create_session("competition", task, lineage_reason="resume")
    assert replacement["id"] != first["id"]
    assert store.active_session_for_task(task)["id"] == replacement["id"]


def test_unknown_kinds_and_reasons_are_rejected_before_any_write(store):
    with pytest.raises(SessionConflict, match="kind"):
        store.create_session("scheduler", "ops:x")
    with pytest.raises(SessionConflict, match="lineage reason"):
        store.create_session("ops", "ops:x", lineage_reason="teleport")
    session = owned(store, task_key="ops:kinds")
    with pytest.raises(SessionConflict, match="event kind"):
        store.append_event(session["id"], "e1", "telemetry", {}, owner="worker-a", epoch=1)


def test_turn_usage_is_recorded_for_token_budget_calibration(store):
    session = owned(store, task_key="ops:usage")
    store.start_turn(session["id"], 1, "worker-a", 1)
    assert store.start_turn(session["id"], 1, "worker-a", 1)["turn"] == 1
    finished = store.finish_turn(
        session["id"], 1, "completed",
        usage={"prompt_tokens": 1200, "output_tokens": 300, "reasoning_tokens": 90},
    )
    assert finished["status"] == "completed"
    assert finished["prompt_tokens"] == 1200
    assert finished["finished_at"] is not None
    assert [turn["turn"] for turn in store.turns(session["id"])] == [1]


def test_compaction_is_additive_and_never_removes_events(store):
    session = owned(store, task_key="ops:compaction")
    for index in range(3):
        store.append_event(
            session["id"], f"e{index}", "provider_messages",
            {"messages": [{"role": "user", "content": str(index)}]},
            owner="worker-a", epoch=1,
        )
    summary = {
        "verified_facts": [{"claim": "/admin is reachable", "evidence": "curl"}],
        "failed_paths": [{"approach": "sqli", "why_failed": "no injection", "do_not_retry": True}],
    }
    store.record_compaction(session["id"], 2, summary, token_estimate=4096)
    later = store.record_compaction(session["id"], 3, {"verified_facts": []})

    assert len(store.events(session["id"])) == 3
    assert store.latest_compaction(session["id"])["compaction_id"] == later["compaction_id"]
    assert store.latest_compaction(session["id"])["up_to_sequence"] == 3


def test_provider_session_identity_persists_across_reconnects(store):
    session = store.create_session("ops", ops_task_key("s-1"))
    assert session["provider_session_id"].startswith("ipc-session-")
    assert session["provider_session_state"] == "unknown"

    updated = store.record_provider_session(
        session["id"], session["provider_session_id"], "degraded"
    )
    assert updated["provider_session_id"] == session["provider_session_id"]
    assert updated["provider_session_state"] == "degraded"
    with pytest.raises(SessionConflict):
        store.record_provider_session(session["id"], "x", "teleported")


def test_task_key_helpers_cover_every_session_scope():
    assert ops_task_key("s-9") == "ops:s-9"
    assert project_task_key("p-9") == "project:p-9"
    assert competition_task_key("run-9", None) == "competition:run-9:-"
    assert competition_task_key("run-9", "chal-1") == "competition:run-9:chal-1"


def test_model_snapshot_never_stores_credentials(store):
    assert redact_model_snapshot(
        {"model": "m", "api_key": "secret", "nested": {"token": "t", "host": "h"}}
    ) == {"model": "m", "api_key_set": True, "nested": {"token_set": True, "host": "h"}}

    session = store.create_session(
        "ops", ops_task_key("s-secret"),
        model_snapshot={"model": "m", "api_key": "sk-live-123", "host": "example"},
    )
    stored = store.session(session["id"])["model_snapshot"]
    assert stored == {"model": "m", "api_key_set": True, "host": "example"}
    assert "sk-live-123" not in str(stored)


def test_model_snapshot_redaction_recurses_through_lists_and_omits_blank_secrets():
    assert redact_model_snapshot({"api_key": "", "nested": [{"token": "t"}, "plain"]}) == {
        "nested": [{"token_set": True}, "plain"]
    }


def test_claiming_a_session_owned_by_another_worker_requires_handoff(store):
    session = owned(store, task_key="ops:claim")
    assert store.claim_writer(session["id"], "ops-run", "worker-a")["epoch"] == 1
    with pytest.raises(SessionWriterLost, match="handoff"):
        store.claim_writer(session["id"], "ops-run", "worker-b")


def test_writer_registration_can_be_taken_over_and_renewed(store):
    session = store.create_session("ops", "ops:takeover")
    assert store.claim_writer(session["id"], "ops-run", "worker-a")["epoch"] == 1
    assert store.writer(session["id"])["owner"] == "worker-a"
    with pytest.raises(SessionConflict, match="owner and kind"):
        store.claim_writer(session["id"], "", "")
    takeover = store.claim_writer(session["id"], "ops-run", "worker-b", takeover=True)
    assert takeover["owner"] == "worker-b"
    assert takeover["epoch"] == 2
    assert store.renew_writer(session["id"], "worker-b", 2) is True
    assert store.renew_writer(session["id"], "worker-a", 1) is False
    store.save_token_budget(session["id"], {"calibration_ratio": 1.25})
    assert store.session(session["id"])["token_budget"] == {"calibration_ratio": 1.25}
    assert [row["id"] for row in store.sessions_for_task("ops:takeover")] == [
        session["id"]
    ]


def test_events_can_be_read_by_the_global_event_id_cursor(store):
    session = owned(store, task_key="ops:cursor")
    first = store.append_event(
        session["id"], "e1", "status", {"n": 1}, owner="worker-a", epoch=1
    )
    second = store.append_event(
        session["id"], "e2", "status", {"n": 2}, owner="worker-a", epoch=1
    )
    assert second["event_id"] > first["event_id"]
    tail = store.events_after_event_id(session["id"], first["event_id"])
    assert [event["event_key"] for event in tail] == ["e2"]


def test_scope_event_reads_apply_optional_filters_and_default_states(store):
    ops_session = owned(store, task_key="ops:scope")
    competition = store.create_session("competition", "competition:run:scope")
    store.claim_writer(competition["id"], "competition-assignment", "worker-b")
    store.append_event(ops_session["id"], "e-ops", "status", {}, owner="worker-a", epoch=1)
    store.append_event(competition["id"], "e-run", "status", {}, owner="worker-b", epoch=1)

    assert [
        row["event_key"]
        for row in store.events_for_scope_after_event_id(0)
    ] == ["e-ops", "e-run"]
    assert [
        row["event_key"]
        for row in store.events_for_scope_after_event_id(
            0, task_key="competition:run:scope"
        )
    ] == ["e-run"]
    assert [
        row["event_key"]
        for row in store.events_for_scope_after_event_id(0, kind="competition")
    ] == ["e-run"]

    store.set_state(ops_session["id"], "idle")
    assert [row["session_id"] for row in store.health_for_scope(kind="ops")] == []
    assert [
        row["session_id"] for row in store.health_for_scope(kind="ops", states=())
    ] == [ops_session["id"]]


def test_session_store_rejects_invalid_transitions_and_missing_rows(store):
    with pytest.raises(SessionConflict, match="task key"):
        store.create_session("ops", "   ")
    session = owned(store, task_key="ops:edge-cases")
    with pytest.raises(SessionConflict, match="unknown session state"):
        store.set_state(session["id"], "running")
    with pytest.raises(SessionConflict, match="provider session state"):
        store.record_provider_session(session["id"], "provider", "running")
    with pytest.raises(SessionConflict, match="status"):
        store.finish_turn(session["id"], 99, "mystery")
    with pytest.raises(KeyError):
        store.session("missing-session")
    with pytest.raises(KeyError):
        store.save_checkpoint("missing-session", {})
    with pytest.raises(KeyError):
        store.record_provider_session("missing-session", "provider", "native")


def test_handoff_and_turn_guards_reject_impossible_transitions(store):
    with pytest.raises(SessionConflict, match="new owner"):
        store.handoff("missing", "")
    session = owned(store, task_key="ops:guards")
    with pytest.raises(SessionConflict, match="handoff reason"):
        store.handoff(session["id"], "worker-b", reason="teleport")
    with pytest.raises(KeyError):
        store.handoff("missing-session", "worker-b")
    with pytest.raises(KeyError):
        store.set_state("missing-session", "idle")
    with pytest.raises(KeyError):
        store.finish_turn(session["id"], 7, "completed")


def health(**overrides):
    row = {
        "session_id": "s1",
        "task_key": "competition:run:ch",
        "owner": "worker-a",
        "epoch": 1,
        "worker_live": True,
        "quiet_seconds": 0,
        "running_jobs": 0,
        "last_event_at": None,
        "last_event_kind": None,
        "current_turn": 3,
        "turn_status": "running",
        "current_turn_started_at": None,
        "last_renewed_at": None,
    }
    row.update(overrides)
    return row


def test_a_progressing_session_is_left_entirely_alone():
    verdict = classify(health(quiet_seconds=10))
    assert verdict.level == "ok"
    assert verdict.actionable is False


def test_a_slow_provider_turn_is_not_treated_as_a_stall():
    """A single turn can legitimately run for minutes; the read timeout is 300s."""
    assert classify(health(quiet_seconds=DIAGNOSE_AFTER - 1)).level == "ok"


def test_escalation_is_graded_rather_than_binary():
    assert classify(health(quiet_seconds=DIAGNOSE_AFTER)).level == "diagnose"
    assert classify(health(quiet_seconds=CANCEL_AFTER)).level == "cancel"
    assert classify(health(quiet_seconds=HANDOFF_AFTER)).level == "handoff"


def test_a_running_long_job_is_never_escalated_past_diagnosis():
    """The detached-job path exists for work that legitimately looks idle for hours.

    A brute force that polls its job is making progress; escalating it would
    re-impose the 60s foreground ceiling the job tools remove.
    """
    for quiet in (DIAGNOSE_AFTER, CANCEL_AFTER, HANDOFF_AFTER, HANDOFF_AFTER * 10):
        verdict = classify(health(quiet_seconds=quiet, running_jobs=1))
        assert verdict.level == "diagnose", quiet
        assert "job(s) still running" in verdict.reason


def test_a_lapsed_worker_lease_escalates_sooner_than_mere_quiet():
    """A worker that stopped renewing is gone, not slow.

    Renewal happens per turn and per tool call, so a lapsed lease is much
    stronger evidence of death than silence alone.
    """
    quiet = CANCEL_AFTER
    assert classify(health(quiet_seconds=quiet, worker_live=True)).level == "cancel"
    assert classify(health(quiet_seconds=quiet, worker_live=False)).level == "handoff"
    assert classify(
        health(quiet_seconds=DIAGNOSE_AFTER, worker_live=False)
    ).level == "diagnose"


def test_a_missing_worker_row_does_not_trigger_handoff_on_its_own():
    """``worker_live`` is NULL for a seat with no writer row.

    Absence means an unmodelled shape, not a dead worker, so it must not be
    the thing that takes a seat away.
    """
    assert classify(health(quiet_seconds=CANCEL_AFTER, worker_live=None)).level == "cancel"


def test_the_verdict_carries_the_evidence_behind_it():
    row = health(
        quiet_seconds=CANCEL_AFTER, current_turn=7, turn_status="running",
        last_event_kind="tool_call", running_jobs=0,
    )
    record = diagnosis(row)
    assert record["current_turn"] == 7
    assert record["turn_status"] == "running"
    assert record["last_event_kind"] == "tool_call"
    assert record["quiet_seconds"] == CANCEL_AFTER
    assert record["session_id"] == "s1"


def test_quiet_seconds_is_read_defensively():
    assert classify(health(quiet_seconds=None)).level == "ok"


def test_session_watchdog_filters_actionable_rows_and_preserves_scope():
    rows = [health(session_id="quiet", quiet_seconds=CANCEL_AFTER),
            health(session_id="busy", quiet_seconds=10, running_jobs=1)]

    class Store:
        def health_for_scope(self, **kwargs):
            assert kwargs == {"kind": "competition"}
            return rows

    watchdog = SessionWatchdog(
        Store(), object(), diagnose_after=100, cancel_after=200, handoff_after=300,
    )
    assert [item.session_id for item in watchdog.verdicts()] == ["quiet", "busy"]
    actionable = watchdog.inspect()
    assert len(actionable) == 1
    verdict, evidence = actionable[0]
    assert verdict.session_id == "quiet"
    assert evidence["session_id"] == "quiet"
