"""End-to-end behaviour of one Member round against a real database.

Each test starts from the shared ``deps`` fixture (migrated schema, durable
project database, started local sandbox) and drives the real
``BaseMember.solve`` with a scripted MockAdapter, so the assertions cover the
whole pipe: leases and work rows, the provider-native turn loop, the foundation
ledger, command policy and progress checkpoints.
"""

from __future__ import annotations

import pytest

from backend.core.config import LLMConfig, MemberConfig, RuntimeConfig
from backend.foundation import store as foundation_store
from backend.foundation.models import (
    OBS_MEMBER_CLAIM,
    OBS_OPERATOR_HINT,
    OBS_WORK_PROPOSAL,
    SOURCE_OPERATOR,
)
from backend.members.factory import create_member
from backend.members.mock_adapter import MockAdapter
from backend.projects import store as project_store
from backend.sandbox.sandbox import ExecResult, LocalSandbox

pytestmark = pytest.mark.postgres


def _project(db):
    with db.connect() as conn:
        pid = project_store.create_project(conn, "T", "origin", "get flag", "web")
        work_id = foundation_store.ensure_work(conn, pid, "flag", "explore web app")
    return pid, work_id


def test_initial_member_solves_to_flag(deps):
    db, d, flags = deps
    pid, iid = _project(db)
    cfg = MemberConfig(name="aventurine", api_format="mock")
    script = [
        {"action": "bash", "command": "echo recon on web challenge"},
        {"action": "memory", "query": "web explore web app"},
        {"action": "flag", "flag": "flag{test}",
         "description": "Captured flag via 'explore web app'."},
    ]
    member = create_member(cfg, d, script=script)
    result = member.solve(pid, iid, "web", is_initial=True)
    assert result.status == "flag"
    assert result.flag == "flag{test}"
    assert result.fact_id is None
    assert flags == [pid]
    with db.connect() as conn:
        detail = project_store.project_detail(conn, pid)
        work = foundation_store.work_row(conn, pid, iid)
        accepted = [
            observation
            for observation in foundation_store.observations(conn, pid)
            if observation.kind == "flag_accepted"
        ]
    assert detail.project.status == "solved"
    assert detail.project.flag == "flag{test}"
    assert work.status == "done"
    assert work.member == "aventurine"
    assert work.lease_owner is None
    assert work.lease_token is None
    assert accepted


