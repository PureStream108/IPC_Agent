"""Unit-level seams of the Member execution mixins.

Every test here builds one ``BaseMember`` with fake dependencies (the
``member_factory`` fixture), so it can exercise the real mixin code without a
database, a container or a provider: skill reads, detached-job digests and
contracts, the plan-ledger injection, action fingerprints, progress
checkpoints and MCP registry laziness. The provider-native turn loop has its
own file (test_native_runtime.py); integration coverage (real sessions,
leases, plans and sandboxes) lives in test_members.py and
test_member_execution.py.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from backend.agent.jobs import INLINE_LIMIT
from backend.mcp.mcp_client import MCPClient, MCPRegistrySession
from backend.members.adapters import MemberAction
from backend.members.base_member import BaseMember
from backend.members.plan_ledger import HEADER, ledger_version, render_ledger
from backend.skills.store import SkillStore

def test_skill_read_dispatch_returns_body_and_next_offset(member_factory):
    class Store:
        def read_skill(self, name, relative, category=None):
            return {
                "name": name,
                "path": "ctf-web/SKILL.md",
                "content": "abcdef",
                "repository": "acme/skills",
                "revision": "a" * 40,
            }

    solver, logger = member_factory(skills=Store())
    result = solver._dispatch_skill_read(
        "proj_001",
        "intent-1",
        "web",
        MemberAction(kind="skill_read", args={"name": "web-expert", "limit": 4}),
    )

    assert result.invalid_action is False
    assert result.observation.startswith("[skill:web-expert] ctf-web/SKILL.md")
    assert "abcd" in result.observation
    assert "offset=4" in result.observation
    assert any(event[0] == "skill_read" for event in logger.events)


def test_skill_read_dispatch_reports_unknown_skill(member_factory):
    class Store:
        def read_skill(self, name, relative, category=None):
            raise KeyError("unknown skill: nope")

    solver, _logger = member_factory(skills=Store())
    result = solver._dispatch_skill_read(
        "proj_001", "intent-1", "web", MemberAction(kind="skill_read", args={"name": "nope"})
    )

    assert result.invalid_action is True
    assert "unknown skill" in result.observation


def test_skill_read_deployment_notice_only_when_the_store_is_absent(tmp_path, member_factory):
    action = MemberAction(kind="skill_read", args={"name": "ctf-web"})

    absent, _logger = member_factory()
    result = absent._dispatch_skill_read("proj_001", "intent-1", "web+pwn", action)
    assert result.invalid_action is True
    assert "skills are not installed" in result.observation

    # An empty store still exists: its catalogue is empty, so the read fails as
    # an unknown skill rather than claiming the deployment has no skill system.
    store = SkillStore(tmp_path / "skills")
    assert store.catalog("web+pwn") == []
    empty, _logger = member_factory(skills=store)
    result = empty._dispatch_skill_read("proj_001", "intent-1", "web+pwn", action)
    assert result.invalid_action is True
    assert "skills are not installed" not in result.observation
    assert "unknown skill" in result.observation


def test_member_before_turn_delivers_job_digest(member_factory):
    solver, _logger = member_factory()
    solver._drain_competition_recon = lambda runner: []

    class Store:
        def curated_digests(self, project_id, member, limit=3):
            return [{
                "id": "job-2",
                "member": member,
                "command": "sleep 120",
                "state": "exited",
                "exit_code": 0,
                "digest_json": {"summary_zh": "长任务完成", "key_findings": []},
            }]

        def mark_digests_delivered(self, ids):
            return len(ids)

    solver.deps.job_store = Store()
    messages = solver._drain_before_turn(None, "proj_001")
    assert len(messages) == 1
    assert messages[0]["role"] == "user"
    assert "Sugilite" in messages[0]["content"]
    assert "长任务完成" in messages[0]["content"]


def test_member_consumes_sugilite_job_digests(member_factory):
    solver, _logger = member_factory()
    delivered = []

    class Store:
        def curated_digests(self, project_id, member, limit=3):
            return [{
                "id": "job-1",
                "member": member,
                "command": "nmap -p- target",
                "state": "exited",
                "exit_code": 0,
                "digest_json": {
                    "summary_zh": "扫描完成",
                    "key_findings": [{"type": "endpoint", "value": "22/tcp open ssh"}],
                    "suggested_next": ["继续验证"],
                },
            }]

        def mark_digests_delivered(self, ids):
            delivered.extend(ids)
            return len(ids)

    solver.deps.job_store = Store()
    digests = solver._consume_job_digests("proj_001")
    assert len(digests) == 1
    assert "Sugilite" in digests[0]
    assert "扫描完成" in digests[0]
    assert "22/tcp open ssh" in digests[0]
    assert delivered == ["job-1"]


def test_member_session_job_and_recovery_seams(member_factory):
    solver, logger = member_factory()
    assert solver._jobs() is None
    assert solver._competition_session() is None
    assert solver._renew_session_writer() is False
    assert solver._record_competition_event(lambda _runner: None) is True

    class JobSandbox:
        def exec_detached(self, command):
            return command

    solver.deps.job_store = object()
    solver.deps.sandbox = JobSandbox()
    solver.deps.competition_assignment = {"session_id": "session-1"}
    assert solver._jobs() is not None

    class Writer:
        def renew(self):
            return True

    solver._session_runner = SimpleNamespace(writer=Writer())
    assert solver._renew_session_writer() is True

    class BrokenWriter:
        def renew(self):
            raise RuntimeError("lost")

    solver._session_runner = SimpleNamespace(writer=BrokenWriter())
    assert solver._renew_session_writer() is False
    solver._session_runner = SimpleNamespace(writer=Writer())
    assert solver._record_competition_event(
        lambda _runner: (_ for _ in ()).throw(RuntimeError("db"))
    ) is False
    assert solver._session_recording_failed is True
    assert any(event[0] == "competition_session_persistence_failed" for event in logger.events)


def test_member_recon_drain_persists_before_ack(monkeypatch, member_factory):
    solver, _logger = member_factory(
        competition_assignment={"challenge_id": "ch", "session_id": "s"},
        competition_recon_replay=lambda *_args, **_kwargs: [],
        competition_recon_advance=lambda _session, sequence: sequence,
    )

    class Subscriber:
        def __init__(self):
            self.acked = []
            self.records = [
                {"sequence": 3, "envelope": {"payload": {"hint": "use /admin"}}},
                None,
            ]

        def receive(self, timeout_ms=0):
            return self.records.pop(0)

        def ack(self, sequence):
            self.acked.append(sequence)

        def close(self):
            return None

    subscriber = Subscriber()
    monkeypatch.setattr(
        "backend.members.base_member.ReconSubscriber",
        lambda *args, **kwargs: subscriber,
    )
    runner = SimpleNamespace(
        record_provider_message=lambda message, event_key: setattr(
            runner, "message", (message, event_key)
        )
    )
    messages = solver._drain_competition_recon(runner)
    assert messages[0]["role"] == "user"
    assert subscriber.acked == [3]
    assert runner.message[1] == "recon:3"


def test_member_argument_helpers(member_factory):
    solver, _logger = member_factory()
    assert solver._missing_command_from_result(
        "python3 solve.py", "bash: nope: command not found"
    ) == "nope"
    assert solver._missing_command_from_result(
        "python3", "'tool.exe' is not recognized"
    ) == "tool.exe"
    assert solver._missing_command_from_result("python3", "") is None
    solver.bump("new evidence")
    solver.bump(" ")
    assert solver._consume_bumps() == ["new evidence"]
    assert solver._consume_bumps() == []
    assert solver._native_action_tool()["name"] == "member_action"


@pytest.mark.parametrize("kind,args", [
    ("job_status", {}),
    ("job_status", {"job_id": "j1"}),
    ("job_logs", {"job_id": "j1", "offset": "2", "limit": 3}),
    ("job_cancel", {"job_id": "j1"}),
    ("job_start", {"command": "echo hi"}),
])
def test_member_detached_job_dispatch_contract(kind, args, member_factory):
    class Jobs:
        def jobs(self):
            return {"ok": True, "state": "listed"}

        def status(self, job_id):
            return {"ok": True, "job_id": job_id, "state": "running"}

        def logs(self, job_id, **kwargs):
            return {"ok": True, "job_id": job_id, **kwargs}

        def cancel(self, job_id):
            return {"ok": True, "job_id": job_id, "state": "cancelled"}

        def start(self, command):
            return {"ok": True, "job_id": "new", "command": command}

    solver, _logger = member_factory()
    solver._job_service = Jobs()
    result = solver._dispatch_job("project", "intent", MemberAction(kind=kind, args=args))
    assert result.invalid_action is False
    if kind == "job_logs":
        assert "offset" in (result.observation or "")


def test_member_invalid_detached_job_arguments_are_rejected(member_factory):
    solver, _logger = member_factory()
    result = solver._dispatch_job(
        "project", "intent", MemberAction(kind="job_status", args={})
    )
    assert result.invalid_action is True
    solver._job_service = None
    result = solver._dispatch_job(
        "project", "intent", MemberAction(kind="job_start", args={"command": ""})
    )
    assert result.invalid_action is True


# --- plan ledger -------------------------------------------------------------


def plan(seq=1, **kw):
    return {
        "seq": seq,
        "outcome": "executed",
        "misses": 0,
        "retired_at": None,
        "directions": ["compare independent evidence"],
        **kw,
    }


def test_bounded_newest_eight_and_no_empty_block():
    assert render_ledger([]) == ""
    text = render_ledger([plan(n) for n in range(1, 20)], budget_chars=800)
    assert text.startswith(HEADER) and len(text) <= 800
    assert "#19 " in text and "#1 " not in text
    assert text.count("- #") <= 8
    text = render_ledger([plan(directions=["x" * 4000])], budget_chars=80)
    assert len(text) <= 80


def test_same_seq_tightening_changes_version():
    before = plan(outcome="ignored", misses=1)
    after = plan(outcome="ignored", misses=2)
    assert ledger_version([before]) != ledger_version([after])
    assert "【约束收紧 · 第 2 次】" in render_ledger([after])


def test_member_injects_once_then_reinjects_tightening(member_factory):
    plans = [plan()]
    solver, _logger = member_factory(
        competition_assignment={"challenge_id": "c", "session_id": "s"},
        competition_store=SimpleNamespace(recent_plans=lambda *args, **kwargs: plans),
    )
    assert solver._plan_ledger_context()
    assert solver._plan_ledger_context() == ""
    plans[0] = plan(outcome="ignored", misses=1)
    assert "约束收紧" in solver._plan_ledger_context()
    assert solver._plan_ledger_context() == ""


# --- MCP registry ------------------------------------------------------------


def test_mcp_registry_opens_servers_lazily():
    class CountingClient(MCPClient):
        def __init__(self):
            self.entered = 0
            self.exited = 0

        async def __aenter__(self):
            self.entered += 1
            return self

        async def __aexit__(self, exc_type, exc, tb):
            self.exited += 1

        async def list_tools(self):
            return []

    first = CountingClient()
    unused = CountingClient()

    async def run():
        async with MCPRegistrySession({"first": first, "unused": unused}) as session:
            assert first.entered == unused.entered == 0
            assert await session.list_tools("first") == []
            assert first.entered == 1
            assert unused.entered == 0

    asyncio.run(run())
    assert first.exited == 1
    assert unused.exited == 0


# --- action fingerprints and checkpoints -------------------------------------


def _sig(kind, **args):
    return BaseMember._normalized_action_signature(
        MemberAction.from_obj({"action": kind, **args})
    )


def test_near_duplicate_bash_commands_share_a_signature():
    a = _sig("bash", command="python3 /tmp/aaaa.py --offset 108 --target 0xdeadbeef")
    b = _sig("bash", command="python3 /tmp/zzzz.py --offset 108 --target 0xcafebabe")
    c = _sig("bash", command="python3 /tmp/qqqq.py --offset 44 --target 0x11112222")
    assert a == b == c


def test_reworded_heredoc_payload_collapses():
    a = _sig("bash", command="python3 -c 'print(\"flag probe one\")'")
    b = _sig("bash", command="python3 -c 'print(\"a different message\")'")
    assert a == b


def test_distinct_commands_keep_distinct_signatures():
    assert _sig("bash", command="nmap -sV target") != _sig(
        "bash", command="python3 solve.py"
    )
    assert _sig("bash", command="curl http://host/a") != _sig(
        "bash", command="sqlmap -u http://host/a"
    )


def test_tool_search_is_order_and_synonym_token_insensitive():
    a = _sig("tool_search", query="pyjail sandbox escape")
    b = _sig("tool_search", query="sandbox escape pyjail")
    assert a == b
    assert a != _sig("tool_search", query="rsa factoring attack")


def test_loop_break_triggers_on_near_duplicate_sequence(member_factory):
    """Five cosmetically different bash commands now cross the break threshold.

    Before normalization each got a fresh signature and never tripped the
    detector; the warn/break thresholds themselves are unchanged.
    """
    solver, _logger = member_factory()
    statuses = []
    for index in range(5):
        action = MemberAction.from_obj(
            {"action": "bash", "command": f"python3 /tmp/scratch_{index}.py --seed {index * 7}"}
        )
        statuses.append(solver._record_action_signature(action))
    assert "warn" in statuses
    assert statuses[-1] == "break"


def test_container_gone_classifies_terminal_sandbox_errors():
    class _Coded(Exception):
        status_code = 409

    assert BaseMember._container_gone(_Coded()) is True
    assert BaseMember._container_gone(RuntimeError("task container is not running")) is True
    assert BaseMember._container_gone(Exception("No such container: abc")) is True
    assert BaseMember._container_gone(ValueError("disk full")) is False


def test_persist_progress_skips_quietly_when_container_is_gone(member_factory):
    solver, logger = member_factory()
    solver._progress_path = ".ipc/progress/x.json"
    solver._progress_project_id = "proj_x"
    solver.observations = [{"step": 1}]

    class _GoneSandbox:
        def write_file(self, *_args, **_kwargs):
            raise RuntimeError("409 Client Error: container is not running")

    solver.deps.sandbox = _GoneSandbox()
    solver._persist_progress()

    events = [event[0] for event in logger.events]
    assert "member_progress_save_skipped" in events
    assert "member_progress_save_failed" not in events


# --- detached jobs and their digests ---------------------------------------


class _RecordingJobs:
    def __init__(self, *, logs_result=None):
        self.calls = []
        self._logs_result = logs_result or {"ok": True, "job_id": "j1", "text": ""}

    def jobs(self):
        self.calls.append(("jobs",))
        return {"ok": True, "jobs": []}

    def start(self, command):
        self.calls.append(("start", command))
        return {"ok": True, "job_id": "new", "state": "running"}

    def status(self, job_id):
        self.calls.append(("status", job_id))
        return {"ok": True, "job_id": job_id, "state": "running"}

    def cancel(self, job_id):
        self.calls.append(("cancel", job_id))
        return {"ok": True, "job_id": job_id, "state": "cancelled"}

    def logs(self, job_id, *, stream="stdout", offset=None, limit=INLINE_LIMIT):
        self.calls.append(("logs", job_id, stream, offset, limit))
        return dict(self._logs_result, job_id=job_id)


def test_detached_job_dispatch_validates_arguments_and_reports_failures(member_factory):
    solver, logger = member_factory()
    service = _RecordingJobs(logs_result={"ok": False, "error": "unknown job: j1"})
    solver._job_service = service
    renewed = []
    solver._renew_session_writer = lambda runner=None: renewed.append(True) or True

    empty_start = solver._dispatch_job(
        "proj", "intent", MemberAction(kind="job_start", args={"command": "  "})
    )
    assert empty_start.invalid_action is True
    assert "missing non-empty `command`" in empty_start.observation

    logs_missing = solver._dispatch_job(
        "proj", "intent", MemberAction(kind="job_logs", args={})
    )
    assert logs_missing.invalid_action is True
    assert "missing `job_id`" in logs_missing.observation

    cancel_missing = solver._dispatch_job(
        "proj", "intent", MemberAction(kind="job_cancel", args={})
    )
    assert cancel_missing.invalid_action is True
    assert "missing `job_id`" in cancel_missing.observation

    failed = solver._dispatch_job(
        "proj",
        "intent",
        MemberAction(kind="job_logs", args={"job_id": "j1", "offset": "4", "limit": 2}),
    )
    assert service.calls[-1] == ("logs", "j1", "stdout", 4, 2)

    float_offset = solver._dispatch_job(
        "proj",
        "intent",
        MemberAction(kind="job_logs", args={"job_id": "j2", "offset": 2.6}),
    )
    assert service.calls[-1] == ("logs", "j2", "stdout", 2, INLINE_LIMIT)
    assert float_offset.invalid_action is True

    junk_offset = solver._dispatch_job(
        "proj",
        "intent",
        MemberAction(kind="job_logs", args={"job_id": "j3", "offset": "later"}),
    )
    assert service.calls[-1] == ("logs", "j3", "stdout", None, INLINE_LIMIT)
    assert junk_offset.invalid_action is True
    assert failed.invalid_action is True
    assert '"error_code": "JOB_FAILED"' in failed.observation
    assert renewed
    assert any(event[0] == "job_logs" for event in logger.events)


def test_job_session_resolution_prefers_assignment_then_standalone_then_cache(member_factory):
    assigned, _logger = member_factory(
        competition_assignment={"challenge_id": "c", "session_id": "session-1"}
    )
    assert assigned._resolve_job_session_id() == "session-1"

    standalone, _logger = member_factory()
    standalone._standalone_session_id = "session-standalone"
    assert standalone._resolve_job_session_id() == "session-standalone"

    cached, _logger = member_factory()
    cached._job_session_cache = "session-cached"
    assert cached._resolve_job_session_id() == "session-cached"

    unsessioned, _logger = member_factory()
    assert unsessioned._resolve_job_session_id() is None


def test_job_session_resolution_survives_a_race_and_a_failing_curator(
    member_factory, monkeypatch
):
    from backend.agent.session import SessionConflict

    class RacingStore:
        def __init__(self):
            self.active = [None, {"id": "session-race"}]

        def active_session_for_task(self, task_key):
            del task_key
            return self.active.pop(0)

        def create_session(self, kind, task_key):
            del kind, task_key
            raise SessionConflict("another worker won the race")

    failing_db = SimpleNamespace(
        connect=lambda: (_ for _ in ()).throw(RuntimeError("database is gone"))
    )
    solver, _logger = member_factory(
        db=failing_db,
        job_store=object(),
        sandbox=SimpleNamespace(exec_detached=lambda *args: 1),
    )
    solver._progress_project_id = "proj"
    monkeypatch.setattr(
        "backend.members.execution.jobs.AgentSessionStore", lambda db: RacingStore()
    )
    assert solver._resolve_job_session_id() == "session-race"

    monkeypatch.setattr(
        "backend.core.curator.curator_scope",
        lambda db, project_id: (_ for _ in ()).throw(RuntimeError("curator down")),
    )
    service = solver._jobs()

    assert service is not None
    assert service.session_id == "session-race"
    assert service.project_id is None
    assert service.member is None
    assert service.intent_id is None


def test_detached_jobs_stay_unavailable_without_a_store_or_a_session(member_factory):
    assert member_factory()[0]._jobs() is None
    assert member_factory(job_store=object())[0]._jobs() is None
    no_session, _logger = member_factory(
        job_store=object(), sandbox=SimpleNamespace(exec_detached=lambda *args: 1)
    )
    assert no_session._jobs() is None


def test_job_digest_failures_never_break_the_turn(monkeypatch, member_factory):
    class BrokenStore:
        def curated_digests(self, *args, **kwargs):
            raise RuntimeError("database is gone")

    solver, _logger = member_factory(job_store=BrokenStore())
    assert solver._consume_job_digests("proj") == []

    class EmptyStore:
        def curated_digests(self, *args, **kwargs):
            return []

    empty, _logger = member_factory(job_store=EmptyStore())
    assert empty._consume_job_digests("proj") == []

    class Store:
        def __init__(self):
            self.marked = []

        def curated_digests(self, *args, **kwargs):
            return [{"id": "j1"}, {"id": "j2"}]

        def mark_digests_delivered(self, ids):
            self.marked.append(list(ids))

    store = Store()
    digesting, _logger = member_factory(job_store=store)

    def broken(row, *, max_chars):
        raise ValueError("bad digest row")

    monkeypatch.setattr("backend.agent.job_digest.format_job_digest", broken)
    assert digesting._consume_job_digests("proj") == []
    assert store.marked == []

    def rendered(row, *, max_chars):
        assert max_chars == 2200
        return f"digest:{row['id']}"

    monkeypatch.setattr("backend.agent.job_digest.format_job_digest", rendered)

    def broken_mark(ids):
        raise RuntimeError("mark failed")

    monkeypatch.setattr(store, "mark_digests_delivered", broken_mark)
    assert digesting._consume_job_digests("proj") == ["digest:j1", "digest:j2"]
