from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import TypeVar

import psycopg.errors
from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse

from backend.api.deps import get_state
from backend.api.project_groups import project_competition_groups
from backend.api.project_ownership import project_ownership, standalone
from backend.core.archive import archive_completed_project
from backend.core.config import CATEGORIES
from backend.core.project_cache import (
    invalidate_project,
    project_detail_cache,
    project_list_cache,
)
from backend.core.redaction import redact_object
from backend.core.state import AppState
from backend.foundation import store as foundation_store
from backend.foundation.models import OBS_OPERATOR_HINT, SOURCE_OPERATOR
from backend.projects import store as project_store
from backend.projects.models import (
    CreateHintInline,
    CreateProjectRequest,
    HeartbeatRequest,
    ProjectDetail,
    ProjectSummary,
    ReasonClaimRequest,
)

router = APIRouter(tags=["projects"])
MAX_PROJECT_ATTACHMENT_BYTES = 100 * 1024 * 1024

_T = TypeVar("_T")


def _with_deadlock_retry(operation: Callable[[], _T]) -> _T:
    try:
        return operation()
    except psycopg.errors.DeadlockDetected:
        return operation()


def _expire(state: AppState, conn, project_id: str | None = None) -> None:
    _, reason_timeout = project_store.get_timeouts(conn)
    project_store.expire_reason_leases(conn, reason_timeout, project_id)


def _read_detail(conn, project_id: str) -> ProjectDetail | None:
    from backend.foundation import controller as foundation_controller

    detail = project_store.project_detail(conn, project_id)
    if detail is None:
        return None
    payload = foundation_controller.summary(conn, project_id, read_only=True)
    detail.project.verdict = payload["verdict"]
    public = _public_detail(detail)
    ownership = project_ownership(conn, [project_id]).get(project_id) or standalone(project_id)
    return public.model_copy(update={"ownership": ownership, "foundation": payload})


def _public_detail(detail):
    if detail is None:
        return None
    secret = detail.project.flag
    return detail.__class__.model_validate(redact_object(detail.model_dump(mode="json"), secret))


_GET_STATE_DEPENDENCY = Depends(get_state)


@router.get("/projects", response_model=list[ProjectSummary])
def list_projects(state: AppState = _GET_STATE_DEPENDENCY, category: str | None = None):
    if category is not None and category not in CATEGORIES:
        raise HTTPException(400, "unknown project category")

    def read() -> list[ProjectSummary]:
        with state.db.connect() as conn:
            _expire(state, conn)
            summaries = project_store.project_summaries(conn)
            owned = project_ownership(conn)
            return [
                p.model_copy(update={"ownership": owned.get(p.id) or standalone(p.id)})
                for p in summaries
            ]

    try:
        summaries = _with_deadlock_retry(read)
    except psycopg.errors.OperationalError:
        cached = project_list_cache.get("all")
        if cached is not None:
            return JSONResponse(
                [p.model_dump(mode="json") for p in cached if category is None or p.category == category],
                headers={"X-IPC-Stale": "1", "Cache-Control": "no-store"},
            )
        raise
    project_list_cache.put("all", summaries)
    return [p for p in summaries if category is None or p.category == category]


def _log_saved(state, event: str, project_id: str, **fields) -> None:
    try:
        state.logger.project(event, project_id, **fields)
    except Exception:
        logging.getLogger(__name__).exception("Committed %s; logging failed for %s", event, project_id)


def _request_id(request: Request) -> str | None:
    key = request.headers.get("Idempotency-Key")
    if key is not None and (not key.strip() or len(key) > 128):
        raise HTTPException(400, "invalid request identifier")
    return key


@router.post("/projects", response_model=ProjectDetail, status_code=201)
def create_project(body: CreateProjectRequest, request: Request, state: AppState = _GET_STATE_DEPENDENCY):
    if body.category not in CATEGORIES:
        raise HTTPException(400, f"category must be one of {CATEGORIES}")
    if body.pentest is not None:
        from backend.pentest.models import Setup

        try:
            Setup.model_validate(body.pentest)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if body.category != "pentest":
            raise HTTPException(400, "pentest setup requires pentest category")
    hints = [(h.content, h.creator) for h in (body.hints or [])]
    key = _request_id(request)
    with state.db.connect() as conn:
        if key:
            digest = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("create:" + key,))
            previous = conn.execute(
                "SELECT id, create_digest FROM projects WHERE create_request = %s FOR UPDATE", (key,)
            ).fetchone()
            if previous:
                if previous["create_digest"] != digest:
                    raise HTTPException(409, "request identifier reused with different project")
                return _read_detail(conn, previous["id"])
        pid = project_store.create_project(
            conn,
            body.title,
            body.origin,
            body.goal,
            body.category,
            hints,
            external_id=(body.external_id or "").strip()[:240] or None,
            pentest_setup=body.pentest,
            priority=body.priority,
        )
        if key:
            conn.execute(
                "UPDATE projects SET create_request=%s, create_digest=%s WHERE id=%s",
                (key, digest, pid),
            )
        detail = _read_detail(conn, pid)
    project_list_cache.clear()
    if detail is not None:
        state.logger.remember_project_filename(pid, detail.project.log_filename)
    _log_saved(state, "project_created", pid, title=body.title, category=body.category)
    return detail