def test_member_interrupt_after_model_call_prevents_returned_action(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    member = create_member(MemberConfig(name="aventurine", api_format="mock"), d)

    class InterruptingAdapter(MockAdapter):
        def turn(self, *args, **kwargs):
            member.stop()
            return super().turn(*args, **kwargs)

    member.adapter = InterruptingAdapter(
        LLMConfig(api_format="mock"),
        name="aventurine",
        script=[{"action": "bash", "command": "printf unsafe > should-not-exist"}],
    )
    result = member.solve(pid, iid, "web", is_initial=True)

    assert result.status == "stopped"
    assert not (d.sandbox.workspace / "should-not-exist").exists()


def test_member_restores_observations_after_failed_model_call(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    first = create_member(MemberConfig(name="aventurine", api_format="mock"), d)

    class FailingAfterEvidence(MockAdapter):
        calls = 0

        def turn(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return super().turn(*args, **kwargs)
            raise RuntimeError("temporary gateway failure")

    first.adapter = FailingAfterEvidence(
        LLMConfig(api_format="mock"),
        name="aventurine",
        script=[{"action": "bash", "command": "echo checkpoint-evidence"}],
    )
    assert first.solve(pid, iid, "web", is_initial=True).status == "failed"

    captured = {}
    second = create_member(MemberConfig(name="aventurine", api_format="mock"), d)

    class CaptureContext(MockAdapter):
        def turn(self, messages, *args, **kwargs):
            captured["messages"] = messages
            return super().turn(messages, *args, **kwargs)

    second.adapter = CaptureContext(LLMConfig(api_format="mock"), name="aventurine")
    assert second.solve(pid, iid, "web", is_initial=False).status == "done"
    transcript = "\n".join(
        str(message.get("content") or "")
        for message in captured["messages"]
        if isinstance(message, dict)
    )
    assert "checkpoint-evidence" in transcript
    entries = d.logger.read_log("project", pid, None)
    assert any(entry["event"] == "member_progress_restored" for entry in entries)


def test_followup_member_concludes(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    cfg = MemberConfig(name="pearl", api_format="mock")
    script = [
        {"action": "bash", "command": "echo recon on web challenge"},
        {"action": "memory", "query": "web explore web app"},
        {"action": "conclude",
         "description": "Confirmed result while exploring 'explore web app' (web)."},
    ]
    member = create_member(cfg, d, script=script)
    result = member.solve(pid, iid, "web", is_initial=False)
    assert result.status == "concluded"
    assert result.fact_id is None
    with db.connect() as conn:
        work = foundation_store.work_row(conn, pid, iid)
        claims = [
            observation
            for observation in foundation_store.observations(conn, pid)
            if observation.kind == OBS_MEMBER_CLAIM
        ]
    assert work.status == "done"
    assert work.lease_owner is None
    assert work.lease_token is None
    assert claims and claims[-1].payload["work"] == iid


def test_member_work_claimed_by_another_live_worker_stalls(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    with db.connect() as conn:
        assert foundation_store.claim_work(
            conn, pid, iid, "pearl", lease_owner="instance:other", timeout=60
        )
    member = create_member(MemberConfig(name="jade", api_format="mock"), d)

    result = member.solve(pid, iid, "web", is_initial=True)

    assert result.status == "stalled"
    assert result.error == "intent lease unavailable"
    entries = d.logger.read_log("project", pid, None)
    assert any(
        entry["event"] == "intent_claim_lost" and entry["intent"] == iid
        for entry in entries
    )
    with db.connect() as conn:
        work = foundation_store.work_row(conn, pid, iid)
        claims = [
            observation
            for observation in foundation_store.observations(conn, pid)
            if observation.kind == OBS_MEMBER_CLAIM
        ]
    assert work.status == "claimed"
    assert work.member == "pearl"
    assert claims == []


def test_member_dispatch_validation_error_is_non_retryable(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    member = create_member(
        MemberConfig(name="jade", api_format="mock"),
        d,
        script=[{"action": "bash", "command": "echo validation probe"}],
    )

    async def invalid_dispatch(*_args, **_kwargs):
        raise ValueError("project is already solved")

    member._dispatch = invalid_dispatch
    result = member.solve(pid, iid, "web", is_initial=False)

    assert result.status == "stalled"
    assert result.retryable is False
    assert result.error_kind == "terminal_validation"
    assert "already solved" in (result.error or "")
    entries = d.logger.read_log("project", pid, None)
    assert any(
        entry["event"] == "member_validation_error"
        and entry["error_kind"] == "terminal_validation"
        and entry["retryable"] is False
        for entry in entries
    )
    with db.connect() as conn:
        work = foundation_store.work_row(conn, pid, iid)
    assert work.status == "open"
    assert work.member is None


def test_scripted_member_tool_and_done(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    script = [
        {"action": "tool", "server": "tools", "tool": "get_tool", "args": {"name": "playwright-cli"}},
        {"action": "memory", "query": "web ssti"},
        {"action": "done", "reason": "stop"},
    ]
    cfg = MemberConfig(name="jade", api_format="mock")
    member = create_member(cfg, d, script=script)
    result = member.solve(pid, iid, "web", is_initial=False)
    assert result.status == "done"
    assert any("mcp:tools.get_tool" in o and "playwright-cli" in o for o in member.observations)


def test_member_observes_shared_webui_proxy(deps, tmp_path):
    db, d, _flags = deps

    class WebUISandbox(LocalSandbox):
        def exec(self, command: str, timeout: int = 60) -> ExecResult:
            return ExecResult(0, "Running on http://127.0.0.1:7860", "")

        def expose_webui(self, project_id: str, member: str, port: int) -> str:
            assert project_id == "proj_001"
            assert member == "jade"
            assert port == 7860
            return "http://127.0.0.1:41001"

    sandbox = WebUISandbox("test", tmp_path / "webui")
    sandbox.start()
    d.sandbox = sandbox
    try:
        pid, iid = _project(db)
        script = [
            {"action": "bash", "command": "python3 -m http.server 7860"},
            {"action": "done", "reason": "stop"},
        ]
        member = create_member(
            MemberConfig(name="jade", api_format="mock"), d, script=script
        )

        result = member.solve(pid, iid, "web", is_initial=False)
    finally:
        sandbox.stop()

    assert result.status == "done"
    assert any(
        "URL: http://127.0.0.1:41001/" in o and "playwright-cli" in o
        for o in member.observations
    )


def test_member_wrap_up_records_a_result_before_exhaustion(deps):
    db, d, _flags = deps
    d.runtime = RuntimeConfig(max_turns=2, member_settle_turns=2)
    pid, iid = _project(db)
    script = [
        {"action": "bash", "command": "echo one"},
        {"action": "bash", "command": "echo two"},
        {"action": "conclude", "description": "wrapped up with the evidence at hand"},
    ]
    member = create_member(MemberConfig(name="jade", api_format="mock"), d, script=script)

    result = member.solve(pid, iid, "web", is_initial=False)

    assert result.status == "concluded"
    assert result.fact_id is None
    with db.connect() as conn:
        work = foundation_store.work_row(conn, pid, iid)
        claims = [
            observation
            for observation in foundation_store.observations(conn, pid)
            if observation.kind == OBS_MEMBER_CLAIM
        ]
    assert work.status == "done"
    assert claims and claims[-1].payload["work"] == iid


def test_member_budget_exhaustion_reports_exhausted_not_stalled(deps):
    db, d, _flags = deps
    d.runtime = RuntimeConfig(max_turns=2, member_settle_turns=2)
    pid, iid = _project(db)
    script = [{"action": "bash", "command": f"echo {index}"} for index in range(10)]
    member = create_member(MemberConfig(name="jade", api_format="mock"), d, script=script)

    result = member.solve(pid, iid, "web", is_initial=False)

    assert result.status == "exhausted"
    assert result.error_kind == "turn_budget"
    assert result.steps == 2, "wrap-up turns record results; they do not run actions"

    entries = d.logger.read_log("project", pid, None)
    assert any(entry["event"] == "member_task_exhausted" for entry in entries)


def test_member_stalls_after_repeated_invalid_bash(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    script = [
        {"action": "bash", "thought": "forgot command"},
        {"action": "bash", "thought": "forgot command again"},
    ]
    cfg = MemberConfig(name="jade", api_format="mock")
    member = create_member(cfg, d, script=script)
    result = member.solve(pid, iid, "web", is_initial=False)
    assert result.status == "stalled"
    assert result.steps == 2


def test_member_stalls_after_repeated_unavailable_cli_tool(deps, tmp_path):
    class MissingRgSandbox(LocalSandbox):
        def exec(self, command: str, timeout: int = 60) -> ExecResult:
            if command.strip().startswith("rg "):
                return ExecResult(127, "", "bash: line 1: rg: command not found")
            return super().exec(command, timeout=timeout)

    db, d, _flags = deps
    sandbox = MissingRgSandbox("missing-rg", tmp_path / "missing-rg")
    sandbox.start()
    d.sandbox = sandbox
    pid, iid = _project(db)
    script = [
        {"action": "bash", "command": "rg flag ."},
        {"action": "bash", "command": "rg secret ."},
    ]
    member = create_member(MemberConfig(name="jade", api_format="mock"), d, script=script)

    try:
        result = member.solve(pid, iid, "web", is_initial=False)
    finally:
        sandbox.stop()

    assert result.status == "stalled"
    assert result.steps == 2
    entries = d.logger.read_log("project", pid, None)
    assert sum(1 for entry in entries if entry["event"] == "sandbox_tool_unavailable") == 2


def test_member_bash_cannot_reach_host_paths(deps, tmp_path):
    """A solver that reaches for the host is refused before the command runs.

    The scripted commands are the shapes seen in real runs: reading an exported
    writeup from the deployment tree, calling a host interpreter, and catting a
    host path. Each one must be stopped by the policy layer, must not reach the
    sandbox, and must come back with the structured DENIED_POLICY result so the
    model can rewrite the command instead of retrying it.
    """

    class RecordingSandbox(LocalSandbox):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.commands: list[str] = []

        def exec(self, command: str, timeout: int = 60) -> ExecResult:
            self.commands.append(command)
            return super().exec(command, timeout=timeout)

    db, d, _flags = deps
    sandbox = RecordingSandbox("host-escape", tmp_path / "host-escape")
    sandbox.start()
    d.sandbox = sandbox
    pid, iid = _project(db)
    writeup = (
        "python3 -c \"p='D:/Desktop/Codex/IPC_CTFAgent/.qa-artifacts/run/artifacts/"
        "projects/proj_104/sandbox/shared/ISCTF2025-WriteUp.pdf'\""
    )
    host_python = "cd /workspace/shared && /d/Language/Python314/python solve.py"
    script = [
        {"action": "bash", "command": writeup},
        {"action": "bash", "command": host_python},
    ]
    member = create_member(MemberConfig(name="jade", api_format="mock"), d, script=script)

    try:
        result = member.solve(pid, iid, "web", is_initial=False)
    finally:
        sandbox.stop()

    assert result.status == "stalled"
    assert writeup not in sandbox.commands
    assert host_python not in sandbox.commands
    entries = d.logger.read_log("project", pid, None)
    blocked = [e for e in entries if e["event"] == "host_path_command_blocked"]
    assert len(blocked) == 2
    joined = "\n".join(member.observations)
    assert '"error_code": "DENIED_POLICY"' in joined
    assert "no command was executed" in joined
    assert "command blocked" in joined


def test_member_installs_a_missing_library_into_its_container(deps, tmp_path):
    """A missing library is fixed by installing it, not by using a host tool."""

    class InstallSandbox(LocalSandbox):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.commands: list[str] = []

        def exec(self, command: str, timeout: int = 60) -> ExecResult:
            self.commands.append(command)
            if "pip install" in command:
                return ExecResult(0, "Successfully installed pymupdf-1.24.0", "")
            return super().exec(command, timeout=timeout)

    db, d, _flags = deps
    sandbox = InstallSandbox("installer", tmp_path / "installer")
    sandbox.start()
    d.sandbox = sandbox
    pid, iid = _project(db)
    script = [
        {"action": "install", "manager": "pip", "packages": ["pymupdf"]},
        {"action": "conclude", "description": "pymupdf is available in the container"},
    ]
    member = create_member(MemberConfig(name="jade", api_format="mock"), d, script=script)

    try:
        result = member.solve(pid, iid, "misc", is_initial=False)
    finally:
        sandbox.stop()

    assert result.status == "concluded"
    assert any(
        c.startswith("python3 -m pip install --no-cache-dir") and "pymupdf" in c
        for c in sandbox.commands
    )
    entries = d.logger.read_log("tool", pid, None)
    installs = [e for e in entries if e["event"] == "install"]
    assert len(installs) == 1
    assert installs[0]["manager"] == "pip"
    assert installs[0]["exit_code"] == 0


def test_member_install_rejects_an_unsupported_manager(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    script = [
        {"action": "install", "manager": "curl | sh", "packages": ["x"]},
        {"action": "install", "manager": "pip", "packages": []},
    ]
    member = create_member(MemberConfig(name="jade", api_format="mock"), d, script=script)

    result = member.solve(pid, iid, "misc", is_initial=False)

    assert result.status == "stalled"
    entries = d.logger.read_log("project", pid, None)
    assert sum(1 for e in entries if e["event"] == "invalid_install_action") == 2


def test_scripted_member_category_tools_mcp(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    script = [
        {"action": "tool", "server": "tools", "tool": "get_tool", "args": {"name": "sqlmap"}},
        {"action": "done", "reason": "checked tools"},
    ]
    cfg = MemberConfig(name="jade", api_format="mock")
    member = create_member(cfg, d, script=script)
    result = member.solve(pid, iid, "web", is_initial=False)

    assert result.status == "done"
    assert any("mcp:tools.get_tool" in o and "sqlmap" in o for o in member.observations)
    assert any("[tool_search:auto:" in o for o in member.observations)
    tool_entries = d.logger.read_log("tool", pid, None)
    assert any(entry["event"] == "tool_search" and entry.get("automatic") for entry in tool_entries)
    with db.connect() as conn:
        foundation_store.record(
            conn,
            pid,
            kind=OBS_OPERATOR_HINT,
            source_kind=SOURCE_OPERATOR,
            source_ref="human",
            payload={
                "content": "check /flag before deeper recon",
                "creator": "human",
            },
        )
    context = member._build_context(pid, iid, "web", 1, False, False)
    assert context["public_mcps"] == []
    assert "zap" not in context["public_mcps"]
    assert "zap" not in {tool["name"] for tool in context["exposed_tools"]}
    assert "python" in context["available_languages"]
    assert context["foundation"]["hints"][0]["content"] == "check /flag before deeper recon"
    assert "member_tool_inventory" in context
    assert "rg/ripgrep" in context["member_tool_inventory"]
    assert "playwright-cli" in context["member_tool_inventory"]
    seeded_inventory = d.sandbox.read_file("tools.txt") or ""
    assert "playwright-cli" in seeded_inventory
    assert "TyphonBreaker" not in seeded_inventory
    assert "Runtime tool availability" in seeded_inventory
    assert context["member_tool_inventory_source"]["workspace_path"] == "tools.txt"
    assert context["member_tool_inventory_source"]["docker_path"] == "/tools.txt"
    assert "runtime_cli_tools" in context
    assert context["attachment_true"] is False
    assert context["attachments"] == []


def _work_proposals(db, pid):
    with db.connect() as conn:
        return [
            observation
            for observation in foundation_store.observations(conn, pid)
            if observation.kind == OBS_WORK_PROPOSAL
        ]


def test_member_work_proposals_do_not_open_work(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    script = [
        {"action": "intent", "description": "Explore web app!!"},
        {"action": "intent", "description": "Explore web app!!"},
    ]
    cfg = MemberConfig(name="jade", api_format="mock")
    member = create_member(cfg, d, script=script)

    result = member.solve(pid, iid, "web", is_initial=False)

    assert result.status == "done"
    with db.connect() as conn:
        rows = foundation_store.work_rows(conn, pid)
    assert [row.id for row in rows] == [iid]
    proposals = _work_proposals(db, pid)
    assert [proposal.payload["text"] for proposal in proposals] == ["Explore web app!!"]
    assert proposals[0].source_ref == "jade"


def test_member_work_proposals_keep_each_distinct_direction(deps):
    db, d, _flags = deps
    pid, iid = _project(db)
    script = [
        {"action": "intent", "description": "try admin path"},
        {"action": "intent", "description": "try sql injection"},
        {"action": "done", "reason": "branched"},
    ]
    cfg = MemberConfig(name="jade", api_format="mock")
    member = create_member(cfg, d, script=script)

    result = member.solve(pid, iid, "web", is_initial=False)

    assert result.status == "done"
    texts = [proposal.payload["text"] for proposal in _work_proposals(db, pid)]
    assert texts == ["try admin path", "try sql injection"]
    with db.connect() as conn:
        assert [row.id for row in foundation_store.work_rows(conn, pid)] == [iid]


def test_tool_results_distinguish_timeout_missing_truncation_and_success(deps, tmp_path):
    """S4: the model must be able to tell *why* a command did not do what it asked.

    A refused command, a timeout, a missing binary and a truncated output each
    call for a different next step, so they cannot all arrive as the same
    human-readable blob. A clean command must stay byte-identical to before -
    the structured line is only appended when there is something to act on.
    """

    class CodingSandbox(LocalSandbox):
        def exec(self, command: str, timeout: int = 60) -> ExecResult:
            if command.startswith("sleep"):
                return ExecResult(124, "", "timeout: sending signal TERM\n", True)
            if command.startswith("no-such-binary"):
                return ExecResult(
                    127, "", "bash: line 1: no-such-binary: command not found\n", False,
                )
            if command.startswith("big-output"):
                return ExecResult(
                    0, "head...[output truncated]...tail", "", False,
                    {"stdout": {
                        "path": "/workspace/shared/.ipc-output/abc.stdout",
                        "bytes": 999_999,
                        "sha256": "0" * 64,
                    }},
                    0.1,
                )
            return ExecResult(0, "ok\n", "", False)

    db, d, _flags = deps
    sandbox = CodingSandbox("codes", tmp_path / "codes")
    sandbox.start()
    d.sandbox = sandbox
    pid, iid = _project(db)
    script = [
        {"action": "bash", "command": "sleep 5"},
        {"action": "bash", "command": "no-such-binary --help"},
        {"action": "bash", "command": "big-output"},
        {"action": "bash", "command": "echo ok"},
        {"action": "conclude", "description": "done"},
    ]
    member = create_member(MemberConfig(name="jade", api_format="mock"), d, script=script)

    try:
        member.solve(pid, iid, "web", is_initial=False)
    finally:
        sandbox.stop()

    joined = "\n".join(member.observations)
    assert '"error_code": "TIMEOUT"' in joined
    assert '"timed_out": true' in joined
    assert '"error_code": "NOT_FOUND"' in joined
    assert '"truncated": true' in joined
    assert "artifact_read /workspace/shared/.ipc-output/abc.stdout" in joined
    clean = [item for item in member.observations if item.startswith("$ echo ok")]
    assert clean, "the successful command produced no observation"
    assert "[tool_result]" not in clean[0]


def test_competition_context_goal_includes_platform_flag_count(deps):
    """Competition goal carries the platform flag count at member dispatch time."""
    db, d, flags = deps
    pid, iid = _project(db)
    member = create_member(MemberConfig(name="jade", api_format="mock"), d, script=[])
    previous = d.competition_assignment
    try:
        d.competition_assignment = {
            "challenge_id": "challenge-fixture",
            "challenge_metadata": {"flag_count": 3},
        }
        context = member._build_context(pid, iid, "web", 1, False, False)
        assert context["goal"] == "get flag (platform flag count: 3; submit all flags)"

        d.competition_assignment = {
            "challenge_id": "challenge-fixture",
            "challenge_metadata": {},
        }
        context = member._build_context(pid, iid, "web", 1, False, False)
        assert context["goal"] == "get flag"
    finally:
        d.competition_assignment = previous
