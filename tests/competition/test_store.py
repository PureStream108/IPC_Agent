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