@router.get("/projects/competitions")
def list_project_competitions(state: AppState = _GET_STATE_DEPENDENCY):
    with state.db.connect() as conn:
        competitions = project_competition_groups(conn)
    return {"competitions": competitions}


def _detail_etag(detail: ProjectDetail) -> str:
    payload = json.dumps(
        detail.model_dump(mode="json"), sort_keys=True, default=str, ensure_ascii=False
    )
    return '"' + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32] + '"'


@router.get("/projects/{project_id}", response_model=ProjectDetail)
def get_project(
    project_id: str, request: Request, state: AppState = _GET_STATE_DEPENDENCY
):
    def read():
        with state.db.connect() as conn:
            _expire(state, conn, project_id)
        with state.db.connect() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return _read_detail(conn, project_id)

    try:
        public = _with_deadlock_retry(read)
    except psycopg.errors.OperationalError:
        cached = project_detail_cache.get(project_id)
        if cached is not None:
            return JSONResponse(cached.model_dump(mode="json"), headers={"X-IPC-Stale": "1", "Cache-Control": "no-store"})
        raise
    if public is None:
        project_detail_cache.pop(project_id)
        raise HTTPException(404, "Project not found")
    project_detail_cache.put(project_id, public)
    etag = _detail_etag(public)
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return JSONResponse(
        content=public.model_dump(mode="json"), headers=headers
    )


