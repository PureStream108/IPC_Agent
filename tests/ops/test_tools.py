"""Ops backend units that need no app.

The tool executor (catalogue, platform-skill documents, sandbox command
policy, attachment publishing) and the store SQL bindings underneath are
exercised with hand-rolled fakes: no FastAPI client, container or database.
"""

from __future__ import annotations

import io
import json
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.ops.attachments import OpsAttachmentStore
from backend.ops import platform_docs
from backend.ops.models import PlatformWorkflowSpec
from backend.ops.store import OpsStore
from backend.ops.tools import OpsToolError, OpsToolExecutor, tool_definitions
from backend.platform_skills.service import (
    MemoryPlatformSkillRepository,
    PlatformSkillService,
)
from backend.platform_skills.tools import execute_platform_skill_tool


# --- OpsStore SQL bindings -------------------------------------------------


class _Cursor:
    rowcount = 1


class _RecordingConnection:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def execute(self, statement: str, params=()) -> _Cursor:
        self.calls.append((" ".join(statement.split()), tuple(params)))
        return _Cursor()


class _RecordingDatabase:
    def __init__(self) -> None:
        self.connection = _RecordingConnection()

    @contextmanager
    def connect(self):
        yield self.connection


def _store() -> tuple[OpsStore, _RecordingConnection]:
    database = _RecordingDatabase()
    store = object.__new__(OpsStore)
    store.db = database
    store._lock = threading.RLock()
    return store, database.connection


def _workflow_spec(name: str = "Example") -> PlatformWorkflowSpec:
    return PlatformWorkflowSpec.model_validate(
        {
            "name": name,
            "challenges": {
                "list_url": "https://ctf.example/api/challenges",
            },
        }
    )


def test_finish_run_casts_serialized_response_to_jsonb():
    store, connection = _store()
    store.get_run = lambda run_id: {"id": run_id, "status": "completed"}

    response = {"reply": "done", "metadata": {"attempt": 2}}
    store.finish_run("run_12345678", status="completed", response=response)

    statement, params = connection.calls[0]
    assert "response_json = %s::jsonb" in statement
    assert json.loads(params[1]) == response


def test_workflow_writes_cast_serialized_specs_to_jsonb():
    store, connection = _store()
    store.get_workflow = lambda workflow_id: {"id": workflow_id}

    created = store.create_workflow(_workflow_spec())
    store.update_workflow(created["id"], _workflow_spec("Updated"))

    insert_statement, insert_params = connection.calls[0]
    update_statement, update_params = connection.calls[1]
    assert "%s::jsonb" in insert_statement
    assert "spec_json = %s::jsonb" in update_statement
    assert json.loads(insert_params[4])["name"] == "Example"
    assert json.loads(update_params[1])["name"] == "Updated"


# --- Platform skill documents and personal library -------------------------


SESSION_A = "ops_" + "a" * 16
SESSION_B = "ops_" + "b" * 16
OWNER_A = "a" * 32
OWNER_B = "b" * 32


@pytest.fixture
def skill_state(tmp_path, monkeypatch):
    root = tmp_path / "platform"
    (root / "alpha").mkdir(parents=True)
    (root / "alpha" / "SKILL.md").write_text(
        "---\nname: Alpha\ndescription: Alpha guide\n---\n# Alpha\n\nUse <TOKEN>.",
        encoding="utf-8",
    )
    (root / "alpha" / "adapter.py").write_text("raise RuntimeError('unused')", encoding="utf-8")
    (root / "beta").mkdir()
    (root / "beta" / "SKILL.md").write_text(
        "---\nname: Beta\ndescription: Beta guide\n---\n# Beta\n\nList challenges.",
        encoding="utf-8",
    )
    monkeypatch.setattr(platform_docs, "_ROOT", root.resolve())
    service = PlatformSkillService(
        repository=MemoryPlatformSkillRepository(),
        ops_root=tmp_path / "ops",
        session_checker=lambda session_id: (
            {"id": session_id} if session_id in {SESSION_A, SESSION_B} else None
        ),
    )
    return SimpleNamespace(platform_skill_service=service)


