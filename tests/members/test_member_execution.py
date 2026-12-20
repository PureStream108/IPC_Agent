"""Member execution integration: the native runtime against PostgreSQL.

Standalone Members get a durable project session; competition seats run inside
a plan task whose tightened bindings are enforced before any command reaches
the sandbox. Both surfaces share the same claim and dispatch code, so this file
covers the wiring the unit seams cannot: real sessions, real work leases, the
detached-job store and the plan guards.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.agent.jobs import AgentJobStore
from backend.agent.session import AgentSessionStore
from backend.core.config import MemberConfig
from backend.core.logging_util import IPCLogger
from backend.foundation import store as foundation_store
from backend.foundation.models import OBS_MEMBER_CLAIM, OBS_WORK_PROPOSAL
from backend.mcp.mcp_client import MCPRegistry
from backend.members.adapters import MemberAction
from backend.members.base_member import MemberDeps
from backend.members.factory import create_member
from backend.memory.memory_mcp import build_memory_mcp
from backend.memory.memory_store import MemoryStore
from backend.projects import store as project_store
from backend.sandbox.sandbox import LocalSandbox
from backend.tools.tool_registry import ToolRegistry
from tests.support.plan import planning as planning_fixture

pytestmark = pytest.mark.postgres

planning = planning_fixture


def _project(db, title="T"):
    with db.connect() as conn:
        pid = project_store.create_project(conn, title, "origin", "get flag", "web")
        work_id = foundation_store.ensure_work(conn, pid, "flag", "explore web app")
    return pid, work_id


REPLAY_SCRIPT = [
    {"action": "bash", "command": "echo recon"},
    {"action": "intent", "from": ["origin"], "description": "probe the login form"},
    {"action": "conclude", "description": "login form confirmed present"},
]


def _foundation_snapshot(db, pid):
    with db.connect() as conn:
        observations = [
            (observation.kind, observation.payload.get("text"))
            for observation in foundation_store.observations(conn, pid)
            if observation.kind in (OBS_MEMBER_CLAIM, OBS_WORK_PROPOSAL)
        ]
        work = [
            (row.id, row.status)
            for row in foundation_store.work_rows(conn, pid)
        ]
    return observations, work


def test_standalone_member_runs_the_native_runtime(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    member = create_member(
        MemberConfig(name="jade", api_format="mock"),
        d,
        script=[{"action": "done", "reason": "finished"}],
    )

    result = member.solve(pid, iid, "web", is_initial=False)

    assert result.status == "done"
    store = AgentSessionStore(db)
    session = store.active_session_for_task(f"member:{pid}:jade:{iid}")
    assert session is not None
    assert session["kind"] == "project"
    events = store.events(session["id"], after=0, limit=500)
    assert any(event["kind"] == "tool_call" for event in events)
    assert any(event["kind"] == "tool_result" for event in events)
    entries = d.logger.read_log("project", pid, None)
    events = [entry["event"] for entry in entries]
    assert "member_start" in events
    assert "member_done" in events


def test_two_identical_runs_leave_the_same_foundation_writes(deps):
    """The provider-native path must be deterministic in what it persists.

    The same scripted actions run against two projects have to project the same
    observations and finish the same work item; a divergence here means a
    side effect leaked from the previous run into the foundation ledger.
    """
    db, d, _flags = deps
    pid_first, iid_first = _project(db, "first")
    first = create_member(
        MemberConfig(name="jade", api_format="mock"), d, script=REPLAY_SCRIPT
    )
    assert first.solve(pid_first, iid_first, "web", is_initial=False).status == "concluded"

    pid_second, iid_second = _project(db, "second")
    second = create_member(
        MemberConfig(name="jade", api_format="mock"), d, script=REPLAY_SCRIPT
    )
    assert second.solve(pid_second, iid_second, "web", is_initial=False).status == "concluded"

    first_observations, first_work = _foundation_snapshot(db, pid_first)
    second_observations, second_work = _foundation_snapshot(db, pid_second)
    assert [kind for kind, _text in first_observations] == [
        kind for kind, _text in second_observations
    ]
    assert [text for _kind, text in first_observations] == [
        text for _kind, text in second_observations
    ]
    assert [status for _id, status in first_work] == ["done"]
    assert [status for _id, status in second_work] == ["done"]


def test_standalone_member_registers_its_session_for_the_mailbox(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    with db.connect() as conn:
        token = foundation_store.claim_work(
            conn, pid, iid, "jade", lease_owner="instance:test", timeout=60
        )
    assert token
    d.lease_owner = "instance:test"
    d.lease_token = token
    member = create_member(
        MemberConfig(name="jade", api_format="mock"),
        d,
        script=[{"action": "done", "reason": "registered"}],
    )

    result = member.solve(pid, iid, "web", is_initial=False)

    assert result.status == "done"
    store = AgentSessionStore(db)
    session = store.active_session_for_task(f"member:{pid}:jade:{iid}")
    assert session is not None
    with db.connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM member_message_sessions WHERE session_id=%s", (session["id"],)
        ).fetchone()


def test_adapter_without_a_turn_surface_fails_fast(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    member = create_member(MemberConfig(name="jade", api_format="mock"), d)

    class DecideOnly:
        config = SimpleNamespace(api_format="mock")

        def decide(self, context):
            return None

    member.adapter = DecideOnly()
    result = member.solve(pid, iid, "web", is_initial=False)

    assert result.status == "failed"
    assert result.retryable is False
    assert result.error_kind == "native_setup"
    with db.connect() as conn:
        work = foundation_store.work_row(conn, pid, iid)
    assert work.status == "open"
    assert work.member is None


def test_standalone_member_binds_background_jobs_to_its_project_session(deps):
    """A standalone Member gets a durable job session, not a memory-only service.

    Detached jobs are pollable across restarts only when they hang off a durable
    session row, so the first job action creates (or reuses) the project job
    session and binds the service to the Member's project and intent.
    """
    db, d, _flags = deps
    d.job_store = AgentJobStore(db)
    pid, iid = _project(db)
    member = create_member(
        MemberConfig(name="jade", api_format="mock"),
        d,
        script=[{"action": "done", "reason": "jobs"}],
    )
    member._progress_project_id = pid
    member._progress_intent_id = iid

    service = member._jobs()

    assert service is not None
    session = AgentSessionStore(db).active_session_for_task(f"jobs:{pid}:jade")
    assert session is not None
    assert service.session_id == session["id"]
    assert service.project_id == pid
    assert service.member == "jade"
    assert service.intent_id == iid

    result = member._dispatch_job(pid, iid, MemberAction(kind="job_status", args={}))
    assert result.invalid_action is False
    payload = json.loads(result.observation.removeprefix("[job_status] "))
    assert payload["ok"] is True
    assert payload["jobs"] == []


def member_for(service, seat, tmp_path, script):
    memory = MemoryStore(service.state.db).configure()
    mcps = MCPRegistry()
    mcps.register(build_memory_mcp(memory))
    sandbox = LocalSandbox("plan-member", tmp_path / "workspace")
    sandbox.start()
    deps = MemberDeps(
        db=service.state.db,
        logger=IPCLogger(tmp_path / "member-logs", enabled=True),
        sandbox=sandbox,
        mcps=mcps,
        registry=ToolRegistry().load(),
        memory=memory,
        competition_assignment=seat,
        competition_store=service.store,
        runtime=service.state.config.runtime,
    )
    return create_member(
        MemberConfig(name=seat["member"], api_format="mock"), deps, script=script
    )


def test_hard_binding_blocks_before_sandbox(planning, tmp_path):
    service, run, challenge, seat, iid = planning
    command = "echo forbidden > binding-marker.txt"
    plan = service.store.append_plan(
        run["id"],
        challenge["id"],
        source="human",
        member=seat["member"],
        ban_repeats=[command],
    )
    service._settle_plan(
        run,
        challenge,
        plan,
        {},
        {
            "steps": 1,
            "signature": plan["evidence"]["progress_sig"],
            "repeated_paths": [command],
        },
    )
    member = member_for(service, seat, tmp_path, [{"action": "done"}])
    try:
        result = asyncio.run(
            member._dispatch(
                challenge["project_id"],
                iid,
                "web",
                MemberAction(kind="bash", args={"command": command}),
                1,
                None,
                allow_intent=True,
            )
        )
        assert result.invalid_action and "禁止重复" in result.observation
        assert not (tmp_path / "workspace" / "binding-marker.txt").exists()
    finally:
        member.stop()
        member.deps.sandbox.stop()


@pytest.mark.parametrize(
    "action",
    [
        MemberAction(kind="memory", args={"query": "sql"}),
        MemberAction(kind="memory_get", args={"id": "m1"}),
        MemberAction(
            kind="tool",
            args={"server": "memory", "tool": "memory_get", "args": {"id": "m1"}},
        ),
    ],
)
def test_competition_memory_cannot_be_read_through_actions_or_mcp(
    planning, tmp_path, action
):
    service, _run, challenge, seat, iid = planning
    member = member_for(service, seat, tmp_path, [{"action": "done"}])
    try:
        result = asyncio.run(
            member._dispatch(
                challenge["project_id"], iid, "web", action, 1, None, allow_intent=True
            )
        )
        assert result.invalid_action
        assert "memory" not in member._available_mcp_names()
    finally:
        member.stop()
        member.deps.sandbox.stop()


def test_park_digest_gets_tactic_reference(planning, monkeypatch):
    service, _run, challenge, _seat, _iid = planning
    import backend.competition.services.artifacts as artifacts

    prompts = []
    service.state.config.member = SimpleNamespace(configured=True, api_format="openai")
    monkeypatch.setattr(
        service, "_recall_tactics", lambda _: [{"tactic": "independent observation"}]
    )
    monkeypatch.setattr(
        artifacts,
        "make_adapter",
        lambda *a, **k: SimpleNamespace(
            chat=lambda messages, **kw: (
                prompts.append(messages[0]["content"]) or "handoff"
            )
        ),
    )
    assert service._ask_for_park_digest(challenge, [], 1, 5) == "handoff"
    assert "independent observation" in prompts[0]