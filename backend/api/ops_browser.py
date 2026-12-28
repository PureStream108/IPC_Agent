from __future__ import annotations

import json
import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from backend.api.deps import get_state
from backend.browser.errors import BrowserError
from backend.browser.service import MAX_RESULT_BYTES, BrowserService, get_browser_service
from backend.core.state import AppState

router = APIRouter(tags=["ipc-browser"])

_WORKSPACE_COOKIE = "ipc_workspace"
_SMALL_BODY_LIMIT = 16_384
_RESULT_BODY_LIMIT = MAX_RESULT_BYTES + 65_536
_GET_STATE_DEPENDENCY = Depends(get_state)


def _service(state: AppState = _GET_STATE_DEPENDENCY) -> BrowserService:
    return get_browser_service(state)


def _call(function: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return function(*args, **kwargs)
    except BrowserError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from None


def _seal(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"


def _set_workspace_cookie(response: Response, request: Request, owner: str) -> None:
    response.set_cookie(
        key=_WORKSPACE_COOKIE,
        value=owner,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        path="/api/ops",
        max_age=365 * 86_400,
    )


def _page_owner(request: Request, response: Response, *, create: bool) -> str:
    if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
        raise BrowserError(403, "forbidden", "Use the browser panel from IPC's own window.")
    owner = request.cookies.get(_WORKSPACE_COOKIE, "")
    if owner:
        return owner
    if not create:
        raise BrowserError(403, "owner_required", "Open the Edge browser panel in IPC first.")
    owner = secrets.token_urlsafe(32)
    _set_workspace_cookie(response, request, owner)
    return owner


def _extension_token(request: Request) -> str:
    return request.headers.get("x-ipc-browser-token", "")


async def _json_body(request: Request, limit: int) -> dict[str, Any]:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise BrowserError(413, "result_too_large", "The request body is too large.")
        except ValueError:
            raise BrowserError(400, "invalid_request", "Invalid Content-Length header.") from None
    raw = await request.body()
    if len(raw) > limit:
        raise BrowserError(413, "result_too_large", "The request body is too large.")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise BrowserError(400, "invalid_json", "A valid JSON body is required.") from None
    if not isinstance(data, dict):
        raise BrowserError(400, "invalid_json", "A JSON object is required.")
    return data


def _reject_extra_fields(data: dict[str, Any], allowed: set[str]) -> None:
    extra = sorted(set(data) - allowed)
    if extra:
        raise BrowserError(400, "invalid_request", "Unexpected field: " + str(extra[0]))


@router.get("/api/ops/sessions/{session_id}/browser/state")
def page_browser_state(
    session_id: str,
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    owner = _call(_page_owner, request, response, create=True)
    return _call(service.get_state, session_id, owner)


@router.post("/api/ops/sessions/{session_id}/browser/pair")
def page_browser_pair(
    session_id: str,
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    owner = _call(_page_owner, request, response, create=True)
    return _call(service.issue_pair_code, session_id, owner)


@router.post("/api/ops/sessions/{session_id}/browser/pause")
def page_browser_pause(
    session_id: str,
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    owner = _call(_page_owner, request, response, create=False)
    return _call(service.pause, session_id, owner)


@router.post("/api/ops/sessions/{session_id}/browser/resume")
def page_browser_resume(
    session_id: str,
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    owner = _call(_page_owner, request, response, create=False)
    return _call(service.resume, session_id, owner)


@router.post("/api/ops/sessions/{session_id}/browser/takeover")
def page_browser_takeover(
    session_id: str,
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    owner = _call(_page_owner, request, response, create=False)
    return _call(service.resume, session_id, owner, takeover=True)


@router.post("/api/ops/sessions/{session_id}/browser/revoke")
def page_browser_revoke(
    session_id: str,
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    owner = _call(_page_owner, request, response, create=False)
    return _call(service.revoke, session_id, owner)


@router.post("/api/ops/sessions/{session_id}/browser/disconnect")
def page_browser_disconnect(
    session_id: str,
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    owner = _call(_page_owner, request, response, create=False)
    return _call(service.disconnect, session_id, owner)


@router.post("/api/ops/browser/pair/claim")
async def extension_pair_claim(
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    data = await _call(_json_body, request, _SMALL_BODY_LIMIT)
    _call(_reject_extra_fields, data, {"code", "label"})
    client = request.client.host if request.client else "unknown"
    return _call(service.claim_pair_code, data.get("code"), data.get("label", ""), client)


@router.get("/api/ops/browser/commands")
def extension_poll_commands(
    request: Request,
    response: Response,
    wait: str = "0",
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    token = _extension_token(request)
    return _call(service.poll_commands, token, wait)


@router.post("/api/ops/browser/commands/{command_id}/result")
async def extension_report_result(
    command_id: str,
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    token = _extension_token(request)
    data = await _json_body(request, _RESULT_BODY_LIMIT)
    return _call(service.report_result, token, command_id, data)


@router.post("/api/ops/browser/heartbeat")
def extension_heartbeat(
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    token = _extension_token(request)
    return _call(service.heartbeat, token)


@router.get("/api/ops/browser/state")
def extension_state(
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    token = _extension_token(request)
    return _call(service.extension_state, token)


@router.post("/api/ops/browser/tabs/authorize")
async def extension_authorize_tab(
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    token = _extension_token(request)
    data = await _json_body(request, _SMALL_BODY_LIMIT)
    _call(_reject_extra_fields, data, {"tab_id", "origin", "path", "url_path", "title"})
    return _call(service.authorize_tab, token, data)


@router.post("/api/ops/browser/tabs/revoke")
async def extension_revoke_tab(
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    token = _extension_token(request)
    data = await _json_body(request, _SMALL_BODY_LIMIT)
    _call(_reject_extra_fields, data, {"tab_id", "reason"})
    return _call(service.revoke_tab, token, data.get("tab_id"), str(data.get("reason") or ""))


@router.post("/api/ops/browser/disconnect")
def extension_disconnect(
    request: Request,
    response: Response,
    service: BrowserService = _GET_STATE_DEPENDENCY,
):
    _seal(response)
    token = _extension_token(request)
    return _call(service.disconnect_extension, token)
