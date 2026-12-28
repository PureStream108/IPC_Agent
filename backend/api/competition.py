from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from backend.api.deps import get_state
from backend.competition.store import CompetitionConflict, CompetitionStore
from backend.core.state import AppState

router = APIRouter(prefix="/api", tags=["competition"])


_RETIRED_DETAIL = (
    "CompetitionRun scheduling is retired; control the linked project via /api/projects"
)


def get_store(state: AppState = Depends(get_state)) -> CompetitionStore:
    return CompetitionStore(state.db)


_STORE_DEPENDENCY = Depends(get_store)


def _call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(404, "competition resource not found") from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except CompetitionConflict as exc:
        headers = {}
        retry_after = getattr(exc, "retry_after", None)
        if retry_after is not None:
            headers["Retry-After"] = str(retry_after)
        raise HTTPException(409, str(exc), headers=headers) from exc


def _retired() -> None:
    raise HTTPException(status_code=410, detail=_RETIRED_DETAIL)


@router.post("/workflows/{workflow_id}/preflight")
def preflight(workflow_id: str, request: Request):
    _retired()


@router.post("/workflows/{workflow_id}/start", status_code=201)
def start(workflow_id: str, request: Request):
    _retired()


@router.get("/runs")
def list_runs(
    limit: int = Query(default=50, ge=1, le=200),
    store: CompetitionStore = _STORE_DEPENDENCY,
):
    return {"runs": _call(store.list_runs, limit)}


@router.get("/watch")
def watch_status():
    return {"enabled": False, "reason": "CompetitionRun scheduling is retired"}


@router.get("/runs/{run_id}")
def get_run(run_id: str, store: CompetitionStore = _STORE_DEPENDENCY):
    return _call(store.run_snapshot, run_id)


@router.get("/runs/{run_id}/members")
def get_members(run_id: str, store: CompetitionStore = _STORE_DEPENDENCY):
    _call(store.get_run, run_id)
    return {"members": _call(store.member_snapshot, run_id)}


@router.post("/runs/{run_id}/{action}")
def control_run(run_id: str, action: str, request: Request):
    _retired()


@router.get("/runs/{run_id}/operations/{operation_id}")
def control_operation(
    run_id: str,
    operation_id: str,
    store: CompetitionStore = _STORE_DEPENDENCY,
):
    return _call(store.control_operation, run_id, operation_id)


@router.patch("/runs/{run_id}/limits")
def patch_run_limits(run_id: str, request: Request):
    _retired()


@router.get("/runs/{run_id}/events")
def run_events(
    run_id: str,
    after: int = Query(default=0, ge=0),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    store: CompetitionStore = _STORE_DEPENDENCY,
):
    cursor = after
    if last_event_id:
        try:
            cursor = max(cursor, int(last_event_id))
        except ValueError as exc:
            raise HTTPException(400, "Last-Event-ID must be an integer") from exc
    _call(store.get_run, run_id)

    def stream():
        current = cursor
        while True:
            events = store.run_events(run_id, current, 200)
            for event in events:
                current = event["event_id"]
                yield (
                    f"id: {current}\n"
                    f"event: {event['kind']}\n"
                    f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                )
            if len(events) < 200:
                return

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/runs/{run_id}/observations")
def run_observations(
    run_id: str,
    limit: int = Query(default=100, ge=1, le=1000),
    store: CompetitionStore = _STORE_DEPENDENCY,
):
    return {"observations": _call(store.observations, run_id, limit=limit)}


@router.get("/sessions/{session_id}/events")
def session_events(
    session_id: str,
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    store: CompetitionStore = _STORE_DEPENDENCY,
):
    _call(store.session, session_id)
    return {"events": _call(store.events, session_id, after, limit)}


@router.post("/challenges/{challenge_id}/candidates", status_code=202)
def submit_candidate(challenge_id: str, request: Request):
    _retired()


@router.get("/submissions/{submission_id}")
def get_submission(submission_id: str, store: CompetitionStore = _STORE_DEPENDENCY):
    return _call(store.submission, submission_id)


@router.post("/wp-jobs/{job_id}/retry")
def retry_wp(job_id: str, request: Request):
    _retired()
