from __future__ import annotations

import json
import secrets
import threading
from typing import Any, Literal
from urllib.parse import quote

import requests
from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.api.deps import get_state
from backend.core.config import ApiFormat, ApiSurface, SelectedReasoningEffort
from backend.core.state import AppState
from backend.ops.attachments import MAX_UPLOAD_BYTES, OpsAttachmentStore
from backend.ops.network import NetworkPolicyError
from backend.ops.service import (
    OpsAgentBusy,
    OpsAgentNotConfigured,
    OpsAgentService,
    OpsAgentUpstreamError,
)
from backend.ops.workspace import Workspace

router = APIRouter(prefix="/api/ops", tags=["ipc-agent"])
_SERVICE_LOCK = threading.Lock()


class OpsConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_format: ApiFormat | None = None
    api_surface: ApiSurface | None = None
    reasoning_effort: SelectedReasoningEffort | None = None
    api_key: str | None = Field(default=None, max_length=16_384)
    base_url: str | None = Field(default=None, max_length=2048)
    model: str | None = Field(default=None, max_length=256)


class ConversationOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    model: str = Field(default="", max_length=256, pattern=r"^[^\x00-\x1f\x7f]*$")
    mode: Literal["default", "chat", "plan"] = "default"


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=20_000)
    options: ConversationOptions | None = None
    session_id: str | None = Field(default=None, pattern=r"^ops_[a-f0-9]{16}$")
    secrets: dict[str, str] = Field(default_factory=dict)
    attachments: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("attachments")
    @classmethod
    def validate_attachments(cls, values: list[str]) -> list[str]:
        if any(not isinstance(value, str) or not value.startswith("upload_") for value in values):
            raise ValueError("invalid attachment id")
        return values


class SessionTitle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=80)


class CompactRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instructions: str = Field(default="", max_length=2_000)
    options: ConversationOptions | None = None


class ChatInterruptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(pattern=r"^ops_[a-f0-9]{16}$")
    run_id: str = Field(pattern=r"^run_[A-Za-z0-9_-]{8,128}$")


_GET_STATE_DEPENDENCY = Depends(get_state)


def get_ops_service(state: AppState = _GET_STATE_DEPENDENCY) -> OpsAgentService:
    service = getattr(state, "ops_agent_service", None)
    if service is not None:
        return service
    with _SERVICE_LOCK:
        service = getattr(state, "ops_agent_service", None)
        if service is None:
            service = OpsAgentService(state)
            state.ops_agent_service = service
    return service


_GET_OPS_SERVICE_DEPENDENCY = Depends(get_ops_service)
_REQUIRED_UPLOAD_FILE = File(...)
_WORKSPACE_COOKIE = "ipc_workspace"


def _set_workspace_cookie(response, request: Request, owner: str) -> None:
    response.set_cookie(
        _WORKSPACE_COOKIE,
        owner,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        path="/api/ops",
        max_age=365 * 86400,
    )


def _workspace_owner(request: Request, response: Any = None) -> str:
    if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
        raise HTTPException(403, "Use this site's own workspace")
    owner = request.cookies.get(_WORKSPACE_COOKIE, "")
    if not owner:
        owner = secrets.token_urlsafe(32)
    if response is not None:
        _set_workspace_cookie(response, request, owner)
    return owner


@router.get("/config")
def get_config(service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY):
    return service.config_view()


@router.put("/config")
def update_config(body: OpsConfigUpdate, service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY):
    return _call(service.update_config, **body.model_dump(exclude_unset=True))


@router.post("/config/health")
def health(service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY):
    return _call(service.health)


@router.get("/tools")
def tools(service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY):
    return {"tools": service.tool_catalog()}


@router.get("/context")
def ops_context(
    response: Response,
    session_id: str | None = None,
    model: str = "",
    service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY,
):
    response.headers["Cache-Control"] = "private, no-store"
    return _call(service.context_status, session_id, model[:256])


@router.get("/sessions/{session_id}/export")
def export_conversation(session_id: str, service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY):
    archive = _call(service.store.export_conversation, session_id)

    def chunks():
        with archive:
            while chunk := archive.read(65536):
                yield chunk

    return StreamingResponse(chunks(), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{session_id}.zip"',
        "Cache-Control": "private, no-store",
    })


@router.get("/sessions/{session_id}/summary")
def session_summary(session_id: str, service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY):
    return _call(service.store.summary, session_id)


@router.get("/sessions")
def list_sessions(service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY):
    return {"sessions": service.list_sessions()}


@router.post("/sessions", status_code=201)
def create_session(service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY):
    return _call(service.store.create_session, "New conversation")


