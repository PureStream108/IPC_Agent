"""HTTP routes for Ops dispatch previews and confirmations."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from backend.api.deps import get_state
from backend.ops.dispatch import (
    WORKSPACE_COOKIE,
    DispatchError,
    DispatchForbidden,
    DispatchService,
    _as_message_id,
)

router = APIRouter(prefix="/api/ops", tags=["ops-dispatches"])


def _owner(request: Request) -> str:
    return (request.cookies.get(WORKSPACE_COOKIE) or "").strip()


def _error(exc: Exception) -> JSONResponse:
    status = getattr(exc, "status_code", 500)
    return JSONResponse(status_code=status, content={"ok": False, "error": str(exc)})


async def _body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise DispatchError("invalid JSON body") from exc
    if not isinstance(data, dict):
        raise DispatchError("JSON body must be an object")
    return data


@router.get("/sessions/{session_id}/dispatches")
def list_session_dispatches(session_id: str, request: Request, state=Depends(get_state)):
    try:
        owner = _owner(request)
        if not owner:
            raise DispatchForbidden("workspace cookie is required")
        return DispatchService(state).list_for_session(session_id, owner=owner, strict_owner=True)
    except DispatchError as exc:
        return _error(exc)


@router.get("/dispatches/{dispatch_id}")
def get_dispatch(dispatch_id: str, request: Request, state=Depends(get_state)):
    try:
        owner = _owner(request)
        if not owner:
            raise DispatchForbidden("workspace cookie is required")
        view = DispatchService(state).get(dispatch_id, owner=owner, strict_owner=True)
        return {"ok": True, "dispatch": view}
    except DispatchError as exc:
        return _error(exc)


@router.post("/dispatches/{dispatch_id}/reject")
async def reject_dispatch(dispatch_id: str, request: Request, state=Depends(get_state)):
    try:
        owner = _owner(request)
        if not owner:
            raise DispatchForbidden("workspace cookie is required")
        body = await _body(request)
        unknown = sorted(set(body) - {"reason", "message_id"})
        if unknown:
            raise DispatchError("unexpected field(s): " + ", ".join(unknown))
        reason = body.get("reason", "")
        if reason is not None and not isinstance(reason, str):
            raise DispatchError("reason must be a string")
        view = DispatchService(state).reject(
            dispatch_id,
            owner=owner,
            message_id=_as_message_id(body.get("message_id")),
            reason=reason or "",
            actor="ops-console",
            strict_owner=True,
        )
        return {"ok": True, "dispatch": view}
    except DispatchError as exc:
        return _error(exc)
