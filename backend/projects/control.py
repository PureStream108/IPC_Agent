from __future__ import annotations

from typing import Any

from backend.foundation import store as foundation_store
from backend.projects import store as project_store


class ProjectControlError(Exception):
    status_code = 400


class ProjectNotFound(ProjectControlError):
    status_code = 404


class ProjectStateConflict(ProjectControlError):
    status_code = 409


class ProjectControlUnavailable(ProjectControlError):
    status_code = 503


def _require_project(state, project_id: str) -> dict[str, Any]:
    with state.db.connect() as conn:
        row = project_store.get_project_row(conn, project_id)
    if row is None:
        raise ProjectNotFound("Project not found")
    return row


def _runtime_status(state, project_id: str) -> dict[str, Any]:
    orchestrator = state.orchestrator
    if orchestrator is not None:
        return orchestrator.runtime_status(project_id)
    with state.db.connect() as conn:
        row = project_store.get_project_row(conn, project_id)
    if row is None:
        raise ProjectNotFound("Project not found")
    return {
        "project_id": project_id,
        "status": str(row["status"]),
        "phase": str(row["runtime_phase"] or "idle"),
        "error": row["runtime_error"],
        "priority": int(row.get("priority") or 0),
        "queued": row.get("queued_at") is not None,
    }


def _validate_startup(state) -> None:
    errors = state.config.startup_errors()
    if errors:
        raise ProjectControlError("; ".join(errors))


def _require_orchestrator(state):
    orchestrator = state.orchestrator
    if orchestrator is None:
        raise ProjectControlUnavailable("Orchestrator not running")
    return orchestrator


def start_project(state, project_id: str) -> dict[str, Any]:
    row = _require_project(state, project_id)
    if row["status"] in {"solved", "completed", "flag_found"}:
        raise ProjectStateConflict("Project already solved")
    _validate_startup(state)
    orchestrator = _require_orchestrator(state)
    try:
        return orchestrator.start_project_async(project_id)
    except ValueError as exc:
        raise ProjectNotFound(str(exc)) from exc


def resume_project(state, project_id: str) -> dict[str, Any]:
    row = _require_project(state, project_id)
    status = str(row["status"])
    if status not in {"stopped", "timeout", "infra_error", "failed", "parked"}:
        raise ProjectStateConflict("Only stopped or failed projects can resume")
    _validate_startup(state)
    orchestrator = _require_orchestrator(state)
    if status not in {"stopped", "parked"}:
        with state.db.connect() as conn:
            project_store.set_status(conn, project_id, "stopped")
    try:
        return orchestrator.start_project_async(project_id)
    except ValueError as exc:
        raise ProjectNotFound(str(exc)) from exc


def stop_project(state, project_id: str) -> dict[str, Any]:
    row = _require_project(state, project_id)
    if row["status"] in {"solved", "completed"}:
        raise ProjectStateConflict("Solved projects cannot be stopped")
    orchestrator = state.orchestrator
    if orchestrator is not None:
        orchestrator.stop_project(project_id)
    else:
        with state.db.connect() as conn:
            project_store.set_status(conn, project_id, "stopped")
            project_store.set_runtime_phase(conn, project_id, "stopped")
            foundation_store.release_all_work(conn, project_id)
            project_store.clear_reason(conn, project_id)
            project_store.dequeue(conn, project_id)
    state.logger.project("stopped", project_id)
    return _runtime_status(state, project_id)


def pause_project(state, project_id: str) -> dict[str, Any]:
    row = _require_project(state, project_id)
    if row["status"] in {"solved", "completed"}:
        raise ProjectStateConflict("Solved projects cannot be paused")
    orchestrator = state.orchestrator
    if orchestrator is not None:
        return orchestrator.pause_project(project_id)
    stop_project(state, project_id)
    with state.db.connect() as conn:
        project_store.set_runtime_phase(conn, project_id, "paused")
    return _runtime_status(state, project_id)


def reopen_project(state, project_id: str) -> dict[str, Any]:
    row = _require_project(state, project_id)
    status = str(row["status"])
    if status in {"solved", "completed"}:
        raise ProjectStateConflict("Solved projects are immutable; create a new project to retry")
    if status == "running":
        raise ProjectStateConflict("Project is already running")
    if status in {"flag_found"}:
        raise ProjectStateConflict("Project is waiting for flag verification")
    _validate_startup(state)
    orchestrator = _require_orchestrator(state)
    try:
        return orchestrator.requeue_project(project_id)
    except ValueError as exc:
        raise ProjectNotFound(str(exc)) from exc


def set_priority(state, project_id: str, priority: int) -> dict[str, Any]:
    _require_project(state, project_id)
    with state.db.connect() as conn:
        project_store.set_priority(conn, project_id, priority)
    state.logger.project("project_priority_changed", project_id, priority=priority)
    orchestrator = state.orchestrator
    if orchestrator is not None:
        orchestrator._drain_pending_projects()
        orchestrator.wake()
    return _runtime_status(state, project_id)


def list_queue(state) -> list[dict[str, Any]]:
    with state.db.connect() as conn:
        return project_store.queue_snapshot(conn)


def queue_snapshot(state) -> list[dict[str, Any]]:
    return list_queue(state)
