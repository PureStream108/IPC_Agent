"""Competition store: runs, seats, submissions, events and snapshots (PostgreSQL)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from psycopg.errors import RaiseException

from backend.competition.store import (
    CompetitionConflict,
    CompetitionStore,
    _redact_snapshot,
)
from backend.competition.collaboration import participants, publish_to_project, register_project_session
from backend.competition.plans import grew, plan_outcome, progress_metadata, repeated_bindings
from backend.competition.repositories.messages import persist_async
from backend.competition.repositories.support import SERVICE_MEMBER_ID
from backend.competition.transport import Envelope
from backend.persistence.database import Database
from backend.projects import store as project_store

pytestmark = pytest.mark.postgres

@pytest.fixture
def store():
    db = Database().configure(skip_if_migrated=True)
    with db.connect() as c:
        c.execute("""INSERT INTO workflows
            (id,source,name,spec_json,spec_digest,created_at,updated_at)
            VALUES ('workflow','test','test','{}','digest',now(),now())""")
    try:
        yield CompetitionStore(db)
    finally:
        db.close()


def running(store, key="start"):
    run = store.create_run("workflow", "platform/game/team", key, {})
    run = store.transition_run(run["id"], "importing", revision=run["revision"])
    return store.transition_run(run["id"], "running", revision=run["revision"])


def ready(store, run, external_id="1"):
    challenge = store.register_challenge(run["id"], external_id, {})
    assert store.mark_ready(challenge["id"])
    return challenge


def test_idempotent_start_and_only_one_active_run(store):
    first = store.create_run("workflow", "platform/game/team", "start", {})
    assert store.create_run("workflow", "platform/game/team", "start", {})["id"] == first["id"]
    with pytest.raises(CompetitionConflict):
        store.create_run("workflow", "different/team", "other-start", {})


def test_run_limit_updates_validate_types_bounds_and_revision(store):
    run = running(store, "limits")
    updated = store.update_limits(
        run["id"], {"max_concurrent_tasks": "3", "remote_concurrency": 2},
        revision=run["revision"],
    )
    assert updated["limits"]["max_concurrent_tasks"] == 3
    assert updated["limits"]["remote_concurrency"] == 2
    with pytest.raises(ValueError, match="object"):
        store.update_limits(run["id"], [], revision=updated["revision"])
    with pytest.raises(ValueError, match="unknown run"):
        store.update_limits(run["id"], {"unknown": 1}, revision=updated["revision"])
    with pytest.raises(ValueError, match="integer"):
        store.update_limits(run["id"], {"total_cpu": "bad"}, revision=updated["revision"])
    with pytest.raises(ValueError, match="between"):
        store.update_limits(run["id"], {"total_cpu": 1001}, revision=updated["revision"])
    with pytest.raises(CompetitionConflict, match="stale"):
        store.update_limits(run["id"], {"total_cpu": 1}, revision=run["revision"])


def test_submission_queue_and_verdict_branches_fence_evidence_and_cooldowns(store):
    run = running(store, "submission-branches")
    challenge = ready(store, run, "submit-branches")
    assignment = store.assign(run["id"], challenge["id"], "amber", "submitter")
    with pytest.raises(ValueError, match="candidate"):
        store.queue_candidate(assignment, "", "evidence", challenge["instance_generation"])
    with pytest.raises(ValueError, match="candidate"):
        store.queue_candidate(assignment, "flag{x}", "", challenge["instance_generation"])
    with pytest.raises(CompetitionConflict, match="stale instance"):
        store.queue_candidate(assignment, "flag{x}", "evidence", challenge["instance_generation"] + 1)

    queued = store.queue_candidate(
        assignment, "flag{x}", "evidence", challenge["instance_generation"]
    )
    submitting = store.claim_submission(run["id"])
    assert submitting["id"] == queued["id"]
    wrong = store.finish_submission(queued["id"], {"verdict": "wrong"})
    assert wrong["status"] == "wrong"

    queued_again = store.queue_candidate(
        assignment, "flag{rate}", "second evidence", challenge["instance_generation"]
    )
    with store.db.connect() as connection:
        connection.execute(
            "UPDATE competition_challenges SET next_submission_at=now() WHERE id=%s",
            (challenge["id"],),
        )
    store.claim_submission(run["id"])
    rate = store.finish_submission(queued_again["id"], {"verdict": "rate_limited", "retry_after": 2})
    assert rate["status"] == "rate_limited"
    with pytest.raises(ValueError, match="unknown verdict"):
        store.finish_submission(queued_again["id"], {"verdict": "wat"})

    with pytest.raises(ValueError, match="grace"):
        store.reconcile_inflight_submissions(run["id"], grace_seconds=-1)


def test_recovered_candidate_and_inflight_reconciliation_guards(store):
    run = running(store, "recovered-candidate")
    challenge = ready(store, run, "recovered")
    with pytest.raises(ValueError, match="candidate and evidence"):
        store.queue_recovered_candidate(run["id"], challenge["id"], "", "")
    with pytest.raises(CompetitionConflict, match="accepting candidates"):
        store.queue_recovered_candidate(run["id"], challenge["id"], "flag{x}", "evidence")
    no_seat = ready(store, run, "no-seat")
    with store.db.connect() as connection:
        connection.execute(
            "UPDATE competition_challenges SET state='solving' WHERE id=%s",
            (no_seat["id"],),
        )
    with pytest.raises(CompetitionConflict, match="solver session"):
        store.queue_recovered_candidate(run["id"], no_seat["id"], "flag{x}", "evidence")
    assignment = store.assign(run["id"], challenge["id"], "amber", "recover")
    recovered = store.queue_recovered_candidate(
        run["id"], challenge["id"], "flag{x}", "legacy evidence"
    )
    assert recovered["status"] == "queued"
    claimed = store.claim_submission(run["id"])
    with store.db.connect() as connection:
        connection.execute(
            "UPDATE competition_submissions SET submitted_at=now()-interval '2 minutes' WHERE id=%s",
            (claimed["id"],),
        )
    assert store.reconcile_inflight_submissions(run["id"], grace_seconds=30) == 1
    assert store.submission(claimed["id"])["status"] == "unknown"
    assert assignment["member"] == "amber"


def test_external_solved_marking_is_idempotent_and_reports_missing_challenges(store):
    run = running(store, "external-solved")
    challenge = ready(store, run, "external-solved")
    solved = store.mark_external_solved(challenge["id"])
    assert solved["state"] == "solved"
    assert store.mark_external_solved(challenge["id"])["state"] == "solved"
    with pytest.raises(KeyError):
        store.mark_external_solved("missing-challenge")


def test_run_transition_rejects_stale_and_invalid_terminal_transitions(store):
    run = running(store, "transition-guards")
    with pytest.raises(CompetitionConflict, match="stale revision"):
        store.transition_run(run["id"], "paused", revision=run["revision"] - 1)
    with pytest.raises(CompetitionConflict, match="invalid run transition"):
        store.transition_run(run["id"], "importing", revision=run["revision"])


def test_challenge_state_guards_reject_unknown_and_missing_rows(store):
    run = running(store, "state-guards")
    challenge = ready(store, run, "state-guards")
    with pytest.raises(ValueError, match="invalid challenge state"):
        store.set_challenge_state(challenge["id"], "running")
    changed = store.set_challenge_state(challenge["id"], "blocked")
    assert changed["state"] == "blocked"
    with pytest.raises(KeyError):
        store.set_challenge_state("missing-challenge", "ready")


def test_store_argument_and_missing_row_guards(store):
    with pytest.raises(ValueError, match="identity"):
        store.create_run("workflow", "", "", {})
    run = running(store, "argument-guards")
    challenge = ready(store, run, "argument-guards")
    with pytest.raises(ValueError, match="Member assignment"):
        store.assign(run["id"], challenge["id"], "unknown", "owner")
    with pytest.raises(ValueError, match="Member assignment"):
        store.assign(run["id"], challenge["id"], "amber", "")
    with pytest.raises(KeyError):
        store.get_run("missing-run")


def test_competition_snapshot_redaction_keeps_only_secret_presence():
    assert _redact_snapshot({
        "api_key": "secret", "nested": {"token": "t", "host": "x"},
        "items": [{"password": "p"}],
    }) == {
        "api_key_set": True,
        "nested": {"token_set": True, "host": "x"},
        "items": [{"password_set": True}],
    }


def test_engine_lease_fences_solo_and_competition_schedulers(store):
    """The scheduler fence closes the check/start race across processes."""
    run = running(store, "engine-fence")
    challenge = ready(store, run, "engine-project")
    with store.db.connect() as connection:
        project_id = project_store.create_project(
            connection, "Engine fence", "fixture://engine", "goal", "web"
        )
    store.link_project(challenge["id"], project_id)

    competition = store.claim_engine_lease(
        project_id, "competition", "coordinator-a", seconds=30
    )
    assert competition["engine_epoch"] == 1
    renewed = store.claim_engine_lease(
        project_id, "competition", "coordinator-a", seconds=30
    )
    assert renewed["engine_epoch"] == competition["engine_epoch"]
    assert store.claim_engine_lease(
        project_id, "solo", "solo-a", seconds=30
    ) is None

    with store.db.connect() as connection:
        connection.execute(
            "UPDATE projects SET engine_lease_expires_at=now()-interval '1 second' WHERE id=%s",
            (project_id,),
        )
    legacy = store.claim_engine_lease(project_id, "solo", "solo-a", seconds=30)
    assert legacy["engine_epoch"] == competition["engine_epoch"] + 1
    assert not store.release_engine_lease(
        project_id, "competition", "coordinator-a", epoch=competition["engine_epoch"]
    )
    assert store.engine_lease(project_id)["engine_kind"] == "solo"

    with store.db.connect() as connection:
        connection.execute(
            "UPDATE projects SET engine_lease_expires_at=now()-interval '1 second' WHERE id=%s",
            (project_id,),
        )
    reclaimed = store.claim_engine_lease(project_id, "solo", "solo-a", seconds=30)
    assert reclaimed["engine_epoch"] == legacy["engine_epoch"] + 1
    assert not store.renew_engine_lease(
        project_id, "solo", "solo-a", epoch=legacy["engine_epoch"], seconds=30
    )
    assert store.renew_engine_lease(
        project_id, "solo", "solo-a", epoch=reclaimed["engine_epoch"], seconds=30
    )
    assert not store.release_engine_lease(
        project_id, "solo", "solo-a", epoch=legacy["engine_epoch"]
    )
    assert store.release_engine_lease(
        project_id, "solo", "solo-a", epoch=reclaimed["engine_epoch"]
    )


def test_run_observation_tracks_replay_pressure_and_engine_lease(store):
    run = running(store, "observability")
    challenge = ready(store, run, "observe")
    with store.db.connect() as connection:
        project_id = project_store.create_project(
            connection, "Observe", "fixture://observe", "goal", "web"
        )
    store.link_project(challenge["id"], project_id)
    sender = store.assign(run["id"], challenge["id"], "amber", "observe-coordinator")
    receiver = store.assign(
        run["id"], challenge["id"], "agate", "observe-coordinator", role="helper"
    )
    assert store.claim_engine_lease(project_id, "competition", "observe-coordinator")
    now = datetime.now(timezone.utc)
    message = Envelope(
        run_id=run["id"], challenge_id=challenge["id"],
        sender_member_id="amber", receiver_member_id="agate",
        sender_session_id=sender["session_id"], receiver_session_id=receiver["session_id"],
        request_id="observe-message", lease_epoch=sender["epoch"],
        created_at=now, deadline_at=now + timedelta(minutes=5),
        message_type="recon", payload={"kind": "pressure"},
    )
    store.persist_recon_message(message)
    sample = store.observe_run(run["id"], "observe-coordinator")
    assert sample["payload"]["capacity"] == {
        "total": 10, "solving": 1, "collaborating": 1, "writing": 0, "occupied": 2,
    }
    assert sample["payload"]["replay_backlog"] == 1
    assert sample["payload"]["engine_leases"] == {"competition": 1}
    store.advance_message_cursor(receiver["session_id"], 1)
    cleared = store.observe_run(run["id"], "observe-coordinator")
    assert cleared["payload"]["replay_backlog"] == 0
    assert store.observations(run["id"], limit=2)[0]["payload"]["replay_backlog"] == 0


def test_replay_and_assignment_leases_remain_bounded_across_repeated_cycles(store):
    """A long local replay cycle leaves no unacknowledged or stale seat state."""
    run = running(store, "replay-pressure")
    challenge = ready(store, run, "replay-pressure")
    sender = store.assign(run["id"], challenge["id"], "amber", "pressure-worker")
    receiver = store.assign(
        run["id"], challenge["id"], "agate", "pressure-worker", role="helper"
    )
    now = datetime.now(timezone.utc)
    last_sequence = 0
    for index in range(1, 65):
        record = store.persist_recon_message(Envelope(
            run_id=run["id"], challenge_id=challenge["id"],
            sender_member_id="amber", receiver_member_id="agate",
            sender_session_id=sender["session_id"], receiver_session_id=receiver["session_id"],
            request_id=f"pressure-{index}", lease_epoch=sender["epoch"],
            created_at=now, deadline_at=now + timedelta(minutes=5),
            message_type="recon", payload={"index": index},
        ))
        last_sequence = record["sequence"]
        assert store.heartbeat(sender["id"], sender["lease_owner"], sender["epoch"])

    sample = store.observe_run(run["id"], "pressure-worker")
    assert sample["payload"]["replay_backlog"] == 64
    replay = store.replay_messages(receiver["session_id"], limit=100)
    assert len(replay) == 64
    assert replay[-1]["sequence"] == last_sequence
    assert store.advance_message_cursor(receiver["session_id"], last_sequence) == last_sequence
    assert store.observe_run(run["id"], "pressure-worker")["payload"]["replay_backlog"] == 0

    with store.db.connect() as connection:
        connection.execute(
            "UPDATE competition_assignments SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
            (sender["id"],),
        )
    recovered = store.recover_assignment(sender["id"], "pressure-restarted")
    assert recovered["session_id"] == sender["session_id"]
    assert recovered["epoch"] == sender["epoch"] + 1
    assert len(store.assignments(run["id"], active_only=True)) == 2


def test_member_global_ownership_and_max_two_solvers(store):
    run = running(store)
    one, two = ready(store, run, "1"), ready(store, run, "2")
    store.assign(run["id"], one["id"], "amber", "worker-1")
    with pytest.raises(CompetitionConflict):
        store.assign(run["id"], two["id"], "amber", "worker-2")
    store.assign(run["id"], one["id"], "agate", "worker-2", role="helper")
    with pytest.raises(CompetitionConflict):
        store.assign(run["id"], one["id"], "opal", "worker-3", role="helper")


def test_release_reassignment_preserves_deadline_and_session(store):
    run = running(store)
    challenge = ready(store, run)
    first = store.assign(run["id"], challenge["id"], "amber", "worker-1")
    with store.db.connect() as c:
        original = c.execute("SELECT deadline_at FROM competition_challenges WHERE id=%s", (challenge["id"],)).fetchone()
    assert store.release(first["id"], "worker-1", first["epoch"])
    second = store.assign(run["id"], challenge["id"], "amber", "worker-2")
    assert second["session_id"] == first["session_id"]
    with store.db.connect() as c:
        assert c.execute("SELECT deadline_at FROM competition_challenges WHERE id=%s", (challenge["id"],)).fetchone() == original
    with pytest.raises(RaiseException, match="immutable"), store.db.connect() as c:
        c.execute("UPDATE competition_challenges SET first_assigned_at=now(),deadline_at=now()+interval '5 hours' WHERE id=%s", (challenge["id"],))


def test_restart_recovers_expired_assignment_without_resetting_deadline(store):
    run = running(store)
    challenge = ready(store, run, "restart")
    original = store.assign(run["id"], challenge["id"], "amber", "old-coordinator")
    with store.db.connect() as connection:
        before = connection.execute(
            "SELECT first_assigned_at,deadline_at FROM competition_challenges WHERE id=%s",
            (challenge["id"],),
        ).fetchone()
        connection.execute(
            "UPDATE competition_assignments SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
            (original["id"],),
        )

    recovered = store.recover_expired_assignments(run["id"], "new-coordinator")
    assert len(recovered) == 1
    assert recovered[0]["session_id"] == original["session_id"]
    assert recovered[0]["lease_owner"] == "new-coordinator"
    assert recovered[0]["epoch"] == original["epoch"] + 1
    assert store.release_expired_assignments(run["id"]) == []
    active = store.assignments(run["id"], active_only=True)
    assert active[0]["id"] == original["id"]
    with store.db.connect() as connection:
        after = connection.execute(
            "SELECT first_assigned_at,deadline_at FROM competition_challenges WHERE id=%s",
            (challenge["id"],),
        ).fetchone()
    assert after == before
    with pytest.raises(CompetitionConflict):
        store.append_event(
            original["session_id"], "stale-after-restart", "tool_call", {},
            assignment_id=original["id"], owner="old-coordinator", epoch=original["epoch"],
        )


def test_session_events_are_idempotent_and_stale_writer_is_fenced(store):
    run = running(store)
    challenge = ready(store, run)
    assignment = store.assign(run["id"], challenge["id"], "amber", "worker")
    args = {"assignment_id": assignment["id"], "owner": "worker", "epoch": assignment["epoch"]}
    event = store.append_event(assignment["session_id"], "call-1", "tool_call", {"command": "pwd"}, **args)
    assert store.append_event(assignment["session_id"], "call-1", "tool_call", {"command": "pwd"}, **args) == event
    with pytest.raises(CompetitionConflict):
        store.append_event(assignment["session_id"], "call-1", "tool_call", {"command": "ls"}, **args)
    store.release(assignment["id"], "worker", assignment["epoch"])
    with pytest.raises(CompetitionConflict):
        store.append_event(assignment["session_id"], "call-2", "tool_call", {}, **args)
    assert len(store.events(assignment["session_id"])) == 1


def writer_is_live(store, session_id):
    """Ask Postgres, not Python: the DSN returns timestamps as strings here."""
    with store.db.connect() as connection:
        return bool(connection.execute(
            """SELECT 1 FROM agent_session_writers
               WHERE session_id=%s AND lease_expires_at>now()""",
            (session_id,),
        ).fetchone())


def test_assign_projects_the_seat_onto_the_agent_session_writer(store):
    """A seat must come with the writer row its worker renews (P5a)."""

    run = running(store)
    challenge = ready(store, run, "writer-projection")
    assignment = store.assign(run["id"], challenge["id"], "amber", "worker-1")

    writer = store.agent_session_writer(assignment["session_id"])
    assert writer is not None
    assert writer["worker_kind"] == "competition-assignment"
    assert writer["owner"] == assignment["lease_owner"]
    assert writer["epoch"] == assignment["epoch"]
    assert writer_is_live(store, assignment["session_id"]) is True

    assert store.release(assignment["id"], "worker-1", assignment["epoch"])
    assert writer_is_live(store, assignment["session_id"]) is False


def test_assignment_writer_follows_recovery_and_refuses_stale_renewal(store):
    """Recovery moves both fences; a superseded owner cannot renew (P5a)."""
    run = running(store)
    challenge = ready(store, run, "writer-recovery")
    original = store.assign(run["id"], challenge["id"], "amber", "old-coordinator")
    assert store.renew_assignment_writer(original) is True

    with store.db.connect() as connection:
        connection.execute(
            "UPDATE competition_assignments SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
            (original["id"],),
        )
    recovered = store.recover_assignment(original["id"], "new-coordinator")

    writer = store.agent_session_writer(original["session_id"])
    assert writer["owner"] == "new-coordinator"
    assert writer["epoch"] == recovered["epoch"]
    assert store.renew_assignment_writer(original) is False
    assert store.renew_assignment_writer(recovered) is True


def test_competition_turns_record_usage_for_calibration(store):
    """Competition writes agent_turns so token calibration has real data (P5a)."""
    run = running(store)
    challenge = ready(store, run, "turn-usage")
    assignment = store.assign(run["id"], challenge["id"], "amber", "worker-1")

    store.record_turn(assignment, 1, "running")
    finished = store.record_turn(
        assignment, 1, "completed",
        usage={"prompt_tokens": 1200, "output_tokens": 300},
    )
    assert finished["prompt_tokens"] == 1200
    assert finished["output_tokens"] == 300
    assert finished["finished_at"] is not None
    assert finished["owner"] == assignment["lease_owner"]

    assert store.record_turn(assignment, 1, "completed")["prompt_tokens"] == 1200

    store.save_token_budget(assignment["session_id"], {"calibration_ratio": 1.25})
    assert store.session(assignment["session_id"])["token_budget"] == {
        "calibration_ratio": 1.25
    }


def test_heartbeat_refuses_to_prop_up_a_seat_whose_worker_went_silent(store):
    """The run4/run6 failure: renewal proved the coordinator, not the worker (P5b).

    An unconditional heartbeat let a Member that had silently stopped hold a
    challenge for its whole deadline, because renewing the lease only showed
    the coordinator was still ticking.
    """
    run = running(store)
    working = ready(store, run, "worker-alive")
    silent = ready(store, run, "worker-silent")
    alive = store.assign(run["id"], working["id"], "amber", "coordinator")
    stalled = store.assign(run["id"], silent["id"], "agate", "coordinator")

    assert store.heartbeat_run_assignments(run["id"], "coordinator") == 2
    assert store.stalled_run_assignments(run["id"]) == []

    with store.db.connect() as connection:
        connection.execute(
            """UPDATE agent_session_writers SET lease_expires_at=now()-interval '1 second'
               WHERE session_id=%s""",
            (stalled["session_id"],),
        )
        connection.execute(
            """UPDATE competition_assignments SET lease_expires_at=now()+interval '5 seconds'
               WHERE run_id=%s""",
            (run["id"],),
        )

    assert store.heartbeat_run_assignments(run["id"], "coordinator") == 1
    reported = store.stalled_run_assignments(run["id"])
    assert [row["id"] for row in reported] == [stalled["id"]]

    with store.db.connect() as connection:
        extended = {
            row["id"]: row["extended"]
            for row in connection.execute(
                """SELECT id, lease_expires_at>now()+interval '30 seconds' AS extended
                   FROM competition_assignments WHERE run_id=%s""",
                (run["id"],),
            ).fetchall()
        }
    assert extended[alive["id"]] is True
    assert extended[stalled["id"]] is False

    assert store.renew_assignment_writer(stalled) is True
    assert store.heartbeat_run_assignments(run["id"], "coordinator") == 2


def test_heartbeat_still_renews_a_seat_that_has_no_writer_row(store):
    """Absence of a writer row must never be read as a dead worker (P5b).

    Wrongly declaring a live seat dead loses in-flight exploit work, so an
    unmodelled shape is renewed rather than killed.
    """
    run = running(store)
    challenge = ready(store, run, "no-writer-row")
    assignment = store.assign(run["id"], challenge["id"], "amber", "coordinator")
    with store.db.connect() as connection:
        connection.execute(
            "DELETE FROM agent_session_writers WHERE session_id=%s",
            (assignment["session_id"],),
        )

    assert store.heartbeat_run_assignments(run["id"], "coordinator") == 1
    assert store.stalled_run_assignments(run["id"]) == []


def test_heartbeat_tolerates_a_handoff_in_progress(store):
    """A writer row at another epoch is a handoff, not a stall (P5b)."""
    run = running(store)
    challenge = ready(store, run, "handoff-in-flight")
    assignment = store.assign(run["id"], challenge["id"], "amber", "coordinator")
    with store.db.connect() as connection:
        connection.execute(
            """UPDATE agent_session_writers
               SET owner='another-worker',epoch=epoch+5,
                   lease_expires_at=now()-interval '1 second'
               WHERE session_id=%s""",
            (assignment["session_id"],),
        )

    assert store.heartbeat_run_assignments(run["id"], "coordinator") == 1
    assert store.stalled_run_assignments(run["id"]) == []


def test_run_events_snapshots_and_member_capacity(store):
    run = running(store)
    challenge = ready(store, run)
    assignment = store.assign(run["id"], challenge["id"], "amber", "worker")
    first = store.append_run_event(run["id"], "assignment.started", {"member": "amber"})
    second = store.append_run_event(run["id"], "worker.output", {"text": "redacted"})

    assert [event["event_id"] for event in store.run_events(run["id"], first["event_id"])] == [
        second["event_id"]
    ]
    snapshot = store.run_snapshot(run["id"])
    assert snapshot["capacity"] == {
        "total": 10,
        "solving": 1,
        "writing": 0,
        "collaborating": 0,
        "idle": 9,
    }
    assert snapshot["challenges"][0]["assignments"][0]["id"] == assignment["id"]
    members = store.member_snapshot(run["id"])
    assert next(item for item in members if item["member"] == "amber")["state"] == "primary"
    assert next(item for item in members if item["member"] == "opal")["state"] == "idle"


def _message(
    *,
    request_id,
    sender_member,
    sender_session,
    receiver_member,
    receiver_session,
    run_id=None,
    challenge_id=None,
    project_id=None,
    payload=None,
    message_type="recon",
    lease_epoch=1,
):
    now = datetime.now(timezone.utc)
    return Envelope(
        run_id=run_id or "",
        project_id=project_id,
        challenge_id=challenge_id or project_id,
        sender_member_id=sender_member,
        receiver_member_id=receiver_member,
        sender_session_id=sender_session,
        receiver_session_id=receiver_session,
        request_id=request_id,
        lease_epoch=lease_epoch,
        created_at=now,
        deadline_at=now + timedelta(minutes=5),
        message_type=message_type,
        payload=payload or {},
    )


def test_plan_signals_outcomes_metadata_and_bindings():
    now = "2026-12-28T00:00:00+00:00"
    assert grew({"observations": 0, "work": 0, "flags": 0}, {"observations": 1, "work": 0, "flags": 0})
    assert grew({"observations": 2, "work": 2, "flags": 1}, {"observations": 2, "work": 3, "flags": 1})
    assert not grew({"observations": 2, "work": 2, "flags": 1}, {"observations": 2, "work": 2, "flags": 1})

    plan = {"must_intents": ["intent-a"], "ban_repeats": ["/same"]}
    before = {"observations": 0, "work": 0, "flags": 0}
    after = {"observations": 1, "work": 0, "flags": 0}
    assert plan_outcome(plan, before, after, {}) == "oracle"
    assert plan_outcome(plan, before, before, {"graph_actions": 1}) == "oracle"
    assert plan_outcome(plan, before, before, {"claimed_intents": ["other"], "steps": 2}) == "ignored"
    assert plan_outcome(plan, before, before, {"claimed_intents": ["intent-a"], "repeated_paths": ["/same"], "steps": 2}) == "ignored"
    assert plan_outcome(plan, before, before, {"claimed_intents": ["intent-a"], "steps": 0}) == "empty"
    assert plan_outcome(plan, before, before, {"claimed_intents": ["intent-a"], "steps": 2}) == "executed"

    first = progress_metadata({"progress_task_id": "old-task"}, {"observations": 1}, now=now, task_id="task-1")
    assert first["idle_plans"] == 0
    assert first["progress_task_ids"] == ["old-task", "task-1"]
    assert first["progress_task_id"] == "task-1"
    stale = progress_metadata(
        {
            "progress_sig": {"observations": 1},
            "idle_plans": 1,
            "idle_since": "earlier",
            "progress_task_id": "task-1",
            "progress_task_ids": ["task-1"],
        },
        {"observations": 1},
        now=now,
        task_id="task-2",
    )
    assert stale["idle_plans"] == 2
    assert stale["idle_since"] == "earlier"
    repeated = progress_metadata(
        {"progress_sig": {"observations": 1}, "idle_plans": 3, "progress_task_ids": ["t0"], "progress_task_id": "t0"},
        {"observations": 1},
        now=now,
        task_id="t0",
    )
    assert repeated["idle_plans"] == 3
    exempt = progress_metadata({"progress_sig": {"observations": 1}}, {"observations": 1}, now=now, exempt=True)
    assert exempt["idle_plans"] == 0
    advanced = progress_metadata(
        {
            "progress_sig": {"observations": 0},
            "idle_plans": 4,
            "hang_streak": 2,
            "no_progress_nudged": True,
            "recall_before_exhausted": True,
        },
        {"observations": 1},
        now=now,
    )
    assert advanced["idle_plans"] == 0
    assert advanced["hang_streak"] == 0
    assert advanced["no_progress_nudged"] is False
    assert advanced["recall_before_exhausted"] is False
    trimmed = progress_metadata(
        {"progress_sig": {"work": 0}, "progress_task_ids": [f"t{i}" for i in range(70)], "progress_task_id": "new"},
        {"work": 0},
        now=now,
        task_id="new",
    )
    assert len(trimmed["progress_task_ids"]) == 64
    assert trimmed["progress_task_ids"][-1] == "new"

    assert repeated_bindings("read", {"command": "curl https://example.com/a"}, ["curl https://example.com/a"]) == []
    assert repeated_bindings(
        "bash",
        {"command": " curl https://example.com/a ", "nested": {"list": ["http://host/b"]}},
        ["", "not-a-ban", "curl https://example.com/a", "/a", "http://host/b", "/longer", "https://example.com/a/other"],
    ) == ["curl https://example.com/a", "/a", "http://host/b"]


def test_plan_ledger_lifecycle_exhaustion_and_metrics(store):
    run = running(store, "plan-ledger")
    challenge = ready(store, run, "plan-challenge")
    with store.db.connect() as connection:
        project_id = project_store.create_project(connection, "Plan", "fixture://plan", "goal", "web")
    assert store.link_project(challenge["id"], project_id)["project_id"] == project_id
    assignment = store.assign(run["id"], challenge["id"], "amber", "plan-writer")

    with pytest.raises(ValueError, match="invalid plan source"):
        store.append_plan(run["id"], challenge["id"], source="nobody")
    with pytest.raises(CompetitionConflict, match="challenge is outside the run"):
        store.append_plan(run["id"], "missing-challenge", source="member", member="amber")

    plan1 = store.append_plan(
        run["id"],
        challenge["id"],
        source="member",
        member="amber",
        diagnosis="first pass",
        directions=("one", "two", "three", "four", "five"),
        must_intents=("intent-1",),
        ban_repeats=("/same",),
        evidence={"note": "proof"},
    )
    assert plan1["seq"] == 1
    assert len(plan1["directions"]) == 4
    assert plan1["evidence"] == {"note": "proof", "progress_sig": {"observations": 0, "work": 0, "flags": 0}}

    with store.db.connect() as connection:
        assert [p["id"] for p in store.recent_plans(challenge["id"], limit=0, connection=connection)] == [plan1["id"]]
        assert [p["id"] for p in store.active_plans(challenge["id"], connection=connection)] == [plan1["id"]]
    assert [p["id"] for p in store.recent_plans(challenge["id"], limit=500)] == [plan1["id"]]
    assert [p["id"] for p in store.active_plans(challenge["id"])] == [plan1["id"]]

    started = store.begin_plan_task(assignment, "task-1", "intent-1")
    assert started == {
        "task_id": "task-1",
        "since_sig": {"observations": 0, "work": 0, "flags": 0},
        "plan_ids": [plan1["id"]],
        "claimed_intents": [],
    }
    store.finish_plan_task(assignment, {"task_id": "task-1", "intent_id": "intent-1"}, steps=1)

    executed = store.settle_plan(plan1, "executed", evidence={"result": "ok"})
    assert executed["outcome"] == "executed"
    assert executed["retired_at"] is None

    plan2 = store.append_plan(run["id"], challenge["id"], source="member", member="amber", diagnosis="second")
    retired_first = next(p for p in store.recent_plans(challenge["id"]) if p["id"] == plan1["id"])
    assert retired_first["retired_at"] is not None
    assert plan2["seq"] == 2

    tightened = store.settle_plan(plan2, "ignored", evidence={"miss": 1})
    assert tightened["misses"] == 1
    assert tightened["retired_at"] is None
    blocked = store.append_plan(run["id"], challenge["id"], source="member", member="amber", diagnosis="blocked")
    assert blocked["id"] == plan2["id"]

    plan3 = store.append_plan(run["id"], challenge["id"], source="human", member="amber", diagnosis="human override")
    assert plan3["seq"] == 3
    empty = store.settle_plan(plan3, "empty", evidence={"steps": 0})
    assert empty["outcome"] == "empty"
    assert empty["retired_at"] is None

    assert store.settle_plan(plan2, "ignored", evidence={"miss": 2})["misses"] == 2
    retired = store.settle_plan(plan2, "ignored", evidence={"miss": 3})
    assert retired["misses"] == 3
    assert retired["retired_at"] is not None

    already_retired = store.settle_plan(plan1, "oracle", evidence={"late": True})
    assert already_retired["outcome"] == "executed"
    assert store.settle_plan({"run_id": run["id"], "id": "missing-plan"}, "executed", evidence={}) is None

    plan4 = store.append_plan(run["id"], challenge["id"], source="member", member="amber", diagnosis="fourth")
    assert plan4["seq"] == 4
    plan5 = store.append_plan(run["id"], challenge["id"], source="policy", diagnosis="policy direction")
    assert plan5["seq"] == 5
    assert plan5["member"] is None
    started2 = store.begin_plan_task(assignment, "task-2", "intent-2")
    assert started2["plan_ids"] == [plan4["id"], plan5["id"]]
    oracle = store.settle_plan(plan4, "oracle", evidence={"oracle": True})
    assert oracle["outcome"] == "oracle"
    assert oracle["retired_at"] is not None
    assert store.settle_plan(plan4, "ignored", evidence={})["outcome"] == "oracle"
    store.finish_plan_task(
        assignment,
        {"task_id": "task-2", "intent_id": "intent-2"},
        steps=2,
        graph_actions=True,
        repeated_paths=("/same",),
        status="failed",
        error_kind="timeout",
    )
    store.finish_plan_task(assignment, {"task_id": "task-2", "intent_id": "intent-2"}, steps=99)

    exhausted = store.set_challenge_exhausted(
        run["id"], challenge["id"], now=datetime.now(timezone.utc) + timedelta(minutes=1)
    )
    assert exhausted["state"] == "exhausted"
    assert exhausted["metadata"]["exhausted_reason"] == "graph_idle"
    assert store.set_challenge_exhausted(run["id"], challenge["id"]) is None
    with store.db.connect() as connection:
        store.note_assignment_releases(connection, [{"role": "wp"}])
    assert store.release(assignment["id"], assignment["lease_owner"], assignment["epoch"])
    with pytest.raises(CompetitionConflict, match="plan writer lost its lease"):
        store.begin_plan_task({**assignment, "epoch": assignment["epoch"] + 1}, "stale", "intent")

    run_row = store.get_run(run["id"])
    reset_rows = store.reset_challenge_exhausted(run["id"], revision=run_row["revision"])
    assert [row["id"] for row in reset_rows] == [challenge["id"]]
    with pytest.raises(CompetitionConflict, match="stale run revision"):
        store.reset_challenge_exhausted(run["id"], revision=run_row["revision"])
    with pytest.raises(CompetitionConflict, match="stale run revision"):
        store.reset_challenge_exhausted("missing-run", revision=1)

    second = store.assign(run["id"], challenge["id"], "amber", "plan-writer-2")
    store.finish_plan_task(second, {"task_id": "task-3", "intent_id": "intent-3"}, steps=1)
    assert store.release(second["id"], second["lease_owner"], second["epoch"])

    stopped = store.transition_run(run["id"], "stopped", revision=store.get_run(run["id"])["revision"])
    with pytest.raises(CompetitionConflict, match="reset requires a running or paused run"):
        store.reset_challenge_exhausted(run["id"], revision=stopped["revision"])

    metrics = store.plan_metrics(run["id"])
    assert metrics["outcomes"] == {"pending": 1, "executed": 1, "ignored": 1, "empty": 1, "oracle": 1}
    assert metrics["settlements"] == {"executed": 1, "ignored": 3, "empty": 1, "oracle": 1}
    assert metrics["ignored_rate"] == 0.5
    assert metrics["event_counts"]["plan.created"] == 5
    assert metrics["event_counts"]["challenge.binding_tightened"] == 2
    assert metrics["event_counts"]["challenge.binding_retired"] == 1
    assert metrics["event_counts"]["challenge.exhausted"] == 1
    assert metrics["event_counts"]["challenge.exhausted_reset"] == 1
    assert metrics["ban_repeat_tasks"] == 1
    assert metrics["ban_repeat_rate"] == pytest.approx(1 / 3)
    assert metrics["exhausted_challenges"] == 0


def test_wp_job_claims_retry_schedule_and_fenced_finish(store):
    run = running(store, "wp-jobs")
    challenge = ready(store, run, "wp-challenge")
    with store.db.connect() as connection:
        project_id = project_store.create_project(connection, "WP", "fixture://wp", "goal", "web")
    store.link_project(challenge["id"], project_id)
    with store.db.connect() as connection:
        connection.execute(
            "INSERT INTO agent_sessions (id,kind,task_key,state) VALUES ('wp-session','competition','wp-task','active')"
        )
        connection.execute(
            "INSERT INTO competition_sessions (id,run_id,challenge_id,member) VALUES ('wp-session',%s,%s,'agate')",
            (run["id"], challenge["id"]),
        )
        connection.execute(
            "INSERT INTO competition_wp_jobs (challenge_id,run_id,member,session_id) VALUES (%s,%s,'agate','wp-session')",
            (challenge["id"], run["id"]),
        )

    assert store.claim_wp_job(run["id"], "wp-owner", require_verified=True) is None
    claimed = store.claim_wp_job(run["id"], "wp-owner")
    assert claimed["job"]["status"] == "running"
    assert claimed["job"]["attempts"] == 1
    assert claimed["assignment"]["role"] == "wp"
    assert store.claim_wp_job(run["id"], "wp-owner") is None

    with pytest.raises(CompetitionConflict, match="WP writer lost its assignment"):
        store.finish_wp_job({**claimed["assignment"], "lease_owner": "someone-else"})
    deferred = store.finish_wp_job(claimed["assignment"], error="temporary")
    assert deferred["status"] == "deferred"
    assert deferred["last_error"] == "temporary"

    with store.db.connect() as connection:
        connection.execute("UPDATE competition_wp_jobs SET next_attempt_at=now() WHERE challenge_id=%s", (challenge["id"],))
    claimed2 = store.claim_wp_job(run["id"], "wp-owner")
    assert claimed2["job"]["attempts"] == 2
    without_run = {k: v for k, v in claimed2["assignment"].items() if k != "run_id"}
    done = store.finish_wp_job(without_run, artifact_path="reports/one.md")
    assert done["status"] == "done"
    assert done["artifact_path"] == "reports/one.md"
    assert store.claim_wp_job(run["id"], "wp-owner") is None

    with store.db.connect() as connection:
        connection.execute(
            "UPDATE competition_wp_jobs SET status='pending',attempts=3,artifact_path=NULL,last_error=NULL,next_attempt_at=now() WHERE challenge_id=%s",
            (challenge["id"],),
        )
        connection.execute("UPDATE projects SET status='solved',flag='flag{test}' WHERE id=%s", (project_id,))
    verified = store.claim_wp_job(run["id"], "wp-owner", require_verified=True)
    assert verified["job"]["attempts"] == 4
    deferred_again = store.finish_wp_job(verified["assignment"])
    assert deferred_again["status"] == "deferred"
    assert deferred_again["last_error"] == "WP attempt failed"

    with store.db.connect() as connection:
        connection.execute(
            "UPDATE competition_wp_jobs SET attempts=4,next_attempt_at=now() WHERE challenge_id=%s", (challenge["id"],)
        )
    final_claim = store.claim_wp_job(run["id"], "wp-owner")
    assert final_claim["job"]["attempts"] == 5
    failed = store.finish_wp_job(final_claim["assignment"])
    assert failed["status"] == "failed"
    assert failed["last_error"] == "WP attempt failed; retry limit exceeded"


def test_message_authorization_claim_lease_and_cursors(store):
    run = running(store, "mail-run")
    challenge = ready(store, run, "mail-challenge")
    sender = store.assign(run["id"], challenge["id"], "amber", "mail-owner")
    receiver = store.assign(run["id"], challenge["id"], "agate", "mail-owner", role="helper")
    msg = _message(
        request_id="claim-1",
        sender_member="amber",
        sender_session=sender["session_id"],
        receiver_member="agate",
        receiver_session=receiver["session_id"],
        run_id=run["id"],
        challenge_id=challenge["id"],
        payload={"step": 1},
        lease_epoch=sender["epoch"],
    )
    data = msg.model_dump(mode="json")
    assert store.authorize_message(msg) is True
    with store.db.connect() as connection:
        assert store.authorize_message(msg, connection=connection) is True
    assert store.authorize_message({**data, "protocol_version": 2}) is False
    assert store.authorize_message({**data, "receiver_session_id": "missing"}) is False
    assert store.authorize_message({**data, "lease_epoch": 999}) is False
    service = {**data, "sender_member_id": SERVICE_MEMBER_ID, "sender_session_id": SERVICE_MEMBER_ID, "lease_epoch": 1}
    assert store.authorize_message(service) is True
    assert store.authorize_message({**service, "message_type": "status"}) is False

    with pytest.raises(CompetitionConflict, match="message session or lease is not active"):
        store.claim_message({**data, "lease_epoch": 999})
    with pytest.raises(CompetitionConflict, match="message session or lease is not active"):
        store.persist_recon_message({**data, "lease_epoch": 999})
    with store.db.connect() as connection:
        command = _message(
            request_id="command-1",
            sender_member="amber",
            sender_session=sender["session_id"],
            receiver_member="agate",
            receiver_session=receiver["session_id"],
            run_id=run["id"],
            challenge_id=challenge["id"],
            message_type="command",
            lease_epoch=sender["epoch"],
        )
        with pytest.raises(CompetitionConflict, match="not asynchronous"):
            persist_async(connection, command.model_dump(mode="json"))

    assert store.claim_message(msg) is None
    in_progress = store.claim_message(msg)
    assert in_progress == {"status": "in_progress", "request_id": "claim-1"}
    with pytest.raises(CompetitionConflict, match="message is still owned by a synchronous execution"):
        store.persist_recon_message(msg)
    changed = _message(
        request_id="claim-1",
        sender_member="amber",
        sender_session=sender["session_id"],
        receiver_member="agate",
        receiver_session=receiver["session_id"],
        run_id=run["id"],
        challenge_id=challenge["id"],
        payload={"step": 2},
        lease_epoch=sender["epoch"],
    )
    with pytest.raises(CompetitionConflict, match="request id reused with a different message"):
        store.persist_recon_message(changed)
    with pytest.raises(CompetitionConflict, match="request id reused with a different message"):
        store.claim_message(changed)

    with pytest.raises(CompetitionConflict, match="not owned by this execution"):
        store.finish_message({**data, "request_id": "never-claimed"}, {})
    result = {"ok": True}
    store.finish_message(msg, result)
    store.finish_message(msg, result)
    with pytest.raises(CompetitionConflict, match="not owned by this execution"):
        store.finish_message(msg, {"ok": False})
    done = store.claim_message(msg)
    assert done == {"ok": True}

    with store.db.connect() as connection:
        row = connection.execute(
            "SELECT sequence FROM competition_messages WHERE run_id=%s AND request_id=%s",
            (run["id"], "claim-1"),
        ).fetchone()
        connection.execute(
            "UPDATE competition_messages SET created_at=now()-interval '10 minutes' WHERE sequence=%s",
            (row["sequence"],),
        )
    assert [r["sequence"] for r in store.undelivered_messages(run["id"], older_than_seconds=60)] == [row["sequence"]]
    assert store.message_cursor(receiver["session_id"]) == 0
    replay = store.replay_messages(receiver["session_id"], after=0, limit=0)
    assert [r["sequence"] for r in replay] == [row["sequence"]]
    with pytest.raises(ValueError, match="cannot be negative"):
        store.advance_message_cursor(receiver["session_id"], -1)
    with pytest.raises(KeyError):
        store.advance_message_cursor("missing-session", 0)
    with pytest.raises(CompetitionConflict, match="last persisted message"):
        store.advance_message_cursor(receiver["session_id"], row["sequence"] + 100)
    assert store.advance_message_cursor(receiver["session_id"], row["sequence"]) == row["sequence"]
    assert store.message_cursor(receiver["session_id"]) == row["sequence"]
    assert store.replay_messages(receiver["session_id"], after=None) == []
    assert store.advance_message_cursor(receiver["session_id"], 0) == row["sequence"]
    assert store.undelivered_messages(run["id"], older_than_seconds=60) == []

    fragment_session = sender["session_id"]
    assert store.message_fragment(fragment_session, 5) == 0
    assert store.message_fragment(fragment_session, 5, 10) == 10
    assert store.message_fragment(fragment_session, 5) == 10
    assert store.message_fragment(fragment_session, 6) == 0
    assert store.message_fragment(fragment_session, 6, 20) == 20
    assert store.message_fragment(fragment_session, 6) == 20


def test_project_mailbox_participants_and_collaboration(store):
    run = running(store, "mailbox")
    challenge = ready(store, run, "mailbox-challenge")
    with store.db.connect() as connection:
        seated_project = project_store.create_project(connection, "Seated", "fixture://seated", "goal", "web")
    store.link_project(challenge["id"], seated_project)
    amber = store.assign(run["id"], challenge["id"], "amber", "seat-owner")
    agate = store.assign(run["id"], challenge["id"], "agate", "seat-owner", role="helper")
    with store.db.connect() as connection:
        assert {p["member"] for p in participants(connection, seated_project)} == {"amber", "agate"}
    assert store.release(amber["id"], amber["lease_owner"], amber["epoch"])
    assert store.release(agate["id"], agate["lease_owner"], agate["epoch"])
    with store.db.connect() as connection:
        assert participants(connection, seated_project) == []

    with store.db.connect() as connection:
        project_id = project_store.create_project(connection, "Mail", "fixture://mail", "goal", "web")
        for member, session_id, owner, token in (
            ("amber", "agent-s1", "owner-1", "lease-1"),
            ("agate", "agent-s2", "owner-2", "lease-2"),
        ):
            connection.execute(
                "INSERT INTO agent_sessions (id,kind,task_key,state) VALUES (%s,'project',%s,'active')",
                (session_id, f"task-{session_id}"),
            )
            connection.execute(
                """INSERT INTO agent_session_writers
                   (session_id,worker_kind,owner,epoch,lease_expires_at,last_renewed_at)
                   VALUES (%s,'project',%s,1,now()+interval '5 minutes',now())""",
                (session_id, owner),
            )
            work = connection.execute(
                """INSERT INTO foundation_work
                   (project_id,item_key,kind,status,question,member,lease_owner,lease_token,
                    lease_expires_at,created_at,updated_at)
                   VALUES (%s,%s,'investigate','claimed','mail',%s,%s,%s,
                           now()+interval '5 minutes',now(),now()) RETURNING id""",
                (project_id, f"item-{session_id}", member, owner, token),
            ).fetchone()
            register_project_session(
                connection,
                project_id=project_id,
                member=member,
                intent_id=str(work["id"]),
                session_id=session_id,
                owner=owner,
                epoch=1,
                lease_token=token,
            )
        assert {p["member"] for p in participants(connection, project_id)} == {"amber", "agate"}
        receipts = publish_to_project(connection, project_id, {"kind": "mail", "text": "hello"}, event_id="project-event-1")
        assert {r["receiver"] for r in receipts} == {"amber", "agate"}
        repeated = publish_to_project(connection, project_id, {"kind": "mail", "text": "hello"}, event_id="project-event-1")
        assert [r["sequence"] for r in repeated] == [r["sequence"] for r in receipts]
        with pytest.raises(ValueError, match="sender session or work lease is not active"):
            publish_to_project(
                connection, project_id, {"kind": "mail"}, event_id="project-event-bad",
                source="amber", sender_session_id="missing",
            )
        direct = publish_to_project(
            connection, project_id, {"kind": "mail", "text": "from amber"}, event_id="project-event-2", source="amber"
        )
        assert [r["receiver"] for r in direct] == ["agate"]
        with pytest.raises(CompetitionConflict, match="request id reused with a different message"):
            publish_to_project(
                connection, project_id, {"kind": "mail", "text": "changed"}, event_id="project-event-2", source="amber"
            )

    project_message = _message(
        request_id="project-manual-1",
        sender_member="amber",
        sender_session="agent-s1",
        receiver_member="agate",
        receiver_session="agent-s2",
        project_id=project_id,
        payload={"kind": "manual"},
    )
    row = store.persist_recon_message(project_message)
    assert row["envelope"]["project_id"] == project_id
    assert row["envelope"]["challenge_id"] == project_id
    data = project_message.model_dump(mode="json")
    assert store.authorize_message(project_message) is True
    assert store.authorize_message(data) is True
    assert store.authorize_message({**data, "protocol_version": 2}) is False
    assert store.authorize_message({**data, "challenge_id": "other"}) is False
    assert store.authorize_message({**data, "receiver_session_id": "missing"}) is False
    service = {**data, "sender_member_id": SERVICE_MEMBER_ID, "sender_session_id": SERVICE_MEMBER_ID, "lease_epoch": 1}
    assert store.authorize_message(service) is True
    assert store.authorize_message({**service, "message_type": "status"}) is False
    assert store.authorize_message({**data, "lease_epoch": 99}) is False
    with pytest.raises(CompetitionConflict, match="message session or lease is not active"):
        store.persist_recon_message({**data, "lease_epoch": 99})

    replay = store.replay_messages("agent-s2")
    assert len(replay) == 3
    assert {m["envelope"]["project_id"] for m in replay} == {project_id}
    maximum = replay[-1]["sequence"]
    assert store.advance_message_cursor("agent-s2", maximum) == maximum
    assert store.message_cursor("agent-s2") == maximum
