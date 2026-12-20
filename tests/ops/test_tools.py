"""Ops backend units that need no app.  

The tool executor (sandbox command policy, attachment publishing), the
platform-workflow context it builds on, and the store SQL bindings underneath
are exercised with hand-rolled fakes: no FastAPI client, container or database.
"""

from __future__ import annotations

import io
import json
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

from backend.ops.attachments import OpsAttachmentStore
from backend.ops.models import PlatformWorkflowSpec
from backend.ops.service import OpsAgentService
from backend.ops.store import OpsStore
from backend.ops.tools import OpsToolError, OpsToolExecutor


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


# --- Selected platform workflow -------------------------------------------


class _WorkflowStore:
    def __init__(self, workflow=None):
        self._workflow = workflow

    def get_workflow(self, workflow_id):
        if self._workflow is None or workflow_id != "wf_selected":
            raise KeyError(workflow_id)
        return self._workflow


def _service(workflow=None) -> OpsAgentService:
    service = object.__new__(OpsAgentService)
    service.store = _WorkflowStore(workflow)
    return service


_WORKFLOW = {
    "name": "ISCTF2025 game 32",
    "status": "confirmed",
    "spec": {
        "challenges": {"list_url": "https://example.test/api/Game/32/Challenges"},
        "submit": {"method": "POST", "url": "https://example.test/api/submit"},
    },
}


@pytest.mark.parametrize("workflow_id", [None, ""])
def test_no_selected_workflow_means_adapt_a_new_platform(workflow_id):
    assert _service(_WORKFLOW)._workflow_context(workflow_id) == ""


def test_unknown_workflow_is_ignored_rather_than_failing_the_turn():
    assert _service(_WORKFLOW)._workflow_context("wf_missing") == ""


def test_selected_workflow_is_described_and_asks_only_for_the_remainder():
    context = _service(_WORKFLOW)._workflow_context("wf_selected")
    assert "SELECTED PLATFORM WORKFLOW" in context
    assert "wf_selected" in context
    assert "ISCTF2025 game 32" in context
    assert "https://example.test/api/Game/32/Challenges" in context
    assert "POST https://example.test/api/submit" in context
    assert "Build on this existing configuration" in context
    assert "ipc_question" in context


def test_selected_workflow_without_a_submit_endpoint_still_renders():
    workflow = {"name": "list only", "status": "draft", "spec": {"challenges": {}}}
    context = _service(workflow)._workflow_context("wf_selected")
    assert "list only" in context
    assert "submit:" not in context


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