def test_tool_catalogue_exposes_only_document_skill_tools_and_closed_schemas():
    catalogue = {item["name"]: item for item in tool_definitions()}
    skill_tools = {name for name in catalogue if name.startswith("platform_skill_")}
    assert skill_tools == {
        "platform_skill_list",
        "platform_skill_read",
        "platform_skill_refresh",
        "platform_skill_draft_write",
        "platform_skill_draft_read",
        "platform_skill_draft_publish",
        "platform_skill_delete",
    }
    assert "host_exec" not in catalogue
    assert not any(
        word in name for name in skill_tools for word in ("validate", "preview", "execute", "bind")
    )
    for item in catalogue.values():
        schema = item["parameters"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False


def test_platform_skill_list_and_read_run_through_the_controlled_executor(skill_state):
    executor = OpsToolExecutor(skill_state)

    listed = executor.execute("platform_skill_list", {}, session_id=SESSION_A, owner=OWNER_A)
    assert listed["ok"] is True
    assert [item["id"] for item in listed["skills"]] == ["alpha", "beta"]

    read = executor.execute(
        "platform_skill_read", {"skill_id": "alpha"}, session_id=SESSION_A, owner=OWNER_A
    )
    assert read["ok"] is True
    assert read["skill"]["name"] == "Alpha"
    assert read["skill"]["content"] == "# Alpha\n\nUse <TOKEN>."


def test_unknown_platform_skill_is_reported_instead_of_breaking_the_turn(skill_state):
    result = execute_platform_skill_tool(
        "platform_skill_read",
        {"skill_id": "missing"},
        state=skill_state,
        session_id=SESSION_A,
        owner=OWNER_A,
    )
    assert result["ok"] is False
    assert result["status"] == 404
    assert "missing" in result["error"]
    assert result["errors"] == []


def test_removed_skill_execution_names_are_not_claimed_or_dispatched(skill_state):
    for name in ("host_exec", "platform_skill_draft_validate", "platform_skill_preview"):
        assert execute_platform_skill_tool(
            name, {}, state=skill_state, session_id=SESSION_A, owner=OWNER_A
        ) is None
        with pytest.raises(OpsToolError, match="unknown IPC tool"):
            OpsToolExecutor(skill_state).execute(name, {})


def test_skill_draft_publish_reuses_markdown_across_sessions_for_same_owner(skill_state, tmp_path):
    executor = OpsToolExecutor(skill_state)
    draft = "---\nname: Acme\ndescription: Acme guide\n---\n# Acme\n\nUse <TOKEN>."

    written = executor.execute(
        "platform_skill_draft_write",
        {"skill_id": "acme", "content": draft},
        session_id=SESSION_A,
        owner=OWNER_A,
    )
    assert written["ok"] is True
    draft_dir = tmp_path / "ops" / "workspace" / "sessions" / SESSION_A / "platform-skills" / "acme"
    assert [path.name for path in draft_dir.iterdir()] == ["SKILL.md"]

    published = executor.execute(
        "platform_skill_draft_publish",
        {"skill_id": "acme"},
        session_id=SESSION_A,
        owner=OWNER_A,
    )
    assert published["ok"] is True
    assert published["published"]["published"] is True

    reused = executor.execute(
        "platform_skill_read", {"skill_id": "acme"}, session_id=SESSION_B, owner=OWNER_A
    )
    assert reused["ok"] is True
    assert reused["skill"]["content"] == "# Acme\n\nUse <TOKEN>."

    other_owner = executor.execute(
        "platform_skill_list", {}, session_id=SESSION_B, owner=OWNER_B
    )
    assert [item["id"] for item in other_owner["skills"]] == ["alpha", "beta"]
    hidden = executor.execute(
        "platform_skill_read", {"skill_id": "acme"}, session_id=SESSION_B, owner=OWNER_B
    )
    assert hidden["ok"] is False
    assert hidden["status"] == 404


# --- Task sandbox command policy ------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "cat /workspace/shared/notes.txt",
        "python3 -c 'print(1)'",
        "ls /tmp",
    ],
)
def test_task_sandbox_exec_allows_container_commands(monkeypatch, command):
    executor = object.__new__(OpsToolExecutor)
    attached = {}

    def fake_sandbox(project_id):
        attached["project_id"] = project_id
        raise OpsToolError("stop after the policy check")

    monkeypatch.setattr(executor, "_task_sandbox", fake_sandbox, raising=False)
    with pytest.raises(OpsToolError, match="stop after the policy check"):
        executor.task_sandbox_exec("proj_001", command, 30)
    assert attached["project_id"] == "proj_001"