@router.patch("/sessions/{session_id}")
def rename_session(session_id: str, body: SessionTitle, service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY):
    return _call(service.store.rename_session, session_id, body.title)


@router.get("/sessions/{session_id}/workspace")
def workspace_files(
    session_id: str,
    request: Request,
    response: Response,
    service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY,
):
    workspace = _call(Workspace, service.store, session_id, _workspace_owner(request, response))
    return {"files": _call(workspace.files)}


@router.post("/sessions/{session_id}/workspace", status_code=201)
def import_workspace_file(
    session_id: str,
    request: Request,
    response: Response,
    file: UploadFile = _REQUIRED_UPLOAD_FILE,
    service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY,
):
    workspace = _call(Workspace, service.store, session_id, _workspace_owner(request, response))
    return _call(workspace.save, file.filename or "", file.file)


@router.get("/sessions/{session_id}/workspace/{file_id}")
def download_workspace_file(
    session_id: str,
    file_id: str,
    request: Request,
    response: Response,
    service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY,
):
    workspace = _call(Workspace, service.store, session_id, _workspace_owner(request, response))
    info, data = _call(workspace.read, file_id)
    return Response(data, media_type="application/octet-stream", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(info["name"], safe=""),
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    })


@router.delete("/sessions/{session_id}/workspace/{file_id}", status_code=204)
def delete_workspace_file(
    session_id: str,
    file_id: str,
    request: Request,
    response: Response,
    service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY,
):
    workspace = _call(Workspace, service.store, session_id, _workspace_owner(request, response))
    _call(workspace.remove, file_id)
    return Response(status_code=204)


@router.get("/sessions/{session_id}")
def get_session(session_id: str, service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY):
    return _call(service.session_view, session_id)


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_session(
    session_id: str,
    request: Request,
    response: Response,
    service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY,
):
    try:
        deleted = service.delete_session(session_id, owner=_workspace_owner(request, response))
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not deleted:
        raise HTTPException(404, "IPC session not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/chat")
def chat(
    body: ChatRequest,
    request: Request,
    response: Response,
    service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY,
):
    return _call(
        service.chat,
        message=body.message,
        session_id=body.session_id,
        secrets_values=body.secrets,
        attachments=body.attachments,
        owner=_workspace_owner(request, response),
        **({"options": body.options.model_dump()} if body.options else {}),
    )


@router.post("/chat/stream")
def chat_stream(
    body: ChatRequest,
    request: Request,
    service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY,
):
    owner = _workspace_owner(request)

    def events():
        for event in service.chat_stream(
            message=body.message,
            session_id=body.session_id,
            secrets_values=body.secrets,
            attachments=body.attachments,
            owner=owner,
            **({"options": body.options.model_dump()} if body.options else {}),
        ):
            yield json.dumps(event, ensure_ascii=False) + "\n"

    streaming = StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"},
    )
    _set_workspace_cookie(streaming, request, owner)
    return streaming


@router.post("/uploads")
async def upload_attachment(
    file: UploadFile = _REQUIRED_UPLOAD_FILE,
    service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY,
):
    """Upload a file the next IPC message may inspect or publish."""
    if not file.filename:
        raise HTTPException(400, "attachment filename is required")
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"attachment exceeds {MAX_UPLOAD_BYTES} bytes")
    try:
        result = OpsAttachmentStore(service.store.root).save(
            file.file,
            filename=file.filename,
            content_type=file.content_type or "",
        )
    except ValueError as exc:
        raise HTTPException(413, str(exc)) from exc
    return result


@router.post("/sessions/{session_id}/compact")
def compact_session(
    session_id: str,
    request: Request,
    response: Response,
    body: CompactRequest | None = None,
    service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY,
):
    """Summarize this conversation now as a manual compaction."""
    return _call(
        service.compact_session,
        session_id=session_id,
        owner=_workspace_owner(request, response),
        instructions=(body.instructions if body else ""),
        **({"options": body.options.model_dump()} if body and body.options else {}),
    )


@router.post("/chat/interrupt")
def interrupt_chat(body: ChatInterruptRequest, service: OpsAgentService = _GET_OPS_SERVICE_DEPENDENCY):
    return _call(service.interrupt_chat, session_id=body.session_id, run_id=body.run_id)


def _call(function, *args: Any, **kwargs: Any):
    try:
        return function(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(404, "IPC resource not found") from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except OpsAgentBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    except OpsAgentNotConfigured as exc:
        raise HTTPException(409, str(exc)) from exc
    except OpsAgentUpstreamError as exc:
        raise HTTPException(502, str(exc)) from exc
    except NetworkPolicyError as exc:
        raise HTTPException(400, str(exc)) from exc
    except requests.RequestException as exc:
        raise HTTPException(502, f"IPC network request failed: {exc}") from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
