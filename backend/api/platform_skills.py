"""FastAPI router for platform SKILL.md docs and personal drafts."""
from __future__ import annotations

import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from backend.api.deps import get_state
from backend.core.state import AppState
from backend.platform_skills.errors import PlatformSkillError
from backend.platform_skills.service import PlatformSkillService, service_for_state

router = APIRouter(prefix="/api/ops/platform-skills", tags=["platform-skills"])

_WORKSPACE_COOKIE = "ipc_workspace"


def _owner(request: Request, response: Response) -> str:
    fetch_site = request.headers.get("sec-fetch-site", "").lower()
    if fetch_site in {"cross-site", "same-site"}:
        raise HTTPException(status_code=403, detail="cross-site workspace cookie access is not allowed")
    owner = request.cookies.get(_WORKSPACE_COOKIE, "")
    if not owner:
        owner = secrets.token_hex(16)
    response.set_cookie(
        _WORKSPACE_COOKIE,
        owner,
        max_age=365 * 24 * 60 * 60,
        httponly=True,
        samesite="strict",
        path="/api/ops",
    )
    return owner


def _raise(exc: PlatformSkillError) -> None:
    raise HTTPException(
        status_code=exc.status,
        detail={"message": str(exc), "errors": list(exc.errors)},
    ) from exc


class DraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=64)
    content: str = Field(min_length=1)


class DraftCreateBody(DraftBody):
    skill_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")


class PublishBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=64)


def _service(state: AppState) -> PlatformSkillService:
    return service_for_state(state)


@router.get("")
def list_platform_skills(
    request: Request,
    response: Response,
    refresh: bool = Query(False),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    owner = _owner(request, response)
    return {"skills": _service(state).list_skills(owner=owner, refresh=refresh)}


@router.get("/refresh")
def refresh_platform_skills(
    request: Request,
    response: Response,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    owner = _owner(request, response)
    service = _service(state)
    refreshed = service.refresh()["refreshed"]
    return {"refreshed": refreshed, "skills": service.list_skills(owner=owner)}


@router.post("/refresh")
def refresh_platform_skills_post(
    request: Request,
    response: Response,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    return refresh_platform_skills(request, response, state)


@router.post("/drafts")
def write_draft(
    body: DraftCreateBody,
    request: Request,
    response: Response,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    owner = _owner(request, response)
    try:
        return _service(state).write_draft(owner, body.session_id, body.skill_id, body.content)
    except PlatformSkillError as exc:
        _raise(exc)


@router.put("/drafts/{skill_id}")
def update_draft(
    skill_id: str,
    body: DraftBody,
    request: Request,
    response: Response,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    owner = _owner(request, response)
    try:
        return _service(state).write_draft(owner, body.session_id, skill_id, body.content)
    except PlatformSkillError as exc:
        _raise(exc)


@router.get("/drafts/{skill_id}")
def read_draft(
    skill_id: str,
    request: Request,
    response: Response,
    session_id: str = Query(min_length=1, max_length=64),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    owner = _owner(request, response)
    try:
        return _service(state).read_draft(owner, session_id, skill_id)
    except PlatformSkillError as exc:
        _raise(exc)


@router.post("/drafts/{skill_id}/publish")
def publish_draft(
    skill_id: str,
    body: PublishBody,
    request: Request,
    response: Response,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    owner = _owner(request, response)
    try:
        return _service(state).publish_draft(owner, body.session_id, skill_id)
    except PlatformSkillError as exc:
        _raise(exc)


@router.get("/{skill_id}")
def get_platform_skill(
    skill_id: str,
    request: Request,
    response: Response,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    owner = _owner(request, response)
    try:
        return _service(state).get_skill(skill_id, owner=owner)
    except PlatformSkillError as exc:
        _raise(exc)


@router.delete("/{skill_id}")
def delete_personal_skill(
    skill_id: str,
    request: Request,
    response: Response,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    owner = _owner(request, response)
    try:
        return _service(state).delete_personal(owner, skill_id)
    except PlatformSkillError as exc:
        _raise(exc)
