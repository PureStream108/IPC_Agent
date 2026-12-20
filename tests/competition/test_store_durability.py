"""Competition store durability: recon, workspace artefacts, seat health and restart.

Recon is the highest-volume writer and must not serialise on a global lock;
workspace writes are versioned and recover from a missing or corrupt file; seat
health separates coordinator liveness from actual progress; and a coordinator
restart recovers the checkpoint, artefact and deadline of the same seat.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import zmq
from psycopg.types.json import Jsonb

from backend.competition.fixture import FixturePlatform
from backend.competition.service import CompetitionService
from backend.competition.store import CompetitionConflict, CompetitionStore
from backend.competition.transport import Envelope, ReconPublisher, ReconSubscriber
from backend.competition.workspace import SharedWorkspace
from backend.core.orchestrator import Orchestrator
from backend.ops.models import PlatformWorkflowSpec
from backend.persistence.database import Database
from backend.platform.mapping import PlatformChallenge
from backend.projects import store as project_store
from tests.support.competition import (
    FixtureConfig,
    FixtureLogger,
    FixtureOps,
    FixtureOrchestrator,
    fixture_spec,
)

pytestmark = pytest.mark.postgres

_recovery_logger = logging.getLogger(__name__)


@pytest.fixture
def store():
    db = Database().configure()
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

def test_submission_dedupe_wrong_cooldown_and_redaction(store):
    run = running(store)
    challenge = ready(store, run)
    assignment = store.assign(run["id"], challenge["id"], "amber", "worker")
    queued = store.queue_candidate(assignment, "flag{wrong}", "derived from output", 0)
    duplicate = store.queue_candidate(assignment, "flag{wrong}", "derived from output", 0)
    assert duplicate["id"] == queued["id"]

    claimed = store.claim_submission(run["id"])
    assert claimed["id"] == queued["id"]
    result = store.finish_submission(claimed["id"], {"verdict": "wrong"})
    assert result["status"] == "wrong"
    assert store.claim_submission(run["id"]) is None
    assert "candidate" not in store.submission(queued["id"])
    assert store.submission(queued["id"], reveal_candidate=True)["candidate"] == "flag{wrong}"
    assert store.challenges(run["id"])[0]["wrong_count"] == 1


def test_correct_closeout_creates_original_author_wp_job(store):
    run = running(store)
    challenge = ready(store, run)
    assignment = store.assign(run["id"], challenge["id"], "agate", "worker")
    queued = store.queue_candidate(assignment, "flag{correct}", "verified exploit", 0)
    claimed = store.claim_submission(run["id"])
    assert claimed["id"] == queued["id"]
    with pytest.raises(CompetitionConflict, match="requires a correct"), store.db.connect() as connection:
        store.finalize_correct_challenge(connection, run["id"], challenge["id"])
    store.finish_submission(
        claimed["id"], {"verdict": "correct", "submission_id": "remote-1"}
    )

    assert store.challenges(run["id"])[0]["state"] == "solving"
    with store.db.connect() as connection:
        assert connection.execute(
            "SELECT 1 FROM competition_wp_jobs WHERE challenge_id=%s", (challenge["id"],),
        ).fetchone() is None
        store.finalize_correct_challenge(connection, run["id"], challenge["id"])
        store.finalize_correct_challenge(connection, run["id"], challenge["id"])
    solved = store.challenges(run["id"])[0]
    assert solved["state"] == "solved"
    with store.db.connect() as connection:
        job = connection.execute(
            "SELECT * FROM competition_wp_jobs WHERE challenge_id=%s", (challenge["id"],)
        ).fetchone()
    assert job["member"] == "agate"
    assert job["session_id"] == assignment["session_id"]
    assert store.release(assignment["id"], "worker", assignment["epoch"])
    claimed_wp = store.claim_wp_job(run["id"], "wp-worker")
    assert claimed_wp["job"]["member"] == "agate"
    assert claimed_wp["assignment"]["session_id"] == assignment["session_id"]
    deferred = store.finish_wp_job(
        claimed_wp["assignment"], error="provider temporarily unavailable"
    )
    assert deferred["status"] == "deferred"
    assert deferred["last_error"] == "provider temporarily unavailable"


def test_pair_messages_are_authorized_idempotent_and_replayable(store):
    run = running(store)
    challenge = ready(store, run)
    sender = store.assign(run["id"], challenge["id"], "amber", "worker-a")
    receiver = store.assign(
        run["id"], challenge["id"], "agate", "worker-b", role="helper"
    )
    now = datetime.now(timezone.utc)
    message = Envelope(
        run_id=run["id"], challenge_id=challenge["id"],
        sender_member_id="amber", receiver_member_id="agate",
        sender_session_id=sender["session_id"], receiver_session_id=receiver["session_id"],
        request_id="request-1", lease_epoch=sender["epoch"],
        created_at=now, deadline_at=now + timedelta(seconds=30),
        message_type="command", payload={"task": "inspect"},
    )
    assert store.authorize_message(message)
    assert store.claim_message(message) is None
    assert store.claim_message(message)["status"] == "in_progress"
    store.finish_message(message, {"status": "success", "artifact": "shared/a.txt"})
    assert store.claim_message(message)["artifact"] == "shared/a.txt"

    replay = store.replay_messages(receiver["session_id"])
    assert len(replay) == 1
    assert replay[0]["envelope"]["request_id"] == "request-1"
    assert store.advance_message_cursor(receiver["session_id"], replay[0]["sequence"]) == replay[0]["sequence"]
    assert store.replay_messages(receiver["session_id"]) == []

    changed = message.model_copy(update={"payload": {"task": "different"}})
    with pytest.raises(CompetitionConflict, match="different message"):
        store.claim_message(changed)


def test_recon_persists_concurrently_without_a_global_lock(store):
    """Recon is the highest-volume writer: it must not serialize on one lock.

    The assertion is structural rather than timing-based: a second connection
    holding the run shard still lets a recon insert commit, which is only true
    once ``persist_recon_message`` relies on UNIQUE (run_id,request_id) instead
    of the database-wide advisory lock.
    """
    import threading

    run = running(store)
    challenge = ready(store, run, "concurrent-recon")
    sender = store.assign(run["id"], challenge["id"], "amber", "worker-a")
    receiver = store.assign(
        run["id"], challenge["id"], "agate", "worker-b", role="helper"
    )
    now = datetime.now(timezone.utc)

    def message(request_id: str) -> Envelope:
        return Envelope(
            run_id=run["id"], challenge_id=challenge["id"],
            sender_member_id="amber", receiver_member_id="agate",
            sender_session_id=sender["session_id"],
            receiver_session_id=receiver["session_id"],
            request_id=request_id, lease_epoch=sender["epoch"],
            created_at=now, deadline_at=now + timedelta(minutes=5),
            message_type="recon", payload={"value": request_id},
        )

    holding = threading.Event()
    release = threading.Event()
    failure: list[BaseException] = []

    def hold_the_run_shard() -> None:
        try:
            with store.db.connect() as connection:
                store._lock(connection, run["id"])
                holding.set()
                release.wait(10)
        except BaseException as exc:
            _recovery_logger.debug('Error handled in hold_the_run_shard', exc_info=True)
            failure.append(exc)
            holding.set()

    holder = threading.Thread(target=hold_the_run_shard, daemon=True)
    holder.start()
    try:
        assert holding.wait(10)
        assert not failure
        record = store.persist_recon_message(message("free-recon"))
        assert record["status"] == "done"
    finally:
        release.set()
        holder.join(10)
    assert not failure


def test_concurrent_recon_of_one_request_id_stays_idempotent(store):
    """Without the lock, two writers race the unique key; both must succeed."""
    import threading

    run = running(store)
    challenge = ready(store, run, "racing-recon")
    sender = store.assign(run["id"], challenge["id"], "amber", "worker-a")
    receiver = store.assign(
        run["id"], challenge["id"], "agate", "worker-b", role="helper"
    )
    now = datetime.now(timezone.utc)
    envelope = Envelope(
        run_id=run["id"], challenge_id=challenge["id"],
        sender_member_id="amber", receiver_member_id="agate",
        sender_session_id=sender["session_id"],
        receiver_session_id=receiver["session_id"],
        request_id="raced", lease_epoch=sender["epoch"],
        created_at=now, deadline_at=now + timedelta(minutes=5),
        message_type="recon", payload={"value": "raced"},
    )

    start = threading.Barrier(4)
    results: list[dict] = []
    failures: list[BaseException] = []
    lock = threading.Lock()

    def persist() -> None:
        try:
            start.wait(10)
            record = store.persist_recon_message(envelope)
            with lock:
                results.append(record)
        except BaseException as exc:
            _recovery_logger.debug('Error handled in persist', exc_info=True)
            with lock:
                failures.append(exc)

    threads = [threading.Thread(target=persist, daemon=True) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)

    assert not failures
    assert len(results) == 4
    assert len({record["sequence"] for record in results}) == 1


def test_two_runs_do_not_contend_on_the_same_lock_shard(store):
    """A finished run's shard must not block a new run's slot transitions."""
    import threading

    first = running(store, "first-run")
    store.transition_run(
        first["id"], "stopped", revision=first["revision"], permit_active=True
    )
    second = running(store, "second-run")
    challenge = ready(store, second, "sharded")

    holding = threading.Event()
    release = threading.Event()
    failure: list[BaseException] = []

    def hold_first_run_shard() -> None:
        try:
            with store.db.connect() as connection:
                store._lock(connection, first["id"])
                holding.set()
                release.wait(10)
        except BaseException as exc:
            _recovery_logger.debug('Error handled in hold_first_run_shard', exc_info=True)
            failure.append(exc)
            holding.set()

    holder = threading.Thread(target=hold_first_run_shard, daemon=True)
    holder.start()
    try:
        assert holding.wait(10)
        assert not failure
        assignment = store.assign(
            second["id"], challenge["id"], "amber", "worker-a"
        )
        assert assignment["member"] == "amber"
    finally:
        release.set()
        holder.join(10)
    assert not failure


def test_recon_postgres_publisher_replays_across_offline_and_restart(store):
    """The durable row, not the live PUB socket, is the delivery source."""
    run = running(store)
    challenge = ready(store, run, "recon")
    sender = store.assign(run["id"], challenge["id"], "amber", "recon-sender")
    receiver = store.assign(
        run["id"], challenge["id"], "agate", "recon-receiver", role="helper"
    )
    now = datetime.now(timezone.utc)

    def message(request_id: str, value: str) -> Envelope:
        return Envelope(
            run_id=run["id"], challenge_id=challenge["id"],
            sender_member_id="amber", receiver_member_id="agate",
            sender_session_id=sender["session_id"],
            receiver_session_id=receiver["session_id"],
            request_id=request_id, lease_epoch=sender["epoch"],
            created_at=now, deadline_at=now + timedelta(minutes=5),
            message_type="recon", payload={"value": value},
        )

    context = zmq.Context()
    publisher = ReconPublisher(
        "inproc://competition-recon-postgres",
        store.persist_recon_message,
        context=context,
    )
    try:
        first = publisher.publish(message("recon-1", "one"))

        subscriber = ReconSubscriber(
            "inproc://competition-recon-postgres", challenge["id"],
            session_id=receiver["session_id"],
            replay=store.replay_messages,
            advance=store.advance_message_cursor,
            context=context,
        )
        try:
            record = subscriber.receive(timeout_ms=0)
            assert record["sequence"] == first["sequence"]
            assert record["envelope"]["payload"] == {"value": "one"}
            assert subscriber.ack() == first["sequence"]
        finally:
            subscriber.close()

        second = publisher.publish(message("recon-2", "two"))
        assert publisher.publish(message("recon-2", "two"))["sequence"] == second["sequence"]
        third = publisher.publish(message("recon-3", "three"))

        def reverse_replay(session_id, **kwargs):
            return list(reversed(store.replay_messages(session_id, **kwargs)))

        restarted = ReconSubscriber(
            "inproc://competition-recon-postgres", challenge["id"],
            session_id=receiver["session_id"],
            replay=reverse_replay,
            advance=store.advance_message_cursor,
            context=context,
        )
        try:
            assert restarted.receive(timeout_ms=0)["sequence"] == second["sequence"]
            assert restarted.ack() == second["sequence"]
            assert restarted.receive(timeout_ms=0)["sequence"] == third["sequence"]
            assert restarted.ack() == third["sequence"]
            assert restarted.receive(timeout_ms=0) is None
        finally:
            restarted.close()
    finally:
        publisher.close()
        context.term()


def test_orchestrator_report_bridge_uses_durable_recon_store(store):
    """The production report bridge persists one record per helper seat."""
    run = running(store, "recon-bridge")
    challenge = ready(store, run, "bridge")
    store.assign(run["id"], challenge["id"], "amber", "bridge-a")
    receiver = store.assign(
        run["id"], challenge["id"], "agate", "bridge-b", role="helper"
    )

    class Competition:
        def __init__(self):
            self.messages = []

        def publish_recon(self, message):
            self.messages.append(message)
            return store.persist_recon_message(message)

    class Logger:
        def project(self, *args, **kwargs):
            raise AssertionError(f"unexpected recon bridge error: {args} {kwargs}")

    competition = Competition()
    orchestrator = object.__new__(Orchestrator)
    orchestrator.state = SimpleNamespace(
        db=store.db,
        competition=competition,
        logger=Logger(),
    )
    with store.db.connect() as connection:
        project_id = project_store.create_project(
            connection,
            "Recon bridge project",
            "fixture://recon-bridge",
            "bridge recon",
            "web",
        )

    orchestrator._publish_competition_recon(
        project_id,
        "amber",
        event_id="report:bridge-1",
        payload={"kind": "confirmed_fact", "description": "shared evidence"},
    )

    with store.db.connect() as connection:
        connection.execute(
            "UPDATE competition_challenges SET project_id=%s WHERE id=%s",
            (project_id, challenge["id"]),
        )
    orchestrator._publish_competition_recon(
        project_id,
        "amber",
        event_id="report:bridge-2",
        payload={"kind": "confirmed_fact", "description": "shared evidence"},
    )

    assert len(competition.messages) == 1
    replay = store.replay_messages(receiver["session_id"])
    assert len(replay) == 1
    assert replay[0]["envelope"]["receiver_member_id"] == "agate"
    assert replay[0]["envelope"]["payload"]["description"] == "shared evidence"


def test_shared_workspace_rejects_stale_writes_without_losing_content(store, tmp_path):
    run = running(store)
    challenge = ready(store, run)
    assignment = store.assign(run["id"], challenge["id"], "amber", "worker")
    workspace = SharedWorkspace(store.db, tmp_path)

    first = workspace.write(
        challenge["id"], "analysis/result.txt", b"version one",
        session_id=assignment["session_id"], assignment_id=assignment["id"],
        lease_owner=assignment["lease_owner"], lease_epoch=assignment["epoch"],
        expected_version=None,
    )
    second = workspace.write(
        challenge["id"], "analysis/result.txt", b"version two",
        session_id=assignment["session_id"], assignment_id=assignment["id"],
        lease_owner=assignment["lease_owner"], lease_epoch=assignment["epoch"],
        expected_version=first["version"],
    )
    with pytest.raises(CompetitionConflict, match="version conflict"):
        workspace.write(
            challenge["id"], "analysis/result.txt", b"stale overwrite",
            session_id=assignment["session_id"], assignment_id=assignment["id"],
            lease_owner=assignment["lease_owner"], lease_epoch=assignment["epoch"],
            expected_version=first["version"],
        )
    metadata, content = workspace.read(challenge["id"], "analysis/result.txt")
    assert metadata["version"] == second["version"] == 2
    assert content == b"version two"
    with pytest.raises(ValueError, match="relative path"):
        workspace.write(
            challenge["id"], "../escape", b"bad",
            session_id=assignment["session_id"], assignment_id=assignment["id"],
            lease_owner=assignment["lease_owner"], lease_epoch=assignment["epoch"],
            expected_version=None,
        )


def test_shared_workspace_requires_live_assignment_fence_and_enforces_quota(store, tmp_path):
    run = running(store)
    challenge = ready(store, run, "fenced")
    assignment = store.assign(run["id"], challenge["id"], "amber", "worker")
    workspace = SharedWorkspace(
        store.db, tmp_path, max_total_bytes=4, min_free_bytes=0,
    )
    kwargs = {
        "session_id": assignment["session_id"],
        "assignment_id": assignment["id"],
        "lease_owner": assignment["lease_owner"],
        "lease_epoch": assignment["epoch"],
        "expected_version": None,
    }
    workspace.write(challenge["id"], "a.txt", b"1234", **kwargs)
    with pytest.raises(CompetitionConflict, match="quota"):
        workspace.write(challenge["id"], "b.txt", b"5", **kwargs)
    store.release(assignment["id"], assignment["lease_owner"], assignment["epoch"])
    with pytest.raises(CompetitionConflict, match="stale"):
        workspace.write(challenge["id"], "a.txt", b"x", **kwargs)


def test_shared_workspace_recovers_missing_or_corrupt_files_and_isolates_challenges(
    store, tmp_path
):
    run = running(store)
    first = ready(store, run, "workspace-one")
    second = ready(store, run, "workspace-two")
    first_assignment = store.assign(run["id"], first["id"], "amber", "workspace-a")
    second_assignment = store.assign(run["id"], second["id"], "agate", "workspace-b")
    workspace = SharedWorkspace(store.db, tmp_path, min_free_bytes=0)

    first_row = workspace.write(
        first["id"], "notes.txt", b"first", session_id=first_assignment["session_id"],
        assignment_id=first_assignment["id"], lease_owner=first_assignment["lease_owner"],
        lease_epoch=first_assignment["epoch"], expected_version=None,
    )
    second_row = workspace.write(
        second["id"], "notes.txt", b"second", session_id=second_assignment["session_id"],
        assignment_id=second_assignment["id"], lease_owner=second_assignment["lease_owner"],
        lease_epoch=second_assignment["epoch"], expected_version=None,
    )
    assert first_row["path"] == second_row["path"] == "notes.txt"
    assert (tmp_path / first["id"] / "shared" / "notes.txt").read_bytes() == b"first"
    assert (tmp_path / second["id"] / "shared" / "notes.txt").read_bytes() == b"second"

    first_path = tmp_path / first["id"] / "shared" / "notes.txt"
    first_path.unlink()
    with pytest.raises(CompetitionConflict, match="metadata exists"):
        workspace.read(first["id"], "notes.txt")
    workspace.write(
        first["id"], "notes.txt", b"restored", session_id=first_assignment["session_id"],
        assignment_id=first_assignment["id"], lease_owner=first_assignment["lease_owner"],
        lease_epoch=first_assignment["epoch"], expected_version=first_row["version"],
    )
    first_path.write_bytes(b"tampered")
    with pytest.raises(CompetitionConflict, match="does not match"):
        workspace.read(first["id"], "notes.txt")


def test_shared_workspace_rejects_disk_shortage_before_creating_metadata(
    store, tmp_path, monkeypatch
):
    run = running(store)
    challenge = ready(store, run, "disk-shortage")
    assignment = store.assign(run["id"], challenge["id"], "amber", "disk-worker")
    workspace = SharedWorkspace(store.db, tmp_path, min_free_bytes=10)
    monkeypatch.setattr(
        "backend.competition.workspace.shutil.disk_usage",
        lambda _path: SimpleNamespace(free=9),
    )
    with pytest.raises(CompetitionConflict, match="insufficient disk space"):
        workspace.write(
            challenge["id"], "blocked.txt", b"content",
            session_id=assignment["session_id"], assignment_id=assignment["id"],
            lease_owner=assignment["lease_owner"], lease_epoch=assignment["epoch"],
            expected_version=None,
        )
    with store.db.connect() as connection:
        assert connection.execute(
            "SELECT 1 FROM competition_artifacts WHERE challenge_id=%s AND path=%s",
            (challenge["id"], "blocked.txt"),
        ).fetchone() is None
    assert not (tmp_path / challenge["id"] / "shared" / "blocked.txt").exists()


def test_session_health_separates_the_four_signals_the_ui_merged(store):
    """Health must distinguish coordinator liveness from actual progress (P5c)."""
    run = running(store)
    challenge = ready(store, run, "health-signals")
    assignment = store.assign(run["id"], challenge["id"], "amber", "coordinator")

    fresh = store.session_health(assignment["session_id"])
    assert fresh["worker_live"] is True
    assert fresh["event_count"] == 0
    assert fresh["quiet_seconds"] >= 0

    store.append_event(
        assignment["session_id"], "call-1", "tool_call", {"command": "id"},
        assignment_id=assignment["id"], owner=assignment["lease_owner"],
        epoch=assignment["epoch"],
    )
    store.record_turn(assignment, 1, "running")

    active = store.session_health(assignment["session_id"])
    assert active["event_count"] == 1
    assert active["last_event_kind"] == "tool_call"
    assert active["current_turn"] == 1
    assert active["turn_status"] == "running"
    assert active["current_turn_started_at"] is not None

    with store.db.connect() as connection:
        connection.execute(
            """UPDATE agent_session_writers SET lease_expires_at=now()-interval '1 second'
               WHERE session_id=%s""",
            (assignment["session_id"],),
        )
    assert store.session_health(assignment["session_id"])["worker_live"] is False


def test_run_session_health_is_one_query_ordered_by_quiet_time(store):
    run = running(store)
    first = ready(store, run, "health-1")
    second = ready(store, run, "health-2")
    one = store.assign(run["id"], first["id"], "amber", "coordinator")
    two = store.assign(run["id"], second["id"], "agate", "coordinator")

    with store.db.connect() as connection:
        connection.execute(
            """UPDATE agent_sessions SET created_at=now()-interval '10 minutes'
               WHERE id=%s""",
            (one["session_id"],),
        )
        connection.execute(
            """UPDATE agent_session_writers
               SET last_renewed_at=now()-interval '10 minutes'
               WHERE session_id=%s""",
            (one["session_id"],),
        )

    rows = store.run_session_health(run["id"])
    assert {row["session_id"] for row in rows} == {one["session_id"], two["session_id"]}
    assert rows[0]["session_id"] == one["session_id"]
    assert rows[0]["quiet_seconds"] > rows[1]["quiet_seconds"]
    assert rows[0]["assignment_id"] == one["id"]
    assert rows[0]["member"] == "amber"
    assert rows[1]["member"] == "agate"


def test_handoff_moves_both_fences_so_the_new_member_can_write(store):
    """The easiest thing to get wrong in P5c.

    Competition writes are fenced by the assignment lease while a handoff moves
    the writer row. Advancing only one leaves the incoming Member holding one
    fence and rejected by the other, unable to append a single event.
    """
    run = running(store)
    challenge = ready(store, run, "handoff-fences")
    original = store.assign(run["id"], challenge["id"], "amber", "coordinator")
    store.append_event(
        original["session_id"], "finding-1", "tool_result", {"evidence": "port 8080"},
        assignment_id=original["id"], owner=original["lease_owner"],
        epoch=original["epoch"],
    )

    with pytest.raises(CompetitionConflict, match="still live"):
        store.handoff_assignment(original["id"], "agate", "coordinator")

    with store.db.connect() as connection:
        connection.execute(
            """UPDATE agent_session_writers SET lease_expires_at=now()-interval '1 second'
               WHERE session_id=%s""",
            (original["session_id"],),
        )

    moved = store.handoff_assignment(original["id"], "agate", "coordinator")
    assert moved["member"] == "agate"
    assert moved["epoch"] == original["epoch"] + 1
    assert moved["session_id"] == original["session_id"]

    writer = store.agent_session_writer(moved["session_id"])
    assert writer["owner"] == moved["lease_owner"]
    assert writer["epoch"] == moved["epoch"]

    store.append_event(
        moved["session_id"], "finding-2", "tool_result", {"evidence": "took over"},
        assignment_id=moved["id"], owner=moved["lease_owner"], epoch=moved["epoch"],
    )
    [row["kind"] for row in store.events(moved["session_id"])]

def test_a_helper_join_does_not_restart_the_attempt_clock(store):
    """The attempt anchor belongs to the attempt, not to the newest seat.

    Re-stamping attempt_started_at on every assign made an already-burning
    attempt look freshly started whenever a helper joined. The timestamp no
    longer drives a park, but it must still describe the real attempt window.
    """

    run = running(store, "attempt-clock")
    challenge = ready(store, run, "attempt-clock")
    store.assign(run["id"], challenge["id"], "amber", "clock-primary")
    with store.db.connect() as connection:
        first = connection.execute(
            "SELECT attempt_started_at FROM competition_challenges WHERE id=%s",
            (challenge["id"],),
        ).fetchone()["attempt_started_at"]
    store.assign(run["id"], challenge["id"], "agate", "clock-helper", role="helper")
    with store.db.connect() as connection:
        second = connection.execute(
            "SELECT attempt_started_at FROM competition_challenges WHERE id=%s",
            (challenge["id"],),
        ).fetchone()["attempt_started_at"]
    assert first is not None
    assert second == first


def test_a_seated_retry_clears_the_stale_park_cooldown(store):
    """A challenge that came back early must be parkable when its round ends.

    The old retry_at survived the reassignment, so a challenge that was
    opened during its cooldown could fail the park check when its own soft
    deadline expired and keep holding the seat.
    """

    run = running(store, "retry-clear")
    challenge = ready(store, run, "retry-clear")
    with store.db.connect() as connection:
        connection.execute(
            "UPDATE competition_challenges SET metadata=metadata || %s WHERE id=%s",
            (Jsonb({"retry_at": "2999-01-01T00:00:00+00:00", "attempts": 1}),
             challenge["id"]),
        )
    store.assign(run["id"], challenge["id"], "amber", "retry-primary")
    with store.db.connect() as connection:
        row = connection.execute(
            "SELECT metadata, attempt_started_at FROM competition_challenges WHERE id=%s",
            (challenge["id"],),
        ).fetchone()
    assert "retry_at" not in (row["metadata"] or {})
    assert row["attempt_started_at"] is not None


def test_reassignment_reuses_the_session_and_clears_the_park_rank(store):
    """A parked challenge resumes its old session instead of starting over."""
    run = running(store, "resume-session")
    challenge = ready(store, run, "resume-1")
    first = store.assign(run["id"], challenge["id"], "amber", "owner-resume")
    store.release_challenge_assignments(run["id"], challenge["id"])
    with store.db.connect() as connection:
        connection.execute(
            """UPDATE competition_challenges
               SET metadata = metadata || %s::jsonb WHERE id=%s""",
            ('{"parked_rank": 3, "attempts": 1}', challenge["id"]),
        )
    second = store.assign(run["id"], challenge["id"], "amber", "owner-resume")
    assert second["session_id"] == first["session_id"]
    assert any(item["kind"] == "session.resumed" for item in store.run_events(run["id"]))
    with store.db.connect() as connection:
        row = connection.execute(
            "SELECT metadata FROM competition_challenges WHERE id=%s", (challenge["id"],),
        ).fetchone()
    assert int(row["metadata"]["parked_rank"]) == 0

def test_coordinator_restart_recovers_session_checkpoint_artifact_and_deadline(tmp_path: Path):
    from backend.persistence.database import Database

    db = Database().configure()
    workflow_id = "restart-workflow"
    spec: PlatformWorkflowSpec = fixture_spec()
    digest = hashlib.sha256(
        json.dumps(spec.model_dump(mode="json"), sort_keys=True).encode()
    ).hexdigest()
    with db.connect() as connection:
        connection.execute(
            """INSERT INTO workflows
               (id,source,name,spec_json,spec_digest,status,confirmed_digest,created_at,updated_at)
               VALUES (%s,'test',%s,%s,%s,'confirmed',%s,now(),now())""",
            (workflow_id, spec.name, Jsonb(spec.model_dump(mode="json")), digest, digest),
        )

    platform = FixturePlatform(
        [PlatformChallenge(external_id="restart", title="Restart", category="misc", description="fixture")],
        flags={"restart": "flag{restart}"},
    )
    ops = FixtureOps(db, {
        "id": workflow_id,
        "status": "confirmed",
        "confirmed_digest": digest,
        "spec_digest": digest,
        "spec": spec,
    })

    def make_service(owner: str):
        state = SimpleNamespace(
            db=db,
            instance_id=owner,
            artifact_root=tmp_path / owner / "artifacts",
            wp_dir=tmp_path / owner / "artifacts" / "writeups",
            config=FixtureConfig(),
            logger=FixtureLogger(),
            orchestrator=None,
        )
        state.artifact_root.mkdir(parents=True, exist_ok=True)
        state.wp_dir.mkdir(parents=True, exist_ok=True)
        service = CompetitionService(
            state,
            tick_interval=0.01,
            platform_factory=lambda _workflow_id, _spec: platform,
            ops_service=ops,
        )
        state.orchestrator = FixtureOrchestrator(service)
        return service, state

    first, _first_state = make_service("old-coordinator")
    second = None
    try:
        snapshot = first.start(workflow_id, "restart-run")
        run_id = snapshot["run"]["id"]
        first.tick()
        first.tick()
        original = first.store.assignments(run_id, active_only=True)[0]
        challenge = first.store.challenges(run_id)[0]
        deadline_before = challenge["deadline_at"]
        first.store.append_event(
            original["session_id"], "before-restart", "tool_call", {"command": "id"},
            assignment_id=original["id"], owner=original["lease_owner"], epoch=original["epoch"],
        )
        first.store.save_checkpoint(
            original, {"turn": 4, "messages": [{"role": "assistant", "content": "resume me"}]}
        )
        workspace = SharedWorkspace(db, tmp_path / "shared", min_free_bytes=0)
        workspace.write(
            challenge["id"], "notes/result.txt", b"persisted result",
            session_id=original["session_id"], assignment_id=original["id"],
            lease_owner=original["lease_owner"], lease_epoch=original["epoch"],
            expected_version=None,
        )

        with db.connect() as connection:
            connection.execute(
                "UPDATE competition_runs SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
                (run_id,),
            )
            connection.execute(
                "UPDATE competition_assignments SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
                (original["id"],),
            )

        first.shutdown()
        second, _second_state = make_service("new-coordinator")
        second.tick()
        recovered = second.store.assignments(run_id, active_only=True)[0]
        challenge_after = second.store.challenges(run_id)[0]
        assert recovered["id"] == original["id"]
        assert recovered["session_id"] == original["session_id"]
        assert recovered["lease_owner"] == "new-coordinator:competition"
        assert recovered["epoch"] == original["epoch"] + 1
        assert challenge_after["deadline_at"] == deadline_before
        assert second.store.session(original["session_id"])["checkpoint"]["turn"] == 4
        metadata, content = workspace.read(challenge["id"], "notes/result.txt")
        assert metadata["version"] == 1
        assert content == b"persisted result"
        with pytest.raises(CompetitionConflict):
            second.store.append_event(
                original["session_id"], "stale-after-restart", "tool_call", {},
                assignment_id=original["id"], owner=original["lease_owner"], epoch=original["epoch"],
            )
    finally:
        if second is not None:
            second.shutdown()
        elif first is not None:
            first.shutdown()
        db.close()
