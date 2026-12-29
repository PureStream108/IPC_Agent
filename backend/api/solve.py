from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from backend.api.deps import get_state
from backend.projects import control as project_control
from backend.projects import store as project_store
from backend.projects.models import (
    Broadcast,
    CompleteRequest,
)
from backend.core.ipc import FlagConflictError, submit_flag_candidate
from backend.core.postprocess_store import enqueue_postprocess
from backend.core.redaction import redact_flag
from backend.core.state import AppState

router = APIRouter(tags=["solve"])


def _raise_control(exc: project_control.ProjectControlError) -> None:
    raise HTTPException(exc.status_code, str(exc)) from exc


_GET_STATE_DEPENDENCY = Depends(get_state)

@router.post("/projects/{project_id}/start")
def start_solving(project_id: str, state: AppState = _GET_STATE_DEPENDENCY):
    try:
        return project_control.start_project(state, project_id)
    except project_control.ProjectControlError as exc:
        _raise_control(exc)


@router.post("/projects/{project_id}/reopen")
def reopen_project(project_id: str, state: AppState = _GET_STATE_DEPENDENCY):
    try:
        return project_control.reopen_project(state, project_id)
    except project_control.ProjectControlError as exc:
        _raise_control(exc)


@router.post("/projects/{project_id}/stop")
def stop_solving(project_id: str, state: AppState = _GET_STATE_DEPENDENCY):
    try:
        return project_control.stop_project(state, project_id)
    except project_control.ProjectControlError as exc:
        _raise_control(exc)


@router.post("/projects/{project_id}/pause")
def pause_solving(project_id: str, state: AppState = _GET_STATE_DEPENDENCY):
    try:
        return project_control.pause_project(state, project_id)
    except project_control.ProjectControlError as exc:
        _raise_control(exc)


@router.post("/projects/stop-all")
def stop_all(state: AppState = _GET_STATE_DEPENDENCY):
    stopped, failed = [], []
    with state.db.connect() as conn:
        rows = conn.execute(
            "SELECT id FROM projects WHERE status='running' OR "
            "(queued_at IS NOT NULL AND status IN ('created','parked','stopped')) ORDER BY id"
        ).fetchall()
    for row in rows:
        pid = row["id"]
        try:
            project_control.stop_project(state, pid)
            stopped.append(pid)
        except project_control.ProjectControlError:
            failed.append(pid)
    result = {"stopped": stopped, "stopped_runs": []}
    if failed:
        result["failed"] = failed
    return result


@router.post("/projects/{project_id}/resume")
def resume_solving(project_id: str, state: AppState = _GET_STATE_DEPENDENCY):
    try:
        return project_control.resume_project(state, project_id)
    except project_control.ProjectControlError as exc:
        _raise_control(exc)


@router.post("/projects/{project_id}/complete")
def complete_project(project_id: str, body: CompleteRequest, state: AppState = _GET_STATE_DEPENDENCY):
    """Operator flag entry: records the candidate and lets the verdict gate close."""
    with state.db.connect() as conn:
        row = project_store.get_project_row(conn, project_id)
        if row is None:
            raise HTTPException(404, "Project not found")
        if not body.flag:
            raise HTTPException(400, "A flag is required to complete a project")
        try:
            candidate = submit_flag_candidate(
                conn,
                project_id,
                body.flag,
                source=f"api:{body.worker}",
            )
            if candidate["mode"] == "verified":
                enqueue_postprocess(conn, project_id)
        except FlagConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    state.logger.project("flag_found", project_id, worker=body.worker, flag=body.flag)
    if state.orchestrator is not None:
        state.orchestrator.on_flag_found(project_id)
    return candidate


@router.get("/broadcasts", response_model=list[Broadcast])
def list_broadcasts(state: AppState = _GET_STATE_DEPENDENCY):
    with state.db.connect() as conn:
        rows = project_store.list_broadcasts(conn)
    return [item.model_copy(update={"flag": redact_flag(item.flag) or ""}) for item in rows]
