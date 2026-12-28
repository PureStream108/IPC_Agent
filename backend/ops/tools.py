from __future__ import annotations

import copy
import io
import json
import re
from pathlib import Path
from typing import Any

from backend.projects import store as project_store
from backend.ops.attachments import UPLOAD_ID_RE, OpsAttachmentStore
from backend.sandbox.guard import command_guard


class OpsToolError(RuntimeError):
    """A tool call was invalid or could not be completed."""


_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_ATTACHMENT_NAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")
_ACTIVE_PROJECT_STATES = {"running", "flag_found"}
_OPS_MEMBER = "ops-agent"
_MAX_COMMAND_LENGTH = 32_000
_MAX_OUTPUT_LENGTH = 16_000


_BASE_TOOL_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "name": "question",
        "description": "Ask the operator for missing information or a decision. Stop the dependent operation until answered; reuse the same operation_key when resuming. Never ask for passwords or tokens in chat.",
        "parameters": {
            "type": "object",
            "properties": {
                "operation_key": {"type": "string"},
                "title": {"type": "string"},
                "options": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["operation_key", "title"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_list",
        "description": "List files in the current IPC session workspace.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "workspace_read",
        "description": "Read a UTF-8 text file from the current IPC session workspace.",
        "parameters": {
            "type": "object",
            "properties": {"file_id": {"type": "string"}},
            "required": ["file_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_write",
        "description": "Create a text file in the current IPC session workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["filename", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_delete",
        "description": "Delete a file from the current IPC session workspace.",
        "parameters": {
            "type": "object",
            "properties": {"file_id": {"type": "string"}},
            "required": ["file_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_task_sandboxes",
        "description": "List CTF projects and whether their task sandbox is active.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "publish_upload",
        "description": (
            "Copy one operator chat upload into a project's task sandbox at "
            "/workspace/attachments/<filename>. Use this before reading a binary or "
            "zip attachment: uploads live in the app, so no task container can see "
            "them until they are published here."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "upload_id": {"type": "string"},
                "project_id": {"type": "string"},
                "name": {
                    "type": "string",
                    "description": "Optional destination filename; defaults to the uploaded name.",
                },
            },
            "required": ["upload_id", "project_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "task_sandbox_health",
        "description": "Run a harmless health probe inside an active task container.",
        "parameters": {
            "type": "object",
            "properties": {"project_id": {"type": "string"}},
            "required": ["project_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "task_sandbox_exec",
        "description": (
            "Execute a command as the task-container user in the active CTF task "
            "workspace. Use this for challenge files and task-image tools."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "command": {"type": "string", "maxLength": _MAX_COMMAND_LENGTH},
                "timeout": {"type": "integer", "minimum": 1, "maximum": 120},
            },
            "required": ["project_id", "command"],
            "additionalProperties": False,
        },
    },
)


def tool_definitions() -> list[dict[str, Any]]:
    """Return a detached, JSON-safe copy of the IPC tool catalogue."""
    definitions = list(_BASE_TOOL_DEFINITIONS)
    from backend.ops.browser_tools import browser_tool_definitions
    from backend.ops.dispatch import dispatch_tool_definitions
    from backend.ops.management import management_tool_definitions
    from backend.platform_skills.tools import platform_skill_tool_definitions

    definitions.extend(platform_skill_tool_definitions())
    definitions.extend(browser_tool_definitions())
    definitions.extend(management_tool_definitions())
    definitions.extend(dispatch_tool_definitions())
    return copy.deepcopy(definitions)


def tool_prompt() -> str:
    return json.dumps(tool_definitions(), ensure_ascii=False, separators=(",", ":"))


class OpsToolExecutor:
    """Execute IPC tools without host access."""

    def __init__(self, state) -> None:
        self.state = state

    def catalog(self) -> list[dict[str, Any]]:
        return tool_definitions()

    def execute(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        owner: str = "",
        last_assistant_message_id: int | None = None,
    ) -> dict[str, Any]:
        args = arguments or {}
        if not isinstance(args, dict):
            raise OpsToolError("tool arguments must be an object")
        if name == "question":
            from backend.ops.questions import QuestionStore
            if not session_id:
                raise OpsToolError("question requires a conversation session")
            try:
                return QuestionStore(self.state).create(session_id=session_id, **args)
            except (ValueError, TypeError, RuntimeError) as exc:
                raise OpsToolError(str(exc)) from exc
        if name.startswith("workspace_"):
            return self._workspace_tool(name, args, session_id or "", owner)
        providers = (
            ("backend.platform_skills.tools", "execute_platform_skill_tool"),
            ("backend.ops.browser_tools", "execute_browser_tool"),
            ("backend.ops.management", "execute_management_tool"),
            ("backend.ops.dispatch", "execute_dispatch_tool"),
        )
        for module_name, function_name in providers:
            module = __import__(module_name, fromlist=[function_name])
            provider = getattr(module, function_name)
            kwargs = {
                "state": self.state,
                "session_id": session_id or "",
                "owner": owner,
            }
            if function_name == "execute_dispatch_tool":
                kwargs["last_assistant_message_id"] = last_assistant_message_id
            try:
                result = provider(name, args, **kwargs)
            except (ValueError, TypeError, RuntimeError) as exc:
                raise OpsToolError(str(exc)) from exc
            if result is not None:
                return result
        handlers = {
            "list_task_sandboxes": self.list_task_sandboxes,
            "task_sandbox_health": self.task_sandbox_health,
            "task_sandbox_exec": self.task_sandbox_exec,
            "publish_upload": self.publish_upload,
        }
        handler = handlers.get(name)
        if handler is None:
            raise OpsToolError(f"unknown IPC tool: {name}")
        try:
            return handler(**args)
        except TypeError as exc:
            raise OpsToolError(f"invalid arguments for {name}: {exc}") from exc

    def _workspace_tool(
        self, name: str, args: dict[str, Any], session_id: str, owner: str
    ) -> dict[str, Any]:
        from backend.ops.store import OpsStore
        from backend.ops.workspace import Workspace

        if not session_id:
            raise OpsToolError(f"{name} requires a conversation session")
        if not owner:
            raise OpsToolError("workspace requires the browser workspace owner")
        try:
            workspace = Workspace(OpsStore(self.state.root, self.state.db), session_id, owner)
            if name == "workspace_list":
                return {"ok": True, "files": workspace.files()}
            if name == "workspace_read":
                if set(args) != {"file_id"}:
                    raise OpsToolError("workspace_read accepts only file_id")
                info, data = workspace.read(str(args.get("file_id") or ""))
                if len(data) > 250_000:
                    raise OpsToolError("workspace file is too large to read as text")
                return {"ok": True, "file": info, "text": data.decode("utf-8", "replace")}
            if name == "workspace_write":
                if set(args) != {"filename", "content"}:
                    raise OpsToolError("workspace_write accepts filename and content")
                content = args.get("content")
                if not isinstance(content, str):
                    raise OpsToolError("content must be a string")
                data = content.encode("utf-8")
                if len(data) > 1_000_000:
                    raise OpsToolError("workspace_write text is limited to 1 MB")
                info = workspace.save(str(args.get("filename") or ""), io.BytesIO(data))
                return {"ok": True, "file": info}
            if name == "workspace_delete":
                if set(args) != {"file_id"}:
                    raise OpsToolError("workspace_delete accepts only file_id")
                workspace.remove(str(args.get("file_id") or ""))
                return {"ok": True}
        except OpsToolError:
            raise
        except KeyError as exc:
            raise OpsToolError(f"workspace item not found: {exc}") from exc
        except (PermissionError, ValueError, OSError) as exc:
            raise OpsToolError(str(exc)) from exc
        raise OpsToolError(f"unknown workspace tool: {name}")

    def list_task_sandboxes(self) -> dict[str, Any]:
        active = set(self.state.pool.active_projects())
        with self.state.db.connect() as connection:
            rows = connection.execute(
                "SELECT id, title, category, status, runtime_phase, runtime_error, updated_at "
                "FROM projects ORDER BY updated_at DESC LIMIT 100"
            ).fetchall()
        return {
            "projects": [
                {
                    "project_id": row["id"],
                    "title": row["title"],
                    "category": row["category"],
                    "status": row["status"],
                    "phase": row["runtime_phase"],
                    "error": row["runtime_error"],
                    "sandbox_active": row["id"] in active,
                    "updated_at": row["updated_at"],
                }
                for row in rows
            ]
        }

    def task_sandbox_health(self, project_id: str) -> dict[str, Any]:
        sandbox = self._task_sandbox(project_id)
        result = sandbox.exec(
            "printf '%s\\n' __IPC_TASK_SANDBOX_OK__; "
            "printf 'workdir=%s\\n' \"$PWD\"; "
            "command -v bash || true; command -v python3 || true; command -v timeout || true",
            timeout=15,
        )
        return self._exec_result(result, sandbox=sandbox, project_id=project_id)

    def task_sandbox_exec(
        self,
        project_id: str,
        command: str,
        timeout: int = 60,
    ) -> dict[str, Any]:
        command, timeout = _validate_command(command, timeout)
        decision = command_guard.check(command, kind="bash")
        if decision.blocked:
            raise OpsToolError(
                f"task sandbox commands must stay inside the container: {decision.reason}"
            )
        sandbox = self._task_sandbox(project_id)
        result = sandbox.exec(command, timeout=timeout)
        return self._exec_result(result, sandbox=sandbox, project_id=project_id)

    def publish_upload(
        self, upload_id: str, project_id: str, name: str = ""
    ) -> dict[str, Any]:
        """Copy one operator upload into a project's task sandbox."""

        if not isinstance(upload_id, str) or not upload_id.strip():
            raise OpsToolError("upload_id is required")
        upload_id = upload_id.strip()
        if not UPLOAD_ID_RE.fullmatch(upload_id):
            raise OpsToolError("upload_id must look like upload_<24 hex characters>")
        sandbox = self._task_sandbox(project_id)
        service = getattr(self.state, "ops_agent_service", None)
        if service is None:
            raise OpsToolError("the ops service is not running")
        store = OpsAttachmentStore(service.store.root)
        try:
            metadata = store.metadata(upload_id)
        except KeyError as exc:
            raise OpsToolError(f"unknown upload: {upload_id}") from exc
        source = store.root / f"{upload_id}.bin"
        if not source.is_file():
            raise OpsToolError(f"upload {upload_id} has no stored bytes")
        filename = _attachment_name(name or str(metadata.get("filename") or ""))
        target = Path(self.state.attachments_dir(project_id)) / filename
        data = source.read_bytes()
        target.write_bytes(data)
        copied = sandbox.publish([target])
        return {
            "ok": True,
            "upload_id": upload_id,
            "project_id": project_id,
            "filename": filename,
            "bytes": len(data),
            "sandbox_path": f"/workspace/attachments/{filename}",
            "copied_into_container": copied > 0,
        }

    def _task_sandbox(self, project_id: str):
        if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
            raise OpsToolError("project_id must be a simple project identifier")
        with self.state.db.connect() as connection:
            row = project_store.get_project_row(connection, project_id)
        if row is None:
            raise OpsToolError(f"project not found: {project_id}")
        if row["status"] not in _ACTIVE_PROJECT_STATES:
            raise OpsToolError(
                f"project {project_id} is {row['status']}; start the project before using its task sandbox"
            )
        if project_id not in set(self.state.pool.active_projects()):
            raise OpsToolError(
                f"task sandbox for {project_id} is not active; start or resume the project first"
            )
        try:
            return self.state.pool.get(project_id, _OPS_MEMBER)
        except Exception as exc:
            raise OpsToolError(
                f"could not attach to task sandbox {project_id}: {type(exc).__name__}: {exc}"
            ) from exc

    @staticmethod
    def _exec_result(result, *, sandbox, project_id: str) -> dict[str, Any]:
        return {
            "ok": result.ok,
            "project_id": project_id,
            "sandbox": sandbox.name,
            "workdir": getattr(sandbox, "workdir", ""),
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "stdout": _clip(result.stdout),
            "stderr": _clip(result.stderr),
        }


def _attachment_name(value: str) -> str:
    name = Path(str(value or "attachment")).name
    name = _ATTACHMENT_NAME_RE.sub("_", name).strip(" .")[:160]
    return name or "attachment"


def _validate_command(command: str, timeout: int) -> tuple[str, int]:
    if not isinstance(command, str) or not command.strip():
        raise OpsToolError("command must be a non-empty string")
    if "\x00" in command:
        raise OpsToolError("command cannot contain NUL bytes")
    if len(command) > _MAX_COMMAND_LENGTH:
        raise OpsToolError(f"command is limited to {_MAX_COMMAND_LENGTH} characters")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 120:
        raise OpsToolError("timeout must be an integer between 1 and 120 seconds")
    return command, timeout


def _clip(value: str) -> str:
    if len(value) <= _MAX_OUTPUT_LENGTH:
        return value
    return value[:_MAX_OUTPUT_LENGTH] + f"\n[output clipped at {_MAX_OUTPUT_LENGTH} characters]"