@pytest.mark.parametrize(
    "command",
    [
        "cat D:/Desktop/IPC_CTFAgent/.qa-artifacts/run/ISCTF2025-WriteUp.pdf",
        "/d/Language/Python314/python solve.py",
        "chroot /host /bin/bash -lc id",
    ],
)
def test_task_sandbox_exec_refuses_host_paths(monkeypatch, command):
    executor = object.__new__(OpsToolExecutor)

    def fail(project_id):
        raise AssertionError("the sandbox must not be attached for a blocked command")

    monkeypatch.setattr(executor, "_task_sandbox", fail, raising=False)
    with pytest.raises(OpsToolError, match="stay inside the container"):
        executor.task_sandbox_exec("proj_001", command, 30)


# --- Attachment uploads ---------------------------------------------------


class _UploadsRoot:
    def __init__(self, root: Path) -> None:
        self.root = root


class _UploadService:
    def __init__(self, root: Path) -> None:
        self.store = _UploadsRoot(root)


class _Sandbox:
    def __init__(self) -> None:
        self.published: list[Path] = []

    def publish(self, paths) -> int:
        self.published.extend(Path(p) for p in paths)
        return len(self.published)


class _State:
    def __init__(self, root: Path, projects: Path) -> None:
        self.ops_agent_service = _UploadService(root)
        self._projects = projects

    def attachments_dir(self, project_id: str) -> Path:
        target = self._projects / project_id / "attachments"
        target.mkdir(parents=True, exist_ok=True)
        return target


def test_prompt_context_names_the_publish_tool_for_binary_uploads(tmp_path):
    store = OpsAttachmentStore(tmp_path)
    saved = store.save(io.BytesIO(b"PK\x03\x04handout"), filename="gitq_handout.zip")

    context = store.prompt_context([str(saved["id"])])

    assert saved["id"] in context
    assert "gitq_handout.zip" in context
    assert "publish_upload" in context
    assert "ATTACHED DOCUMENT" in context


def test_publish_upload_writes_the_project_copy_and_the_sandbox(tmp_path):
    root = tmp_path / "ops-agent"
    store = OpsAttachmentStore(root)
    saved = store.save(io.BytesIO(b"PK\x03\x04handout"), filename="gitq_handout.zip")
    state = _State(root, tmp_path / "projects")
    executor = OpsToolExecutor(state)
    sandbox = _Sandbox()
    executor._task_sandbox = lambda project_id: sandbox

    result = executor.publish_upload(str(saved["id"]), "proj_753")

    assert result["sandbox_path"] == "/workspace/attachments/gitq_handout.zip"
    assert result["copied_into_container"] is True
    assert result["bytes"] == len(b"PK\x03\x04handout")
    project_copy = tmp_path / "projects" / "proj_753" / "attachments" / "gitq_handout.zip"
    assert project_copy.read_bytes() == b"PK\x03\x04handout"
    assert [path.name for path in sandbox.published] == ["gitq_handout.zip"]


def test_publish_upload_rejects_an_unknown_id(tmp_path):
    executor = OpsToolExecutor(_State(tmp_path / "ops-agent", tmp_path / "projects"))
    executor._task_sandbox = lambda project_id: _Sandbox()

    with pytest.raises(OpsToolError, match="unknown upload"):
        executor.publish_upload("upload_" + "0" * 24, "proj_753")