@router.delete("/projects/{project_id}", status_code=204)
def delete_project(project_id: str, state: AppState = _GET_STATE_DEPENDENCY):
    with ExitStack() as guard:
        with state.db.connect() as conn:
            row = conn.execute(
                "SELECT id, status, wp_path FROM projects WHERE id = %s FOR UPDATE", (project_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Project not found")
            ownership = project_ownership(conn, [project_id]).get(project_id)
            if ownership and ownership["ownership"] == "competition":
                raise HTTPException(
                    409,
                    detail={
                        "message": "run-owned projects keep their competition history",
                        "run_id": ownership["run_id"],
                        "challenge_id": ownership["challenge_id"],
                        "control": f"/api/runs/{ownership['run_id']}/stop",
                    },
                )
            guard.enter_context(state.export_lock)
            guard.enter_context(state.logger.project_lock(project_id))
            if row["status"] in {"solved", "completed"}:
                try:
                    archive_completed_project(
                        state, project_id, connection=conn, allow_logs_only=not state.config.wp_enabled,
                    )
                except (OSError, ValueError, RuntimeError) as exc:
                    raise HTTPException(409, "历史归档尚未完成，已保留项目，请检查文档及日志后重试") from exc
            state.pool.stop_project(project_id)
            state.network.stop(project_id)
            conn.execute(
                "DELETE FROM workflow_challenges WHERE project_id = %s", (project_id,)
            )
            project_store.delete_project(conn, project_id)
        invalidate_project(project_id)
        if not state.finish_project_cleanup(project_id):
            return JSONResponse({"cleanup_pending": True}, status_code=202)


_REQUIRED_UPLOAD_FILE = File(...)


@router.post("/projects/{project_id}/attachments")
def upload_attachment(
    project_id: str, request: Request, file: UploadFile = _REQUIRED_UPLOAD_FILE, state: AppState = _GET_STATE_DEPENDENCY
):
    key = _request_id(request)
    filename = Path(file.filename or "").name
    if not filename or filename in {".", ".."}:
        raise HTTPException(400, "attachment filename is required")
    if file.size is not None and file.size > MAX_PROJECT_ATTACHMENT_BYTES:
        raise HTTPException(413, "attachment exceeds the size limit")
    written = 0
    created = None
    try:
        with state.db.connect() as conn:
            if conn.execute(
                "SELECT id FROM projects WHERE id = %s FOR UPDATE", (project_id,)
            ).fetchone() is None:
                raise HTTPException(404, "Project not found")
            dest = state.attachments_dir(project_id) / filename
            if key:
                previous = conn.execute(
                    "SELECT id,filename,path,created_at FROM attachments WHERE project_id=%s AND upload_request=%s",
                    (project_id, key),
                ).fetchone()
                if previous:
                    if previous["filename"] == filename and dest.is_file():
                        with dest.open("rb") as saved:
                            if hashlib.file_digest(saved, "sha256").digest() == hashlib.file_digest(file.file, "sha256").digest():
                                return previous
                    raise HTTPException(409, "upload identifier reused with different or missing file")
            try:
                handle = dest.open("xb")
            except FileExistsError as exc:
                raise HTTPException(409, "attachment name already exists") from exc
            with handle:
                created = dest.stat()
                while chunk := file.file.read(1024 * 1024):
                    written += len(chunk)
                    if written > MAX_PROJECT_ATTACHMENT_BYTES:
                        raise HTTPException(413, "attachment exceeds the size limit")
                    handle.write(chunk)
            att = project_store.create_attachment(conn, project_id, filename, str(dest))
            if key:
                conn.execute(
                    "UPDATE attachments SET upload_request=%s WHERE project_id=%s AND id=%s",
                    (key, project_id, att.id),
                )
    except Exception:
        if created is not None:
            try:
                if dest.stat().st_ino == created.st_ino:
                    dest.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logging.getLogger(__name__).exception("Cannot roll back attachment %s", dest)
        raise
    invalidate_project(project_id)
    _log_saved(state, "attachment_uploaded", project_id, filename=filename, size=written)
    return att


@router.post("/projects/{project_id}/hints", status_code=201)
def create_hint(project_id: str, body: CreateHintInline, state: AppState = _GET_STATE_DEPENDENCY):
    with state.db.connect() as conn:
        if project_store.get_project_row(conn, project_id) is None:
            raise HTTPException(404, "Project not found")
        observation_id = foundation_store.record(
            conn,
            project_id,
            kind=OBS_OPERATOR_HINT,
            source_kind=SOURCE_OPERATOR,
            source_ref=body.creator,
            payload={"content": body.content, "creator": body.creator},
        )
    invalidate_project(project_id)
    return {"id": observation_id, "content": body.content, "creator": body.creator}


def _lease_rejection(conn, project_id: str, worker: str, *, heartbeat: bool) -> HTTPException:
    """Explain why an atomic lease update matched no row."""

    row = project_store.get_project_row(conn, project_id)
    if row is None:
        return HTTPException(404, "Project not found")
    if row["status"] in project_store.TERMINAL_STATUSES:
        return HTTPException(403, f"Project is {row['status']}")
    holder = row["reason_worker"]
    if holder is None:
        if heartbeat:
            return HTTPException(404, "Reason claim not found")
        return HTTPException(409, "Reason lease was taken by another worker")
    if holder != worker:
        return HTTPException(409, f"Reason is currently claimed by {holder}")
    return HTTPException(409, "Reason lease changed concurrently")


@router.post("/projects/{project_id}/reason/claim")
def claim_reason(project_id: str, body: ReasonClaimRequest, state: AppState = _GET_STATE_DEPENDENCY):
    with state.db.connect() as conn:
        _, reason_timeout = project_store.get_timeouts(conn)
        project_store.expire_reason_leases(conn, reason_timeout, project_id)
        reason = project_store.claim_reason(conn, project_id, body.worker, body.trigger)
        if reason is None:
            raise _lease_rejection(conn, project_id, body.worker, heartbeat=False)
        return reason


@router.post("/projects/{project_id}/reason/heartbeat")
def heartbeat_reason(project_id: str, body: HeartbeatRequest, state: AppState = _GET_STATE_DEPENDENCY):
    with state.db.connect() as conn:
        _, reason_timeout = project_store.get_timeouts(conn)
        project_store.expire_reason_leases(conn, reason_timeout, project_id)
        renewed = project_store.heartbeat_reason(conn, project_id, body.worker)
        if renewed is None:
            raise _lease_rejection(conn, project_id, body.worker, heartbeat=True)
        return renewed


@router.post("/projects/{project_id}/reason/release")
def release_reason(project_id: str, body: HeartbeatRequest, state: AppState = _GET_STATE_DEPENDENCY):
    with state.db.connect() as conn:
        if project_store.get_project_row(conn, project_id) is None:
            raise HTTPException(404, "Project not found")
        # Releasing is a cleanup operation: it stays possible on terminal
        # projects, but only for the worker that still holds the lease.
        if not project_store.clear_reason(conn, project_id, body.worker):
            holder = project_store.reason_holder(conn, project_id)
            if holder is not None:
                raise HTTPException(409, f"Reason is currently claimed by {holder.worker}")
    return {"released": True}
