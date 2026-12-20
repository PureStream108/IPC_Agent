"""BaseMember native session bridge: dispatch, leases and split tools.

The bridge renews the Member's own liveness lease at tool granularity, releases
it exactly once on a terminal action, and dispatches one tool per action name
instead of the legacy member_action envelope.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from backend.competition.conversation import ToolCall, Turn
from backend.members.base_member import BaseMember, DispatchResult, SolveResult


class MemoryStore:
    def __init__(self):
        self.items = []
        self.checkpoints = []
        self.turns = {}
        self.renewals = 0
        self.token_budget = {}

    def append_event(self, session_id, event_key, kind, payload, **lease):
        existing = next((item for item in self.items if item["event_key"] == event_key), None)
        if existing:
            return existing
        item = {
            "session_id": session_id,
            "sequence": len(self.items) + 1,
            "event_key": event_key,
            "kind": kind,
            "payload": payload,
        }
        self.items.append(item)
        return item

    def events(self, session_id, after=0, limit=500):
        return [
            item for item in self.items
            if item["session_id"] == session_id and item["sequence"] > after
        ][:limit]

    def save_checkpoint(self, assignment, checkpoint):
        self.checkpoints.append(checkpoint)

    def record_turn(self, assignment, turn, status, *, usage=None):
        row = self.turns.setdefault(
            turn, {"turn": turn, "owner": assignment["lease_owner"]}
        )
        row["status"] = status
        for key, value in (usage or {}).items():
            if value is not None:
                row[key] = value
        return row

    def renew_assignment_writer(self, assignment, *, seconds=60):
        self.renewals += 1
        return True

    def session(self, session_id):
        return {"id": session_id, "token_budget": dict(self.token_budget)}

    def save_token_budget(self, session_id, budget):
        self.token_budget = dict(budget)

def assignment():
    return {
        "id": "a1",
        "session_id": "s1",
        "lease_owner": "worker",
        "epoch": 1,
    }

def test_member_observation_cap_is_five_kilobytes():
    member = BaseMember("amber", SimpleNamespace(), SimpleNamespace())
    member._observe("x" * 9000)
    assert len(member.observations[-1]) == 5000

def test_base_member_native_bridge_returns_observations_to_provider():
    captured: dict = {}

    class Logger:
        def project(self, *args, **kwargs):
            return None

        def llm(self, *args, **kwargs):
            return None

    class ProviderStream:
        def __init__(self):
            self.config = SimpleNamespace(api_format="openai")
            self.turns = [
                Turn(
                    [{"role": "assistant", "tool_calls": [{"id": "obs-1"}]}],
                    [ToolCall("obs-1", "member_action", {"action": "bash", "command": "id"})],
                    "run id",
                ),
                Turn([{"role": "assistant", "content": "done"}], [], "done"),
            ]

        def turn(self, messages, system, tools, emit, cancel):
            del system, tools, cancel
            captured["messages"] = list(messages)
            turn = self.turns.pop(0)
            emit(turn.text)
            return turn

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": str(output)}

    class Member(BaseMember):
        def _claim(self, project_id, intent_id):
            return True

        def _heartbeat(self, project_id, intent_id):
            return True

        def _release(self, project_id, intent_id):
            return None

        def _seed_tool_inventory(self, project_id):
            return None

        def _prime_tool_context(self, project_id, intent_id, category):
            return None

        def _build_context(self, *args):
            return {"challenge": "observation fixture"}

        def _conclude_with_description(self, project_id, intent_id, desc):
            return SolveResult(status="concluded", steps=0, fact_id="f001")

        async def _dispatch(self, *args, **kwargs):
            return DispatchResult(observation="$ id\nuid=0(root) gid=0(root)")

    deps = SimpleNamespace(
        competition_native=True,
        competition_store=MemoryStore(),
        competition_assignment=assignment(),
        competition_conversation_factory=lambda _config: ProviderStream(),
        logger=Logger(),
    )
    member = Member("amber", ProviderStream(), deps)
    result = asyncio.run(
        member._solve_with_native_session("project", "intent", "web", True, None)
    )

    assert result.status == "done"
    tool_messages = [
        message for message in captured["messages"] if message.get("role") == "tool"
    ]
    assert any("uid=0(root)" in str(message.get("content")) for message in tool_messages)

def test_base_member_native_bridge_routes_provider_action_through_dispatch():
    class Logger:
        def project(self, *args, **kwargs):
            return None

        def llm(self, *args, **kwargs):
            return None

    class ProviderStream:
        def __init__(self):
            self.config = SimpleNamespace(api_format="openai")
            self.turns = [
                Turn(
                    [{"role": "assistant", "tool_calls": [{"id": "native-1"}]}],
                    [ToolCall("native-1", "member_action", {"action": "done", "reason": "finished"})],
                    "finish",
                )
            ]

        def turn(self, messages, system, tools, emit, cancel):
            del messages, system, tools, cancel
            turn = self.turns.pop(0)
            emit(turn.text)
            return turn

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": str(output)}

    class Member(BaseMember):
        def _claim(self, project_id, intent_id):
            return True

        def _heartbeat(self, project_id, intent_id):
            return True

        def _release(self, project_id, intent_id):
            return None

        def _seed_tool_inventory(self, project_id):
            return None

        def _prime_tool_context(self, project_id, intent_id, category):
            return None

        def _build_context(self, *args):
            return {"challenge": "native fixture"}

        async def _dispatch(self, *args, **kwargs):
            return DispatchResult(result=SolveResult(status="done", steps=args[4]))

    deps = SimpleNamespace(
        competition_native=True,
        competition_store=MemoryStore(),
        competition_assignment=assignment(),
        competition_conversation_factory=lambda _config: ProviderStream(),
        logger=Logger(),
    )
    member = Member("amber", ProviderStream(), deps)
    result = asyncio.run(
        member._solve_with_native_session(
            "project", "intent", "web", True, None
        )
    )
    assert result.status == "done"
    assert result.steps == 1
    assert any(item["kind"] == "tool_call" for item in deps.competition_store.items)
    assert deps.competition_store.renewals >= 1


def test_base_member_renews_its_own_liveness_lease_per_tool_call():
    """Worker self-certification is what the watchdog gates seat renewal on.

    The coordinator's heartbeat only proves the coordinator is ticking, so the
    Member has to renew at tool granularity; otherwise a long tool looks
    identical to a stopped worker.
    """
    class Logger:
        def project(self, *args, **kwargs):
            return None

        def llm(self, *args, **kwargs):
            return None

    class ProviderStream:
        def __init__(self):
            self.config = SimpleNamespace(api_format="openai")
            self.turns = [
                Turn(
                    [{"role": "assistant", "tool_calls": [{"id": "t1"}]}],
                    [ToolCall("t1", "member_action", {"action": "bash", "command": "id"})],
                    "step",
                ),
                Turn(
                    [{"role": "assistant", "tool_calls": [{"id": "t2"}]}],
                    [ToolCall("t2", "member_action", {"action": "done", "reason": "done"})],
                    "finish",
                ),
            ]

        def turn(self, messages, system, tools, emit, cancel):
            del messages, system, tools, cancel
            turn = self.turns.pop(0)
            emit(turn.text)
            return turn

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": str(output)}

    class Member(BaseMember):
        def _claim(self, project_id, intent_id):
            return True

        def _heartbeat(self, project_id, intent_id):
            return True

        def _release(self, project_id, intent_id):
            return None

        def _seed_tool_inventory(self, project_id):
            return None

        def _prime_tool_context(self, project_id, intent_id, category):
            return None

        def _build_context(self, *args):
            return {"challenge": "renewal fixture"}

        async def _dispatch(self, *args, **kwargs):
            action = args[3]
            if action.kind == "done":
                return DispatchResult(result=SolveResult(status="done", steps=args[4]))
            return DispatchResult(observation="ok")

    store = MemoryStore()
    deps = SimpleNamespace(
        competition_native=True,
        competition_store=store,
        competition_assignment=assignment(),
        competition_conversation_factory=lambda _config: ProviderStream(),
        logger=Logger(),
    )
    member = Member("amber", ProviderStream(), deps)
    asyncio.run(
        member._solve_with_native_session("project", "intent", "web", True, None)
    )
    assert store.renewals >= 3


def test_base_member_native_idle_concludes_the_open_intent():
    class Logger:
        def project(self, *args, **kwargs):
            return None

        def llm(self, *args, **kwargs):
            return None

    class ProviderStream:
        def __init__(self):
            self.config = SimpleNamespace(api_format="openai")
            self.turns = [
                Turn([{"role": "assistant", "content": "task complete"}], [], "done")
            ]

        def turn(self, messages, system, tools, emit, cancel):
            del messages, system, tools, cancel
            turn = self.turns.pop(0)
            emit(turn.text)
            return turn

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": str(output)}

    class Member(BaseMember):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.concluded = None
            self.released = False

        def _claim(self, project_id, intent_id):
            return True

        def _heartbeat(self, project_id, intent_id):
            return True

        def _release(self, project_id, intent_id):
            self.released = True

        def _seed_tool_inventory(self, project_id):
            return None

        def _prime_tool_context(self, project_id, intent_id, category):
            return None

        def _build_context(self, *args):
            return {"challenge": "native fixture"}

        def _conclude_with_description(self, project_id, intent_id, desc):
            self.concluded = (project_id, intent_id, desc)
            return SolveResult(status="concluded", steps=0, fact_id="f001")

    deps = SimpleNamespace(
        competition_native=True,
        competition_store=MemoryStore(),
        competition_assignment=assignment(),
        competition_conversation_factory=lambda _config: ProviderStream(),
        logger=Logger(),
    )
    member = Member("amber", ProviderStream(), deps)
    result = asyncio.run(
        member._solve_with_native_session("project", "intent", "web", True, None)
    )

    assert result.status == "done"
    assert member.concluded == (
        "project",
        "intent",
        "member reported no further actions for this intent",
    )
    assert member.released is True


def test_base_member_native_continuation_appends_a_fresh_instruction():
    captured: dict = {}

    class Logger:
        def project(self, *args, **kwargs):
            return None

        def llm(self, *args, **kwargs):
            return None

    class ProviderStream:
        def __init__(self):
            self.config = SimpleNamespace(api_format="openai")
            self.turns = [
                Turn([{"role": "assistant", "content": "done"}], [], "done")
            ]

        def turn(self, messages, system, tools, emit, cancel):
            del system, tools, cancel
            captured["messages"] = list(messages)
            turn = self.turns.pop(0)
            emit(turn.text)
            return turn

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": str(output)}

    class Member(BaseMember):
        def _claim(self, project_id, intent_id):
            return True

        def _heartbeat(self, project_id, intent_id):
            return True

        def _release(self, project_id, intent_id):
            return None

        def _seed_tool_inventory(self, project_id):
            return None

        def _prime_tool_context(self, project_id, intent_id, category):
            return None

        def _build_context(self, *args):
            return {"challenge": "continuation fixture"}

        def _conclude_with_description(self, project_id, intent_id, desc):
            return SolveResult(status="concluded", steps=0, fact_id="f001")

    store = MemoryStore()
    deps = SimpleNamespace(
        competition_native=True,
        competition_store=store,
        competition_assignment=assignment(),
        competition_conversation_factory=lambda _config: ProviderStream(),
        logger=Logger(),
    )
    member = Member("amber", ProviderStream(), deps)
    result = asyncio.run(
        member._solve_with_native_session("project", "i007", "web", False, None)
    )

    assert result.status == "done"
    user_texts = [
        str(message.get("content"))
        for message in captured["messages"]
        if message.get("role") == "user"
    ]
    assert any("New assigned intent i007" in text for text in user_texts)
    assert any(
        item["event_key"] == "session:user:i007" for item in store.items
    )


def test_base_member_native_continuation_tolerates_stored_conflict():
    from backend.competition.store import CompetitionConflict

    class ConflictingStore(MemoryStore):
        def append_event(self, session_id, event_key, kind, payload, **lease):
            if event_key == "session:user:i009":
                raise CompetitionConflict("event key reused with different content")
            return super().append_event(session_id, event_key, kind, payload, **lease)

    class Logger:
        def project(self, *args, **kwargs):
            return None

        def llm(self, *args, **kwargs):
            return None

    class ProviderStream:
        def __init__(self):
            self.config = SimpleNamespace(api_format="openai")
            self.turns = [
                Turn([{"role": "assistant", "content": "done"}], [], "done")
            ]

        def turn(self, messages, system, tools, emit, cancel):
            del messages, system, tools, cancel
            turn = self.turns.pop(0)
            emit(turn.text)
            return turn

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": str(output)}

    class Member(BaseMember):
        def _claim(self, project_id, intent_id):
            return True

        def _heartbeat(self, project_id, intent_id):
            return True

        def _release(self, project_id, intent_id):
            return None

        def _seed_tool_inventory(self, project_id):
            return None

        def _prime_tool_context(self, project_id, intent_id, category):
            return None

        def _build_context(self, *args):
            return {"challenge": "conflict fixture"}

        def _conclude_with_description(self, project_id, intent_id, desc):
            return SolveResult(status="concluded", steps=0, fact_id="f001")

    deps = SimpleNamespace(
        competition_native=True,
        competition_store=ConflictingStore(),
        competition_assignment=assignment(),
        competition_conversation_factory=lambda _config: ProviderStream(),
        logger=Logger(),
    )
    member = Member("amber", ProviderStream(), deps)
    result = asyncio.run(
        member._solve_with_native_session("project", "i009", "web", False, None)
    )

    assert result.status == "done"


def test_base_member_native_bridge_releases_lease_after_terminal_multi_turn_action():
    class Logger:
        def project(self, *args, **kwargs):
            return None

        def llm(self, *args, **kwargs):
            return None

    class ProviderStream:
        def __init__(self):
            self.config = SimpleNamespace(api_format="openai")
            self.turns = [
                Turn(
                    [{"role": "assistant", "tool_calls": [{"id": "native-report"}]}],
                    [ToolCall("native-recon", "member_action", {
                        "action": "bash", "command": "id",
                    })],
                    "share recon",
                ),
                Turn(
                    [{"role": "assistant", "tool_calls": [{"id": "native-flag"}]}],
                    [ToolCall("native-flag", "member_action", {
                        "action": "flag", "flag": "flag{fixture}",
                        "description": "verified fixture evidence",
                    })],
                    "submit verified flag",
                ),
            ]

        def turn(self, messages, system, tools, emit, cancel):
            del messages, system, tools, cancel
            turn = self.turns.pop(0)
            emit(turn.text)
            return turn

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": str(output)}

    class Member(BaseMember):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.heartbeats = []
            self.releases = []
            self.dispatched = []

        def _claim(self, project_id, intent_id):
            return True

        def _heartbeat(self, project_id, intent_id):
            self.heartbeats.append((project_id, intent_id))
            return True

        def _release(self, project_id, intent_id):
            self.releases.append((project_id, intent_id))

        def _seed_tool_inventory(self, project_id):
            return None

        def _prime_tool_context(self, project_id, intent_id, category):
            return None

        def _build_context(self, *args):
            return {"challenge": "native multi-turn fixture"}

        async def _dispatch(self, project_id, intent_id, category, action, step, mcp_session, **kwargs):
            del project_id, intent_id, category, mcp_session, kwargs
            self.dispatched.append(action.kind)
            if action.kind == "flag":
                return DispatchResult(
                    result=SolveResult(status="flag", steps=step, flag="flag{fixture}"),
                    graph_action="flag",
                )
            return DispatchResult(graph_action="bash")

    deps = SimpleNamespace(
        competition_native=True,
        competition_store=MemoryStore(),
        competition_assignment=assignment(),
        competition_conversation_factory=lambda _config: ProviderStream(),
        logger=Logger(),
    )
    member = Member("amber", ProviderStream(), deps)
    result = asyncio.run(
        member._solve_with_native_session("project", "intent", "web", True, None)
    )

    assert result.status == "flag"
    assert result.steps == 2
    assert member.dispatched == ["bash", "flag"]
    assert member.heartbeats == [("project", "intent"), ("project", "intent")]
    assert member.releases == [("project", "intent")]
    assert sum(item["kind"] == "tool_call" for item in deps.competition_store.items) == 2


def test_base_member_native_bridge_releases_lease_when_heartbeat_is_fenced():
    class Logger:
        def project(self, *args, **kwargs):
            return None

        def llm(self, *args, **kwargs):
            return None

    class ProviderStream:
        config = SimpleNamespace(api_format="openai")

        def turn(self, messages, system, tools, emit, cancel):
            del messages, system, tools, cancel
            return Turn(
                [{"role": "assistant", "tool_calls": [{"id": "stale-call"}]}],
                [ToolCall("stale-call", "member_action", {"action": "bash", "command": "id"})],
                "stale",
            )

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": str(output)}

    class Member(BaseMember):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.releases = []
            self.dispatch_count = 0

        def _claim(self, project_id, intent_id):
            return True

        def _heartbeat(self, project_id, intent_id):
            return False

        def _release(self, project_id, intent_id):
            self.releases.append((project_id, intent_id))

        def _seed_tool_inventory(self, project_id):
            return None

        def _prime_tool_context(self, project_id, intent_id, category):
            return None

        def _build_context(self, *args):
            return {"challenge": "fenced fixture"}

        async def _dispatch(self, *args, **kwargs):
            self.dispatch_count += 1
            return DispatchResult()

    deps = SimpleNamespace(
        competition_native=True,
        competition_store=MemoryStore(),
        competition_assignment=assignment(),
        competition_conversation_factory=lambda _config: ProviderStream(),
        logger=Logger(),
    )
    member = Member("amber", ProviderStream(), deps)
    result = asyncio.run(
        member._solve_with_native_session("project", "intent", "web", True, None)
    )

    assert result.status == "stalled"
    assert result.error == "intent lease lost"
    assert member.dispatch_count == 0
    assert member.releases == [("project", "intent")]


def test_base_member_dispatches_each_split_tool_by_name():
    """The Member accepts one tool per action, not a single member_action (P4b).

    The dispatcher and graph bookkeeping are still keyed on the legacy action
    kinds, so what matters is that the new tool names arrive there correctly.
    """
    class Logger:
        def project(self, *args, **kwargs):
            return None

        def llm(self, *args, **kwargs):
            return None

    class ProviderStream:
        def __init__(self):
            self.config = SimpleNamespace(api_format="openai")
            self.seen_tools = None
            self.turns = [
                Turn(
                    [{"role": "assistant", "tool_calls": [{"id": "r1"}, {"id": "r2"}]}],
                    [
                            ToolCall("r1", "get_tool", {"name": "nmap"}),
                        ToolCall("r2", "tool_search", {"query": "pyjail"}),
                    ],
                    "reads",
                ),
                Turn(
                    [{"role": "assistant", "tool_calls": [{"id": "w1"}]}],
                    [ToolCall("w1", "bash", {"command": "id"})],
                    "write",
                ),
                Turn(
                    [{"role": "assistant", "tool_calls": [{"id": "t1"}]}],
                    [ToolCall("t1", "give_up", {"reason": "exhausted"})],
                    "stop",
                ),
            ]

        def turn(self, messages, system, tools, emit, cancel):
            del messages, system, cancel
            self.seen_tools = [item["name"] for item in tools]
            turn = self.turns.pop(0)
            emit(turn.text)
            return turn

        def tool_result(self, call, output):
            return {"role": "tool", "tool_call_id": call.id, "content": str(output)}

    dispatched: list[str] = []

    class Member(BaseMember):
        def _claim(self, project_id, intent_id):
            return True

        def _heartbeat(self, project_id, intent_id):
            return True

        def _release(self, project_id, intent_id):
            return None

        def _seed_tool_inventory(self, project_id):
            return None

        def _prime_tool_context(self, project_id, intent_id, category):
            return None

        def _build_context(self, *args):
            return {"challenge": "split fixture"}

        async def _dispatch(self, *args, **kwargs):
            action = args[3]
            dispatched.append(action.kind)
            if action.kind == "done":
                return DispatchResult(result=SolveResult(status="done", steps=args[4]))
            return DispatchResult(observation=f"ran {action.kind}")

    stream = ProviderStream()
    deps = SimpleNamespace(
        competition_native=True,
        competition_store=MemoryStore(),
        competition_assignment=assignment(),
        competition_conversation_factory=lambda _config: stream,
        logger=Logger(),
    )
    member = Member("amber", ProviderStream(), deps)
    result = asyncio.run(
        member._solve_with_native_session("project", "intent", "web", True, None)
    )

    assert result.status == "done"
    assert "member_action" not in stream.seen_tools
    assert {"bash", "get_tool", "give_up"}.issubset(set(stream.seen_tools))
    assert "memory_search" not in stream.seen_tools
    assert set(dispatched[:2]) == {"get_tool", "tool_search"}
    assert dispatched[2:] == ["bash", "done"]
    results = [
        item["payload"]["id"] for item in deps.competition_store.items
        if item["kind"] == "tool_result"
    ]
    assert results == ["r1", "r2", "w1", "t1"]

def test_member_message_job_wait_and_artifact_read_actions_are_bounded():
    import asyncio

    from backend.members.adapters import MemberAction
    from backend.members.base_member import BaseMember

    class Logger:
        def project(self, *_args, **_kwargs): pass
        def tool(self, *_args, **_kwargs): pass
        def memory(self, *_args, **_kwargs): pass

    sandbox = SimpleNamespace(read_page=lambda path, **kwargs: {"path": path, **kwargs})
    deps = SimpleNamespace(
        sandbox=sandbox, logger=Logger(), db=None, memory=None,
        registry=SimpleNamespace(search=lambda _query, **_kwargs: []),
        mcps=SimpleNamespace(names=list),
        runtime=SimpleNamespace(tool_output_bytes=4096), on_message=lambda *args: {"ok": True},
        on_fact=None, lease_owner=None, lease_token=None, competition_store=None,
    )
    member = BaseMember("amber", SimpleNamespace(), deps)
    member._jobs = lambda: SimpleNamespace(wait=lambda job_id, **kwargs: {"job_id": job_id, "state": "exited"})
    async def dispatch(action):
        return await member._dispatch("project", "intent", "misc", action, 1, SimpleNamespace(), allow_intent=True)
    message = asyncio.run(dispatch(MemberAction.from_obj({"action": "message", "receiver": "jade", "content": "check artifact"})))
    assert message.graph_action == "message"
    waited = asyncio.run(dispatch(MemberAction.from_obj({"action": "job_wait", "job_id": "job1", "timeout": 2})))
    assert "exited" in waited.observation
    page = asyncio.run(dispatch(MemberAction.from_obj({"action": "artifact_read", "path": "/workspace/shared/a", "offset": 0})))
    assert "workspace/shared/a" in page.observation
    invalid = asyncio.run(dispatch(MemberAction.from_obj({"action": "message", "receiver": "amber", "content": "no"})))
    assert invalid.invalid_action is True
    member._jobs = lambda: None
    unavailable = asyncio.run(dispatch(MemberAction.from_obj({"action": "job_wait", "job_id": "job1"})))
    assert unavailable.invalid_action is True
    bad_fact = asyncio.run(dispatch(MemberAction.from_obj({"action": "fact", "description": "", "evidence": ""})))
    assert bad_fact.invalid_action is True
    bad_artifact = asyncio.run(dispatch(MemberAction.from_obj({
        "action": "fact", "description": "claim", "evidence": "evidence",
        "artifacts": [{"path": "/tmp/out", "sha256": "bad"}],
    })))
    assert bad_artifact.invalid_action is True
    bad_install = asyncio.run(dispatch(MemberAction.from_obj({"action": "install", "manager": "unknown", "packages": ["x"]})))
    assert bad_install.invalid_action is True
    searched = asyncio.run(dispatch(MemberAction.from_obj({"action": "tool_search", "query": "reverse"})))
    assert "tool_search:reverse" in searched.observation
    bad_tool = asyncio.run(dispatch(MemberAction.from_obj({"action": "tool", "server": "", "tool": ""})))
    assert bad_tool.invalid_action is True
    class MCP:
        async def call_tool(self, *_args): raise RuntimeError("mcp unavailable")
    mcp_error = asyncio.run(member._dispatch(
        "project", "intent", "misc", MemberAction.from_obj({"action": "tool", "server": "memory", "tool": "search", "args": {}}),
        1, MCP(), allow_intent=True,
    ))
    assert "mcp unavailable" in mcp_error.observation
    member._probe_cli_tools = lambda: {"readelf": True, "upx": False}
    note = member._runtime_tool_inventory_note()
    assert "available now: readelf" in note
    assert "missing now: upx" in note
    member.deps.sandbox = SimpleNamespace()
    no_reader = asyncio.run(dispatch(MemberAction.from_obj({"action": "artifact_read", "path": "/workspace/shared/a"})))
    assert no_reader.invalid_action is True
