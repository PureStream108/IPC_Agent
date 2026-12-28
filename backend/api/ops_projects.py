"""Controlled HTTP routes for project and ops management."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from backend.api.deps import get_state
from backend.ops import management
from backend.ops.dispatch import WORKSPACE_COOKIE
from backend.ops.management import ManagementError

router = APIRouter(prefix="/api/ops", tags=["ops-projects"])
ACTOR = "ops-console"


def _owner(request: Request) -> str:
    owner = (request.cookies.get(WORKSPACE_COOKIE) or "").strip()
    if not owner:
        raise ManagementError("workspace cookie is required", 403)
    return owner


def _error(exc: ManagementError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"ok": False, "error": str(exc)})


async def _body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ManagementError("invalid JSON body") from exc
    if not isinstance(data, dict):
        raise ManagementError("JSON body must be an object")
    return data


def _audit_session(request: Request) -> str:
    return (request.headers.get("x-ops-session") or "").strip()[:120]


def _split_session(body: dict[str, Any]) -> tuple[dict[str, Any], str]:
    payload = dict(body)
    session_id = payload.pop("session_id", "")
    if session_id is None:
        session_id = ""
    if not isinstance(session_id, str):
        raise ManagementError("session_id must be a string")
    return payload, session_id.strip()[:120]


def _action(request: Request, state, action: str, project_id: str):
    payload = {"project_id": project_id}
    session_id = _audit_session(request)
    if action == "enqueue":
        return management.project_enqueue(state, payload, actor=ACTOR, session_id=session_id)
    if action == "pause":
        return management.project_pause(state, payload, actor=ACTOR, session_id=session_id)
    if action == "resume":
        return management.project_resume(state, payload, actor=ACTOR, session_id=session_id)
    if action == "stop":
        return management.project_stop(state, payload, actor=ACTOR, session_id=session_id)
    return management.project_requeue(state, payload, actor=ACTOR, session_id=session_id)


@router.get("/projects")
def list_projects(
    request: Request,
    state=Depends(get_state),
    category: str | None = None,
    status: str | None = None,
    tag: str | None = None,
    group: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
):
    try:
        _owner(request)
        args: dict[str, Any] = {}
        for name, value in (("category", category), ("status", status), ("tag", tag), ("group", group), ("limit", limit), ("offset", offset)):
            if value is not None:
                args[name] = value
        return management.project_list(state, args)
    except ManagementError as exc:
        return _error(exc)


@router.post("/projects")
async def create_project(request: Request, state=Depends(get_state)):
    try:
        _owner(request)
        body = await _body(request)
        payload, session_id = _split_session(body)
        return management.project_create(state, payload, actor=ACTOR, session_id=session_id)
    except ManagementError as exc:
        return _error(exc)


@router.get("/projects/{project_id}")
def get_project(project_id: str, request: Request, state=Depends(get_state)):
    try:
        _owner(request)
        return management.project_get(state, {"project_id": project_id})
    except ManagementError as exc:
        return _error(exc)


@router.post("/projects/{project_id}/enqueue")
def enqueue_project(project_id: str, request: Request, state=Depends(get_state)):
    try:
        _owner(request)
        return _action(request, state, "enqueue", project_id)
    except ManagementError as exc:
        return _error(exc)


@router.post("/projects/{project_id}/pause")
def pause_project(project_id: str, request: Request, state=Depends(get_state)):
    try:
        _owner(request)
        return _action(request, state, "pause", project_id)
    except ManagementError as exc:
        return _error(exc)


@router.post("/projects/{project_id}/resume")
def resume_project(project_id: str, request: Request, state=Depends(get_state)):
    try:
        _owner(request)
        return _action(request, state, "resume", project_id)
    except ManagementError as exc:
        return _error(exc)


@router.post("/projects/{project_id}/stop")
def stop_project(project_id: str, request: Request, state=Depends(get_state)):
    try:
        _owner(request)
        return _action(request, state, "stop", project_id)
    except ManagementError as exc:
        return _error(exc)


@router.post("/projects/{project_id}/requeue")
def requeue_project(project_id: str, request: Request, state=Depends(get_state)):
    try:
        _owner(request)
        return _action(request, state, "requeue", project_id)
    except ManagementError as exc:
        return _error(exc)


@router.patch("/projects/{project_id}/priority")
async def set_priority(project_id: str, request: Request, state=Depends(get_state)):
    try:
        _owner(request)
        body = await _body(request)
        payload, session_id = _split_session(body)
        payload["project_id"] = project_id
        return management.project_set_priority(state, payload, actor=ACTOR, session_id=session_id or _audit_session(request))
    except ManagementError as exc:
        return _error(exc)


@router.patch("/projects/{project_id}/tags")
async def set_tags(project_id: str, request: Request, state=Depends(get_state)):
    try:
        _owner(request)
        body = await _body(request)
        payload, session_id = _split_session(body)
        payload["project_id"] = project_id
        return management.project_set_tags(state, payload, actor=ACTOR, session_id=session_id or _audit_session(request))
    except ManagementError as exc:
        return _error(exc)


@router.get("/projects/{project_id}/members")
def project_members(project_id: str, request: Request, state=Depends(get_state)):
    try:
        _owner(request)
        return management.project_members(state, {"project_id": project_id})
    except ManagementError as exc:
        return _error(exc)


@router.get("/projects/{project_id}/logs")
def project_logs(
    project_id: str,
    request: Request,
    state=Depends(get_state),
    kind: str | None = None,
    limit: int | None = None,
):
    try:
        _owner(request)
        args: dict[str, Any] = {"project_id": project_id}
        if kind is not None:
            args["kind"] = kind
        if limit is not None:
            args["limit"] = limit
        return management.project_logs(state, args)
    except ManagementError as exc:
        return _error(exc)


@router.get("/projects/{project_id}/artifacts")
def project_artifacts(project_id: str, request: Request, state=Depends(get_state), limit: int | None = None):
    try:
        _owner(request)
        args: dict[str, Any] = {"project_id": project_id}
        if limit is not None:
            args["limit"] = limit
        return management.project_artifacts(state, args)
    except ManagementError as exc:
        return _error(exc)


@router.get("/queue")
def project_queue(request: Request, state=Depends(get_state)):
    try:
        _owner(request)
        return management.project_queue(state, {})
    except ManagementError as exc:
        return _error(exc)


@router.get("/settings")
def get_settings(request: Request, state=Depends(get_state)):
    try:
        _owner(request)
        return management.settings_get(state, {})
    except ManagementError as exc:
        return _error(exc)


@router.patch("/settings")
async def update_settings(request: Request, state=Depends(get_state)):
    try:
        _owner(request)
        body = await _body(request)
        payload, session_id = _split_session(body)
        return management.settings_update(state, payload, actor=ACTOR, session_id=session_id or _audit_session(request))
    except ManagementError as exc:
        return _error(exc)


@router.get("/workspace")
def ops_workspace(request: Request, state=Depends(get_state), session_id: str | None = None):
    try:
        owner = _owner(request)
        args = {"session_id": session_id} if session_id is not None else {}
        return management.ops_workspace(state, args, session_id=session_id or "", owner=owner)
    except ManagementError as exc:
        return _error(exc)


@router.get("/audit")
def list_audit(
    request: Request,
    state=Depends(get_state),
    limit: int | None = None,
    action: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
):
    try:
        _owner(request)
        args: dict[str, Any] = {}
        for name, value in (("limit", limit), ("action", action), ("target_type", target_type), ("target_id", target_id)):
            if value is not None:
                args[name] = value
        return management.list_audit(state, args)
    except ManagementError as exc:
        return _error(exc)
