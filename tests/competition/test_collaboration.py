"""Competition/project mailbox and the shared board inbox (real PostgreSQL).

Messages are idempotent under retry, deliver in commit order, survive a
restart through the replay cursor, and board writes notify the other Member
without an explicit send. The mailbox migration round-trip is covered here too.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

from backend.agent.runtime import AgentRuntime
from backend.competition.collaboration import participants, publish_to_project
from backend.competition.service import CompetitionService
from backend.competition.store import CompetitionStore, new_id
from backend.core.config import MemberConfig, RuntimeConfig
from backend.core.logging_util import IPCLogger
from backend.core.orchestrator import Orchestrator
from backend.foundation import store as foundation_store
from backend.mcp.mcp_client import MCPRegistry
from backend.members.adapters import MemberAction
from backend.members.base_member import MemberDeps
from backend.members.factory import create_member
from backend.memory.memory_store import MemoryStore
from backend.pentest import store as board
from backend.persistence.database import Database
from backend.projects import store as project_store
from backend.sandbox.sandbox import LocalSandbox
from backend.tools.tool_registry import ToolRegistry

pytestmark = pytest.mark.postgres

class _Logger:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def read_log(self, _kind, _project_id, *, limit=160):
        del limit
        return []

    def project(self, event, _project_id, **fields):
        self.events.append((event, fields))


class _Config:
    member = None
    limits = SimpleNamespace(max_concurrent_tasks=10)

    @staticmethod
    def startup_errors():
        return []

    @staticmethod
    def available_members():
        return [SimpleNamespace(name=name) for name in ("amber", "agate", "topaz", "pearl")]


@pytest.fixture
def harness(tmp_path):
    db = Database().configure()
    with db.connect() as connection:
        connection.execute(
            """INSERT INTO workflows
               (id,source,name,spec_json,spec_digest,created_at,updated_at)
               VALUES ('wf','test','test','{}','digest',now(),now())"""
        )
    state = SimpleNamespace(
        db=db,
        instance_id="collab-coordinator",
        artifact_root=tmp_path / "artifacts",
        wp_dir=tmp_path / "artifacts" / "writeups",
        config=_Config(),
        logger=_Logger(),
        orchestrator=None,
    )
    state.artifact_root.mkdir(parents=True, exist_ok=True)
    state.wp_dir.mkdir(parents=True, exist_ok=True)
    service = CompetitionService(state, tick_interval=0.01)
    service._message_delivery_window = 0
    try:
        yield SimpleNamespace(db=db, store=service.store, service=service, state=state)
    finally:
        service.shutdown()
        db.close()


def _running_run(store: CompetitionStore):
    run = store.create_run("wf", "platform/game/team", "collab-start", {})
    run = store.transition_run(run["id"], "importing", revision=run["revision"])
    return store.transition_run(run["id"], "running", revision=run["revision"])


def _live_receiver_seat(harness, run, member="jade", external_id="c1"):
    """A ready challenge linked to a project with one live receiver seat.

    ``assign`` creates the agent_sessions row the assignment FK requires and the
    session_id that ``undelivered_messages`` joins on.
    """
    store = harness.store
    challenge = store.register_challenge(run["id"], external_id, {})
    assert store.mark_ready(challenge["id"])
    with harness.db.connect() as connection:
        project_id = project_store.create_project(
            connection, f"Challenge {external_id}", "fixture://c", "capture the flag", "pwn"
        )
    store.link_project(challenge["id"], project_id)
    assignment = store.assign(run["id"], challenge["id"], member, "owner", role="primary")
    return challenge, project_id, assignment["session_id"]


def _insert_recon(harness, run, challenge, session_id, *, text, sender="topaz", age_seconds=600):
    envelope = {
        "run_id": run["id"],
        "challenge_id": challenge["id"],
        "message_type": "recon",
        "sender_member_id": sender,
        "receiver_member_id": "jade",
        "receiver_session_id": session_id,
        "payload": {"kind": "confirmed_fact", "description": text, "source_member": sender},
    }
    with harness.db.connect() as connection:
        row = connection.execute(
            """INSERT INTO competition_messages
               (run_id,challenge_id,request_id,envelope,status,created_at)
               VALUES (%s,%s,%s,%s,'queued',now()-make_interval(secs => %s))
               RETURNING sequence""",
            (run["id"], challenge["id"], new_id(), Jsonb(envelope), age_seconds),
        ).fetchone()
    return int(row["sequence"])


def _events(store, run_id, kind):
    return [e for e in store.run_events(run_id) if e["kind"] == kind]


def _recon_observations(harness, project_id):
    with harness.db.connect() as connection:
        return [
            str((observation.payload or {}).get("content") or "")
            for observation in foundation_store.observations(connection, project_id)
            if observation.kind == "recon"
        ]


def test_undelivered_recon_degrades_to_an_observation_and_emits_event(harness):
    run = _running_run(harness.store)
    challenge, project_id, session_id = _live_receiver_seat(harness, run)
    text = "Exploit developed and verified locally; blocked on the dynamic instance."
    _insert_recon(harness, run, challenge, session_id, text=text)

    harness.service._check_message_delivery(run)

    undelivered = _events(harness.store, run["id"], "competition.message_undelivered")
    assert len(undelivered) == 1
    assert undelivered[0]["payload"]["session_id"] == session_id

    observations = _recon_observations(harness, project_id)
    assert any("blocked on the dynamic instance" in item for item in observations)


def test_undelivered_injection_is_idempotent_across_ticks(harness):
    run = _running_run(harness.store)
    challenge, project_id, session_id = _live_receiver_seat(harness, run)
    _insert_recon(
        harness, run, challenge, session_id,
        text="one durable finding",
    )

    harness.service._check_message_delivery(run)
    harness.service._check_message_delivery(run)
    harness.service._check_message_delivery(run)

    assert len(_events(harness.store, run["id"], "competition.message_undelivered")) == 1
    observations = _recon_observations(harness, project_id)
    assert sum("one durable finding" in item for item in observations) == 1


def test_fresh_recon_within_window_is_not_flagged(harness):
    run = _running_run(harness.store)
    challenge, project_id, session_id = _live_receiver_seat(harness, run)
    harness.service._message_delivery_window = 300
    _insert_recon(
        harness, run, challenge, session_id,
        text="too fresh to strand",
        age_seconds=5,
    )

    harness.service._check_message_delivery(run)

    assert _events(harness.store, run["id"], "competition.message_undelivered") == []
    assert _recon_observations(harness, project_id) == []


def test_recon_for_released_seat_is_not_flagged(harness):
    run = _running_run(harness.store)
    challenge, project_id, session_id = _live_receiver_seat(harness, run)
    with harness.db.connect() as connection:
        connection.execute(
            "UPDATE competition_assignments SET released_at=now() WHERE session_id=%s",
            (session_id,),
        )
    _insert_recon(
        harness, run, challenge, session_id,
        text="stale direction",
    )

    harness.service._check_message_delivery(run)

    assert _events(harness.store, run["id"], "competition.message_undelivered") == []
    assert _recon_observations(harness, project_id) == []


def test_cursor_advance_reports_message_consumed(harness):
    run = _running_run(harness.store)
    challenge, _project_id, session_id = _live_receiver_seat(harness, run)
    sequence = _insert_recon(
        harness, run, challenge, session_id,
        text="eventually consumed",
    )

    harness.service._check_message_delivery(run)
    assert len(_events(harness.store, run["id"], "competition.message_undelivered")) == 1
    assert _events(harness.store, run["id"], "competition.message_consumed") == []

    harness.store.advance_message_cursor(session_id, sequence)

    harness.service._check_message_delivery(run)
    consumed = _events(harness.store, run["id"], "competition.message_consumed")
    assert len(consumed) == 1
    assert consumed[0]["payload"]["cursor"] == sequence

@pytest.fixture
def env(tmp_path):
    db = Database().configure()
    with db.connect() as conn:
        pid = project_store.create_project(
            conn, "Assessment", "Authorized scope", "Verify objectives", "pentest"
        )
        conn.execute("UPDATE projects SET status='running' WHERE id=%s", (pid,))
    members, runners = {}, {}
    coordinator = object.__new__(Orchestrator)
    coordinator.state = SimpleNamespace(
        db=db, logger=IPCLogger(tmp_path / "logs", enabled=True)
    )
    for index, name in enumerate(("amber", "jade")):
        with db.connect() as conn:
            work_id = foundation_store.ensure_work(
                conn, pid, f"work:{index}", f"Explore {name}"
            )
        sandbox = LocalSandbox(name, tmp_path / name)
        sandbox.start()
        deps = MemberDeps(
            db=db,
            logger=coordinator.state.logger,
            sandbox=sandbox,
            mcps=MCPRegistry(),
            registry=ToolRegistry().load(),
            memory=MemoryStore(db),
            runtime=RuntimeConfig(collaboration_context_budget_chars=2048),
            on_message=coordinator._send_member_message,
        )
        member = create_member(MemberConfig(name=name, api_format="mock"), deps)
        member._restore_progress(pid, work_id)
        assert member._claim(pid, work_id)
        writer = member._make_standalone_writer(pid, work_id)
        runner = AgentRuntime(writer, None, None, system="test", tools=[])
        members[name], runners[name] = member, runner
        while member._drain_before_turn(runner, pid):
            pass  # Consume initial board snapshots before exercising incremental delivery.
    yield db, pid, members, runners, coordinator
    for member in members.values():
        member.stop()
        member.deps.sandbox.stop()
    db.close()


def drain(member, runner, pid):
    result = []
    for _ in range(200):
        batch = member._drain_before_turn(runner, pid)
        if not batch:
            break
        assert sum(len(x["content"]) for x in batch) <= 2048
        result.extend(batch)
    return result


def test_standalone_roundtrip_reply_and_idempotent_retry(env):
    db, pid, members, runners, coordinator = env
    payload = {
        "kind": "member_message",
        "content": "请检查共享产物版本",
        "_sender_session_id": members["amber"]._standalone_session_id,
    }
    receipt = coordinator._send_member_message(pid, "amber", "jade", payload)
    assert coordinator._send_member_message(pid, "amber", "jade", payload) == receipt
    messages = drain(members["jade"], runners["jade"], pid)
    assert len(messages) == 1 and "共享产物版本" in messages[0]["content"]
    request = receipt["receipts"][0]["request_id"]
    reply = coordinator._send_member_message(
        pid,
        "jade",
        "amber",
        {"kind": "member_message", "content": "已验证", "reply_to": request},
    )
    assert reply["published"]
    assert request in drain(members["amber"], runners["amber"], pid)[0]["content"]
    assert drain(members["jade"], runners["jade"], pid) == []
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM competition_assignments"
            ).fetchone()["n"]
            == 0
        )
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM competition_messages WHERE project_id=%s AND envelope->'payload'->>'kind'='member_message'",
                (pid,),
            ).fetchone()["n"]
            == 2
        )


def test_send_message_tool_retries_once_but_distinct_calls_may_repeat_text(env):
    import asyncio

    db, pid, members, runners, coordinator = env
    member = members["amber"]
    with db.connect() as conn:
        intent_id = conn.execute(
            "SELECT id FROM foundation_work WHERE project_id=%s AND member='amber'", (pid,)
        ).fetchone()["id"]
    action = MemberAction(
        kind="message", args={"receiver": "jade", "content": "核对产物"}
    )

    async def send(step):
        return await member._dispatch(
            pid, intent_id, "pentest", action, step, None, allow_intent=True
        )

    first = asyncio.run(send(1))
    assert asyncio.run(send(1)).observation == first.observation
    assert asyncio.run(send(2)).observation != first.observation
    assert len(drain(members["jade"], runners["jade"], pid)) == 2


def test_member_board_write_excludes_author_but_review_notifies_original_reporter(env):
    db, pid, members, runners, coordinator = env
    actors = {}
    with db.connect() as conn:
        for name, member in members.items():
            iid = conn.execute(
                "SELECT id FROM foundation_work WHERE project_id=%s AND member=%s", (pid, name)
            ).fetchone()["id"]
            actors[name] = {
                "member": name,
                "intent_id": iid,
                "lease_owner": member.deps.lease_owner,
                "lease_token": member.deps.lease_token,
                "session_id": member._standalone_session_id,
            }
        asset = board.apply(
            conn,
            pid,
            "register_asset",
            {"kind": "domain", "value": "application.example.test"},
            actor=actors["amber"],
        )
        proof = board.apply(
            conn,
            pid,
            "record_evidence",
            {"path": "proof.txt", "summary": "Proof"},
            actor=actors["amber"],
            read_artifact=lambda _: b"proof",
        )
        finding = board.apply(
            conn,
            pid,
            "report_finding",
            {
                "asset_id": asset["id"],
                "title": "Review me",
                "vulnerability": "access control",
                "description": "Candidate",
                "reproduction": "Repeat request",
                "evidence_ids": [proof["id"]],
            },
            actor=actors["amber"],
        )
    assert drain(members["amber"], runners["amber"], pid) == []
    assert finding["id"] in str(drain(members["jade"], runners["jade"], pid))
    with db.connect() as conn:
        board.apply(
            conn,
            pid,
            "verify_finding",
            {
                "finding_id": finding["id"],
                "outcome": "confirmed",
                "evidence_ids": [proof["id"]],
                "note": "Independent reproduction",
            },
            actor=actors["jade"],
        )
    review_messages = str(drain(members["amber"], runners["amber"], pid))
    assert (
        "confirmed" in review_messages and "Independent reproduction" in review_messages
    )
    assert drain(members["jade"], runners["jade"], pid) == []


def test_expired_sender_receiver_cross_project_and_stale_generation_are_rejected(env):
    db, pid, members, runners, coordinator = env
    with pytest.raises(ValueError, match="recipient"):
        coordinator._send_member_message(
            pid, "amber", "obsidian", {"content": "missing"}
        )
    with pytest.raises(ValueError, match="sender"):
        coordinator._send_member_message(
            pid, "amber", "jade", {"content": "old", "_sender_session_id": "stale"}
        )
    with db.connect() as conn:
        other = project_store.create_project(conn, "Other", "Scope", "Goal", "pentest")
    with pytest.raises(ValueError, match="sender"):
        coordinator._send_member_message(
            other, "amber", "jade", {"content": "cross project"}
        )
    with db.connect() as conn:
        conn.execute(
            "UPDATE agent_session_writers SET epoch=epoch+1 WHERE session_id=%s",
            (members["amber"]._standalone_session_id,),
        )
    with pytest.raises(ValueError, match="sender"):
        coordinator._send_member_message(
            pid, "amber", "jade", {"content": "expired generation"}
        )
    with db.connect() as conn:
        conn.execute(
            "UPDATE foundation_work SET lease_expires_at=now()-interval '1 second' WHERE project_id=%s AND member='jade'",
            (pid,),
        )
        assert participants(conn, pid) == []


def test_board_api_style_writes_are_atomic_replayed_and_revisioned(env):
    db, pid, members, runners, coordinator = env
    with db.connect() as conn:
        asset = board.apply(
            conn,
            pid,
            "register_asset",
            {"kind": "app", "value": "https://application.example.test"},
        )
        proof = board.apply(
            conn,
            pid,
            "record_evidence",
            {"path": "proof.txt", "summary": "HTTP response verified"},
            read_artifact=lambda _: b"proof",
        )
        finding = board.apply(
            conn,
            pid,
            "report_finding",
            {
                "asset_id": asset["id"],
                "title": "权限边界需要复核",
                "vulnerability": "access control",
                "description": "candidate",
                "reproduction": "verify same request",
                "evidence_ids": [proof["id"]],
            },
        )
        updated = board.apply(
            conn,
            pid,
            "verify_finding",
            {
                "finding_id": finding["id"],
                "outcome": "confirmed",
                "evidence_ids": [proof["id"]],
                "note": "Independently reproduced",
            },
        )
    # No notifier, coordinator tick, send_message or publish_fact is needed.
    messages = drain(members["jade"], runners["jade"], pid)
    text = "\n".join(m["content"] for m in messages)
    for expected in (
        asset["id"],
        "application.example.test",
        proof["id"],
        finding["id"],
        '"revision": 2',
        "confirmed",
    ):
        assert expected in text
    assert updated["revision"] == 2
    assert drain(members["jade"], runners["jade"], pid) == []
    with pytest.raises(RuntimeError):
        with db.connect() as conn:
            board.apply(conn, pid, "add_goal", {"description": "rolled back"})
            raise RuntimeError("rollback both board and mail")
    assert drain(members["jade"], runners["jade"], pid) == []


def test_large_mail_budget_retains_suffix_and_restart_replays_without_duplicate_context(
    env,
):
    db, pid, members, runners, coordinator = env
    member, runner = members["jade"], runners["jade"]
    body = "begin-" + ("x" * 8500) + "-last-byte"
    with db.connect() as conn:
        publish_to_project(
            conn,
            pid,
            {"kind": "member_message", "content": body},
            event_id="large",
            source="amber",
            receiver="jade",
        )
    first = member._drain_before_turn(runner, pid)
    assert first and sum(len(x["content"]) for x in first) <= 2048
    mailbox = CompetitionStore(db)
    assert mailbox.replay_messages(member._standalone_session_id)
    member._recon_subscriber.close()
    member._recon_subscriber = None
    remaining = drain(member, runner, pid)
    assert "-last-byte" in remaining[-1]["content"]
    assert not mailbox.replay_messages(member._standalone_session_id)
    with db.connect() as conn:
        keys = conn.execute(
            "SELECT event_key FROM agent_events WHERE session_id=%s AND event_key LIKE 'recon:%%'",
            (member._standalone_session_id,),
        ).fetchall()
        assert len(keys) == len({r["event_key"] for r in keys})


def test_transcript_failure_never_advances_cursor(env, monkeypatch):
    db, pid, members, runners, coordinator = env
    member, runner = members["jade"], runners["jade"]
    coordinator._send_member_message(
        pid, "amber", "jade", {"kind": "member_message", "content": "must survive"}
    )
    original = runner.record_provider_message
    monkeypatch.setattr(
        runner,
        "record_provider_message",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk failure")),
    )
    with pytest.raises(RuntimeError, match="disk failure"):
        member._drain_before_turn(runner, pid)
    assert CompetitionStore(db).replay_messages(member._standalone_session_id)
    monkeypatch.setattr(runner, "record_provider_message", original)
    assert "must survive" in drain(member, runner, pid)[0]["content"]


def test_concurrent_senders_preserve_receiver_commit_order(env):
    db, pid, members, runners, coordinator = env

    def send(index):
        with db.connect() as conn:
            return publish_to_project(
                conn,
                pid,
                {"kind": "member_message", "content": str(index)},
                source="amber",
                receiver="jade",
                event_id=f"parallel-{index}",
            )[0]["sequence"]

    with ThreadPoolExecutor(max_workers=3) as pool:
        sequences = list(pool.map(send, range(9)))
    rows = CompetitionStore(db).replay_messages(members["jade"]._standalone_session_id)
    assert [r["sequence"] for r in rows] == sorted(sequences)
    assert len(drain(members["jade"], runners["jade"], pid)) == 9


def test_mailbox_migration_can_roundtrip_without_erasing_legacy_data(monkeypatch):
    from alembic import command
    from psycopg import connect

    from tests.support.postgres import drop_database, fresh_database

    target, maintenance, database_name, config = fresh_database(
        monkeypatch, "ipc_mailbox_migration"
    )
    try:
        command.upgrade(config, "20261114_0020")
        with connect(target) as conn:
            conn.execute(
                "INSERT INTO workflows(id,source,name,spec_json,spec_digest,created_at,updated_at) VALUES('keep','test','Keep','{}','digest',now(),now())"
            )
        command.upgrade(config, "head")
        command.downgrade(config, "20261114_0020")
        command.upgrade(config, "head")
        with connect(target) as conn:
            assert (
                conn.execute("SELECT name FROM workflows WHERE id='keep'").fetchone()[0]
                == "Keep"
            )
            assert (
                conn.execute("SELECT count(*) FROM competition_runs").fetchone()[0] == 0
            )
            assert (
                conn.execute("SELECT count(*) FROM member_message_sessions").fetchone()[
                    0
                ]
                == 0
            )
    finally:
        drop_database(maintenance, database_name)


def test_competition_pentest_uses_the_same_board_inbox_and_ack(tmp_path):
    from backend.competition.fixture import FixturePlatform
    from backend.competition.runtime import SessionRunner
    from backend.platform.mapping import PlatformChallenge
    from tests.support.competition import new_fixture_service

    platform = FixturePlatform(
        [
            PlatformChallenge(
                external_id="assessment",
                title="Assessment",
                category="pentest",
                description="Assess",
            )
        ]
    )
    db, service, _state, _ops, workflow_id = new_fixture_service(
        tmp_path, platform, "shared-board"
    )
    try:
        run = service.start(workflow_id, "shared-board")["run"]["id"]
        service.tick()
        challenge = service.store.challenges(run)[0]
        seat = service.store.assignments(run, active_only=True)[0]
        pid = challenge["project_id"]
        with db.connect() as conn:
            conn.execute("UPDATE projects SET category='pentest' WHERE id=%s", (pid,))
            board.initialize(conn, pid, "Verify objective", "Authorized scope")
            asset = board.apply(
                conn,
                pid,
                "register_asset",
                {"kind": "domain", "value": "application.example.test"},
            )
        rows = service.store.replay_messages(seat["session_id"])
        event = next(
            r for r in rows if r["envelope"]["payload"].get("record_id") == asset["id"]
        )
        assert event["envelope"]["run_id"] == run
        sandbox = LocalSandbox("competition", tmp_path / "competition-work")
        sandbox.start()
        member = create_member(
            MemberConfig(name=seat["member"], api_format="mock"),
            MemberDeps(
                db=db,
                logger=IPCLogger(tmp_path / "logs"),
                sandbox=sandbox,
                mcps=MCPRegistry(),
                registry=ToolRegistry().load(),
                memory=MemoryStore(db),
                competition_store=service.store,
                competition_assignment=seat,
                competition_recon_replay=service.store.replay_messages,
                competition_recon_advance=service.store.advance_message_cursor,
                runtime=RuntimeConfig(collaboration_context_budget_chars=2048),
            ),
        )
        member._restore_progress(pid, "test")
        runner = SessionRunner(
            service.store, None, None, assignment=seat, system="test", tools=[]
        )
        messages = drain(member, runner, pid)
        assert any(
            "application.example.test" in m["content"] and "[board]" in m["content"]
            for m in messages
        )
        assert not service.store.replay_messages(seat["session_id"])
        member.stop()
        sandbox.stop()
    finally:
        service.shutdown()
        db.close()
