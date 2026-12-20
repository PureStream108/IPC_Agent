from __future__ import annotations

import yaml
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from backend.api.deps import get_state
from backend.core.replay import build_timeline, export_yaml
from backend.core.review import NotTerminal, event_page, review, timeline
from backend.core.state import AppState

router = APIRouter(tags=["graph"])

_GET_STATE_DEPENDENCY = Depends(get_state)


def _timeline_text(events: list[dict]) -> str:
    lines = []
    for event in events:
        lines.append(f"[{event['ts']}] {event['kind'].upper()} {event.get('label', '')}".rstrip())
        if event.get("detail"):
            lines.append(f"  {event['detail']}")
    return "\n".join(lines) + "\n"


@router.get("/projects/{project_id}/export")
def export_project(project_id: str, format: str = "yaml", state: AppState = _GET_STATE_DEPENDENCY):
    if format not in ("yaml", "timeline"):
        raise HTTPException(400, "format must be yaml or timeline")
    if format == "yaml":
        text = export_yaml(state.db, project_id)
    else:
        events = build_timeline(state.db, project_id)
        text = None if events is None else _timeline_text(events)
    if text is None:
        raise HTTPException(404, "Project not found")
    return Response(content=text, media_type="text/plain")


@router.get("/projects/{project_id}/replay")
def replay_timeline(project_id: str, state: AppState = _GET_STATE_DEPENDENCY):
    events = build_timeline(state.db, project_id)
    if events is None:
        raise HTTPException(404, "Project not found")
    return {"events": events}


def _review(state, pid, *, full=True):
    try:
        payload = review(state.db, pid, with_events=full)
    except NotTerminal:
        raise HTTPException(409, "Project is not terminal") from None
    if payload is None:
        raise HTTPException(404, "Project not found")
    return payload


@router.get("/projects/{project_id}/review")
def review_project(project_id: str, state: AppState = _GET_STATE_DEPENDENCY, view: Literal["full", "summary"] = "full"):
    return _review(state, project_id, full=view == "full")


@router.get("/projects/{project_id}/review/events")
def review_events(
    project_id: str,
    bucket: Literal["events", "unknown_time"] = "events",
    cursor: str | None = Query(None, max_length=2048),
    limit: int = Query(50, ge=1, le=200),
    state: AppState = _GET_STATE_DEPENDENCY,
):
    try:
        page = event_page(state.db, project_id, bucket, cursor, limit)
    except NotTerminal:
        raise HTTPException(409, "Project is not terminal") from None
    except ValueError:
        raise HTTPException(400, "Invalid review cursor") from None
    if page is None:
        raise HTTPException(404, "Project not found")
    return page


@router.get("/projects/{project_id}/review/export")
def export_review(project_id: str, format: str = "yaml", state: AppState = _GET_STATE_DEPENDENCY):
    if format not in ("yaml", "timeline"):
        raise HTTPException(400, "format must be yaml or timeline")
    payload = _review(state, project_id)
    body = (
        yaml.dump(payload, Dumper=getattr(yaml, "CSafeDumper", yaml.SafeDumper), sort_keys=False)
        if format == "yaml"
        else timeline(payload)
    )
    return Response(
        content=body,
        media_type="application/yaml" if format == "yaml" else "text/plain",
    )
