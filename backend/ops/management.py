"""Controlled project/queue management for IPC Ops (no host access)."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.core.config import CATEGORIES, AppConfig
from backend.projects import control as project_control
from backend.projects import store as project_store
from backend.projects.control import ProjectControlError

logger = logging.getLogger("ipc.ops.management")

MAX_TAG_COUNT = 24
MAX_TAG_LENGTH = 40
MAX_LIST_LIMIT = 200
MAX_LOG_LIMIT = 500
MAX_ARTIFACTS = 500
LOG_KINDS = ("project", "tool", "llm", "memory")
PROJECT_STATUSES = (
    "created", "running", "parked", "flag_found", "solved", "completed",
    "timeout", "infra_error", "failed", "stopped",
)
PRIORITY_MIN = -100
PRIORITY_MAX = 100
SETTING_KEYS = (
    "max_members_per_project", "worker_capacity", "max_concurrent_tasks",
    "total_cpu", "network", "mem_limit", "pids_limit", "log_enabled", "wp_enabled",
)
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
_SESSION_RE = re.compile(r"^ops_[a-f0-9]{16}$")
_MEM_LIMIT_RE = re.compile(r"^[0-9]+(\.[0-9]+)?[bkmgBKMG]?$")


class ManagementError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def audit(
    state,
    action: str,
    *,
    actor: str = "ops-agent",
    session_id: str = "",
    target_type: str = "",
    target_id: str = "",
    detail: dict[str, Any] | None = None,
) -> None:
    try:
        with state.db.connect() as conn:
            conn.execute(
                "INSERT INTO ops_audit_log (actor, session_id, action, target_type, target_id, detail) "
                "VALUES (%s, %s, %s, %s, %s, %s::jsonb)",
                (
                    actor[:80], session_id[:120], action[:80], target_type[:40], target_id[:120],
                    json.dumps(detail or {}, ensure_ascii=False, default=str),
                ),
            )
    except Exception:
        logger.exception("audit write failed for %s", action)


def _accept(args: Any, *, allowed: tuple[str, ...], required: tuple[str, ...] = ()) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise ManagementError("arguments must be an object")
    unknown = sorted(set(args) - set(allowed))
    if unknown:
        raise ManagementError("unexpected argument(s): " + ", ".join(unknown))
    missing = [key for key in required if args.get(key) is None]
    if missing:
        raise ManagementError("missing argument(s): " + ", ".join(missing))
    return args


def _require_text(value: Any, field: str, *, max_length: int, single_line: bool = False) -> str:
    if not isinstance(value, str):
        raise ManagementError(f"{field} must be a string")
    text = value.strip()
    if single_line and ("\n" in text or "\r" in text):
        raise ManagementError(f"{field} must be a single line")
    if single_line:
        text = " ".join(text.split())
    if not text:
        raise ManagementError(f"{field} must not be empty")
    if len(text) > max_length:
        raise ManagementError(f"{field} must be at most {max_length} characters")
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in text) or "\x7f" in text:
        raise ManagementError(f"{field} contains control characters")
    return text


def _optional_text(value: Any, field: str, *, max_length: int) -> str | None:
    if value is None:
        return None
    text = _require_text(value, field, max_length=max_length, single_line=True)
    return text


def _require_int(value: Any, field: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ManagementError(f"{field} must be an integer")
    if minimum is not None and value < minimum:
        raise ManagementError(f"{field} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise ManagementError(f"{field} must be at most {maximum}")
    return value


def _project_id(value: Any) -> str:
    if not isinstance(value, str) or not _PROJECT_ID_RE.fullmatch(value.strip()):
        raise ManagementError("invalid project_id")
    return value.strip()


def _tags(value: Any, *, field: str = "tags") -> list[str]:
    if not isinstance(value, list):
        raise ManagementError(f"{field} must be a list of strings")
    if len(value) > MAX_TAG_COUNT:
        raise ManagementError(f"{field} must contain at most {MAX_TAG_COUNT} tags")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise ManagementError(f"{field} must be a list of strings")
        tag = item.strip()
        if not tag:
            raise ManagementError(f"{field} must not contain empty tags")
        if len(tag) > MAX_TAG_LENGTH:
            raise ManagementError(f"tags must be at most {MAX_TAG_LENGTH} characters")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in tag):
            raise ManagementError(f"{field} contains control characters")
        folded = tag.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        result.append(tag)
    return result


def _row_tags(row: Any) -> list[str]:
    raw = row.get("tags") if hasattr(row, "get") else None
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    return [str(tag) for tag in raw if isinstance(tag, str)]


def _invalidate(project_id: str | None = None) -> None:
    try:
        from backend.core.project_cache import invalidate_project
        if project_id:
            invalidate_project(project_id)
        else:
            from backend.core.project_cache import project_list_cache
            project_list_cache.clear()
    except Exception:
        logger.exception("project cache invalidation failed")


def _log(state, event: str, project_id: str, **fields: Any) -> None:
    log = getattr(state, "logger", None)
    if log is None:
        return
    try:
        log.project(event, project_id, **fields)
    except Exception:
        logger.exception("project log write failed for %s", event)


def _fetch_row(state, project_id: str) -> dict[str, Any]:
    with state.db.connect() as conn:
        row = project_store.get_project_row(conn, project_id)
    if row is None:
        raise ManagementError("Project not found", 404)
    return dict(row)


def _runtime(state, project_id: str, row: dict[str, Any] | None = None) -> dict[str, Any]:
    orchestrator = getattr(state, "orchestrator", None)
    if orchestrator is not None:
        try:
            return orchestrator.runtime_status(project_id)
        except Exception:
            logger.exception("runtime status lookup failed for %s", project_id)
    current = row if row is not None else _fetch_row(state, project_id)
    return {
        "project_id": project_id,
        "status": str(current.get("status")),
        "phase": str(current.get("runtime_phase") or "idle"),
        "error": current.get("runtime_error"),
        "priority": int(current.get("priority") or 0),
        "queued": current.get("queued_at") is not None,
    }


def _project_view(state, row: dict[str, Any], *, runtime: bool = True) -> dict[str, Any]:
    view: dict[str, Any] = {
        "id": row["id"],
        "title": row["title"],
        "category": row["category"],
        "status": row["status"],
        "completion_policy": row.get("completion_policy"),
        "priority": int(row.get("priority") or 0),
        "queued": row.get("queued_at") is not None,
        "queued_at": row.get("queued_at"),
        "runtime_phase": row.get("runtime_phase"),
        "runtime_error": row.get("runtime_error"),
        "terminal_reason": row.get("terminal_reason"),
        "verdict": row.get("verdict"),
        "external_id": row.get("external_id"),
        "tags": _row_tags(row),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }
    if runtime:
        view["runtime"] = _runtime(state, row["id"], row)
    return view


def _concurrency(state) -> dict[str, int]:
    cfg = state.config
    return {
        "worker_capacity": int(cfg.runtime.worker_capacity),
        "max_members_per_project": int(cfg.runtime.max_members_per_project),
        "max_concurrent_tasks": int(cfg.limits.max_concurrent_tasks),
        "total_cpu": int(cfg.limits.total_cpu),
    }


def _control(project_control_fn, state, project_id: str) -> dict[str, Any]:
    try:
        return project_control_fn(state, project_id)
    except ProjectControlError as exc:
        raise ManagementError(str(exc), getattr(exc, "status_code", 400)) from exc


def project_create(state, args: dict[str, Any], *, actor: str, session_id: str) -> dict[str, Any]:
    args = _accept(
        args,
        allowed=("title", "origin", "goal", "category", "priority", "tags", "external_id"),
        required=("title", "origin", "goal"),
    )
    title = _require_text(args["title"], "title", max_length=200, single_line=True)
    origin = _require_text(args["origin"], "origin", max_length=2000)
    goal = _require_text(args["goal"], "goal", max_length=8000)
    category = args.get("category", "misc")
    if not isinstance(category, str) or category not in CATEGORIES:
        raise ManagementError("category must be one of " + ", ".join(CATEGORIES))
    priority = _require_int(args.get("priority", 0), "priority", minimum=PRIORITY_MIN, maximum=PRIORITY_MAX)
    tags = _tags(args.get("tags") or [], field="tags")
    external_id = _optional_text(args.get("external_id"), "external_id", max_length=240)
    with state.db.connect() as conn:
        project_id = project_store.create_project(
            conn,
            title,
            origin,
            goal,
            category,
            external_id=external_id,
            priority=priority,
        )
        if tags:
            conn.execute(
                "UPDATE projects SET tags = %s::jsonb WHERE id = %s",
                (json.dumps(tags, ensure_ascii=False), project_id),
            )
        row = dict(project_store.get_project_row(conn, project_id))
    _invalidate(project_id)
    audit(state, "project_created", actor=actor, session_id=session_id, target_type="project", target_id=project_id,
          detail={"title": title, "category": category, "priority": priority, "tags": tags})
    _log(state, "project_created", project_id, title=title, category=category, actor=actor)
    return {"ok": True, "project": _project_view(state, row)}


def project_list(state, args: dict[str, Any]) -> dict[str, Any]:
    args = _accept(args, allowed=("category", "status", "tag", "group", "limit", "offset"))
    category = args.get("category")
    if category is not None and (not isinstance(category, str) or category not in CATEGORIES):
        raise ManagementError("category must be one of " + ", ".join(CATEGORIES))
    status = args.get("status")
    if status is not None and (not isinstance(status, str) or status not in PROJECT_STATUSES):
        raise ManagementError("status must be one of " + ", ".join(PROJECT_STATUSES))
    tag_filter = args.get("tag") if args.get("tag") is not None else args.get("group")
    if tag_filter is not None and (not isinstance(tag_filter, str) or not tag_filter.strip()):
        raise ManagementError("tag/group must be a non-empty string")
    limit = _require_int(args.get("limit", MAX_LIST_LIMIT), "limit", minimum=1, maximum=MAX_LIST_LIMIT)
    offset = _require_int(args.get("offset", 0), "offset", minimum=0)
    with state.db.connect() as conn:
        summaries = project_store.project_summaries(conn)
        rows = conn.execute("SELECT id, tags, queued_at FROM projects").fetchall()
    extra = {row["id"]: row for row in rows}
    folded_tag = tag_filter.strip().casefold() if tag_filter is not None else None
    projects: list[dict[str, Any]] = []
    for summary in summaries:
        raw = extra.get(summary.id) or {}
        tags = _row_tags(raw)
        if category is not None and summary.category != category:
            continue
        if status is not None and summary.status != status:
            continue
        if folded_tag is not None and folded_tag not in {t.casefold() for t in tags}:
            continue
        projects.append({
            "id": summary.id,
            "title": summary.title,
            "category": summary.category,
            "status": summary.status,
            "completion_policy": summary.completion_policy,
            "priority": summary.priority,
            "queued": raw.get("queued_at") is not None,
            "queued_at": raw.get("queued_at"),
            "runtime_phase": summary.runtime_phase,
            "runtime_error": summary.runtime_error,
            "terminal_reason": summary.terminal_reason,
            "verdict": summary.verdict,
            "external_id": summary.external_id,
            "tags": tags,
            "item_count": summary.item_count,
            "open_item_count": summary.open_item_count,
            "observation_count": summary.observation_count,
            "open_work_count": summary.open_work_count,
            "member_count": summary.member_count,
            "created_at": summary.created_at,
            "updated_at": summary.updated_at,
        })
    page = projects[offset:offset + limit]
    return {"ok": True, "projects": page, "count": len(page), "total": len(projects), "limit": limit, "offset": offset}


def project_get(state, args: dict[str, Any]) -> dict[str, Any]:
    args = _accept(args, allowed=("project_id",), required=("project_id",))
    project_id = _project_id(args["project_id"])
    row = _fetch_row(state, project_id)
    with state.db.connect() as conn:
        detail = project_store.project_detail(conn, project_id)
    view = _project_view(state, row)
    if detail is not None:
        view["counts"] = {
            "members": len(detail.members),
            "attachments": len(detail.attachments),
        }
        view["writeup"] = _writeup_info(row)
        view["log_filename"] = row.get("log_filename")
    view["dispatches"] = _project_dispatches(state, project_id)
    return {"ok": True, "project": view}


def _project_dispatches(state, project_id: str) -> list[dict[str, Any]]:
    try:
        with state.db.connect() as conn:
            rows = conn.execute(
                "SELECT d.id AS dispatch_id, d.status, d.session_id, d.preview_version, "
                "d.preview_digest, i.item_key, i.position, d.created_at, d.confirmed_at "
                "FROM ops_dispatch_items i JOIN ops_dispatches d ON d.id = i.dispatch_id "
                "WHERE i.project_id = %s ORDER BY d.created_at DESC, d.id DESC LIMIT 20",
                (project_id,),
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        logger.debug("dispatch lookup failed for %s", project_id, exc_info=True)
        return []


def project_set_tags(state, args: dict[str, Any], *, actor: str, session_id: str) -> dict[str, Any]:
    args = _accept(args, allowed=("project_id", "tags"), required=("project_id", "tags"))
    project_id = _project_id(args["project_id"])
    tags = _tags(args["tags"], field="tags")
    row = _fetch_row(state, project_id)
    previous = _row_tags(row)
    with state.db.connect() as conn:
        conn.execute(
            "UPDATE projects SET tags = %s::jsonb WHERE id = %s",
            (json.dumps(tags, ensure_ascii=False), project_id),
        )
        current = dict(project_store.get_project_row(conn, project_id))
    _invalidate(project_id)
    audit(state, "project_tags_updated", actor=actor, session_id=session_id, target_type="project", target_id=project_id,
          detail={"tags": tags, "previous": previous})
    return {"ok": True, "project": _project_view(state, current)}


def project_set_priority(state, args: dict[str, Any], *, actor: str, session_id: str) -> dict[str, Any]:
    args = _accept(args, allowed=("project_id", "priority"), required=("project_id", "priority"))
    project_id = _project_id(args["project_id"])
    priority = _require_int(args["priority"], "priority", minimum=PRIORITY_MIN, maximum=PRIORITY_MAX)
    previous = int(_fetch_row(state, project_id).get("priority") or 0)
    try:
        runtime = project_control.set_priority(state, project_id, priority)
    except ProjectControlError as exc:
        raise ManagementError(str(exc), getattr(exc, "status_code", 400)) from exc
    except ValueError as exc:
        raise ManagementError(str(exc)) from exc
    _invalidate(project_id)
    audit(state, "project_priority_changed", actor=actor, session_id=session_id, target_type="project", target_id=project_id,
          detail={"priority": priority, "previous": previous})
    return {"ok": True, "project_id": project_id, "priority": priority, "runtime": runtime}


def project_enqueue(state, args: dict[str, Any], *, actor: str, session_id: str) -> dict[str, Any]:
    args = _accept(args, allowed=("project_id",), required=("project_id",))
    project_id = _project_id(args["project_id"])
    row = _fetch_row(state, project_id)
    if row.get("status") not in {"created", "stopped"}:
        raise ManagementError("Only created or stopped projects can be queued", 409)
    with state.db.connect() as conn:
        project_store.enqueue(conn, project_id)
    warning = None
    orchestrator = getattr(state, "orchestrator", None)
    if orchestrator is None:
        warning = "Orchestrator is not running; the project stays queued in the database"
    else:
        try:
            orchestrator.start_project_async(project_id)
        except Exception as exc:
            warning = f"Queued in the database, but the orchestrator could not start it: {exc}"
            logger.exception("enqueue failed to start %s", project_id)
    current = _fetch_row(state, project_id)
    _invalidate(project_id)
    audit(state, "project_enqueued", actor=actor, session_id=session_id, target_type="project", target_id=project_id,
          detail={"priority": current.get("priority"), "warning": warning})
    _log(state, "project_enqueued", project_id, actor=actor)
    result: dict[str, Any] = {
        "ok": True,
        "project": _project_view(state, current),
        "queued": True,
    }
    if warning:
        result["warning"] = warning
    return result


def _control_now(state, args: dict[str, Any], *, actor: str, session_id: str, control_fn, action: str) -> dict[str, Any]:
    args = _accept(args, allowed=("project_id",), required=("project_id",))
    project_id = _project_id(args["project_id"])
    runtime = _control(control_fn, state, project_id)
    _invalidate(project_id)
    audit(state, action, actor=actor, session_id=session_id, target_type="project", target_id=project_id,
          detail={"runtime": runtime})
    return {"ok": True, "project_id": project_id, "runtime": runtime}


def project_pause(state, args: dict[str, Any], *, actor: str, session_id: str) -> dict[str, Any]:
    return _control_now(state, args, actor=actor, session_id=session_id, control_fn=project_control.pause_project, action="project_paused")


def project_resume(state, args: dict[str, Any], *, actor: str, session_id: str) -> dict[str, Any]:
    return _control_now(state, args, actor=actor, session_id=session_id, control_fn=project_control.resume_project, action="project_resumed")


def project_stop(state, args: dict[str, Any], *, actor: str, session_id: str) -> dict[str, Any]:
    return _control_now(state, args, actor=actor, session_id=session_id, control_fn=project_control.stop_project, action="project_stopped")


def project_requeue(state, args: dict[str, Any], *, actor: str, session_id: str) -> dict[str, Any]:
    return _control_now(state, args, actor=actor, session_id=session_id, control_fn=project_control.reopen_project, action="project_requeued")


def project_queue(state, args: dict[str, Any]) -> dict[str, Any]:
    _accept(args, allowed=())
    rows = project_control.list_queue(state)
    queue = [{"position": index + 1, **row} for index, row in enumerate(rows)]
    return {"ok": True, "queue": queue, "count": len(queue), "concurrency": _concurrency(state)}


def project_members(state, args: dict[str, Any]) -> dict[str, Any]:
    args = _accept(args, allowed=("project_id",), required=("project_id",))
    project_id = _project_id(args["project_id"])
    _fetch_row(state, project_id)
    with state.db.connect() as conn:
        members = project_store.list_members(conn, project_id)
    cfg = state.config
    configured: list[dict[str, Any]] = []
    for member in getattr(cfg, "members", None) or []:
        configured.append({
            "name": getattr(member, "name", ""),
            "model": getattr(member, "model", ""),
            "configured": bool(getattr(member, "configured", False)),
        })
    available_method = getattr(cfg, "available_members", None)
    try:
        available = [m.name for m in available_method()] if callable(available_method) else []
    except Exception:
        available = []
    seats = [m.model_dump(mode="json") if hasattr(m, "model_dump") else dict(m) for m in members]
    return {
        "ok": True,
        "project_id": project_id,
        "members": seats,
        "member_count": len(seats),
        "concurrency": _concurrency(state),
        "configured_members": configured,
        "available_members": available,
        "member_config_conflict": bool(getattr(cfg, "member_config_conflict", False)),
    }


def project_logs(state, args: dict[str, Any]) -> dict[str, Any]:
    args = _accept(args, allowed=("project_id", "kind", "limit"), required=("project_id",))
    project_id = _project_id(args["project_id"])
    kind = args.get("kind", "project")
    if kind not in LOG_KINDS:
        raise ManagementError("kind must be one of " + ", ".join(LOG_KINDS))
    limit = _require_int(args.get("limit", 100), "limit", minimum=1, maximum=MAX_LOG_LIMIT)
    _fetch_row(state, project_id)
    log = getattr(state, "logger", None)
    if log is None:
        raise ManagementError("Log reader is unavailable", 503)
    try:
        entries = log.read_log(kind, project_id, limit=limit)
    except (OSError, ValueError) as exc:
        raise ManagementError(f"Could not read project logs: {exc}", 500) from exc
    entries = list(entries or [])
    return {"ok": True, "project_id": project_id, "kind": kind, "count": len(entries), "entries": entries}


def _writeup_info(row: dict[str, Any]) -> dict[str, Any]:
    wp_path = row.get("wp_path")
    if not wp_path:
        return {"available": False, "filename": None}
    return {"available": True, "filename": Path(str(wp_path)).name}


def project_artifacts(state, args: dict[str, Any]) -> dict[str, Any]:
    args = _accept(args, allowed=("project_id", "limit"), required=("project_id",))
    project_id = _project_id(args["project_id"])
    limit = _require_int(args.get("limit", 200), "limit", minimum=1, maximum=MAX_ARTIFACTS)
    row = _fetch_row(state, project_id)
    projects_dir = getattr(state, "projects_dir", None)
    files: list[dict[str, Any]] = []
    truncated = False
    if projects_dir is not None:
        base = Path(projects_dir).resolve()
        root = (base / project_id).resolve()
        if root != base and root.is_relative_to(base) and root.name == project_id and root.is_dir():
            for current, dirs, names in os.walk(root, followlinks=False):
                current_path = Path(current)
                dirs[:] = sorted(d for d in dirs if not (current_path / d).is_symlink())
                for name in sorted(names):
                    path = current_path / name
                    if path.is_symlink() or not path.is_file():
                        continue
                    if len(files) >= limit:
                        truncated = True
                        break
                    try:
                        stat = path.stat()
                        relative = path.relative_to(root).as_posix()
                    except (OSError, ValueError):
                        continue
                    files.append({
                        "path": relative,
                        "size": int(stat.st_size),
                        "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(timespec="seconds"),
                    })
                if truncated:
                    break
    with state.db.connect() as conn:
        attachments = project_store.list_attachments(conn, project_id)
    return {
        "ok": True,
        "project_id": project_id,
        "attachments": [
            {"id": item.id, "filename": item.filename, "created_at": item.created_at}
            for item in attachments
        ],
        "files": files,
        "file_count": len(files),
        "truncated": truncated,
        "writeup": _writeup_info(row),
        "log_filename": row.get("log_filename"),
    }


def _settings_view(state) -> dict[str, Any]:
    cfg = state.config
    runtime = cfg.runtime
    limits = cfg.limits
    return {
        "runtime": {
            "max_members_per_project": int(runtime.max_members_per_project),
            "worker_capacity": int(runtime.worker_capacity),
            "sandbox_backend": getattr(runtime, "sandbox_backend", None),
        },
        "limits": {
            "max_concurrent_tasks": int(limits.max_concurrent_tasks),
            "total_cpu": int(limits.total_cpu),
            "network": bool(limits.network),
            "mem_limit": str(limits.mem_limit),
            "pids_limit": int(limits.pids_limit),
        },
        "log_enabled": bool(cfg.log_enabled),
        "wp_enabled": bool(cfg.wp_enabled),
    }


def settings_get(state, args: dict[str, Any]) -> dict[str, Any]:
    _accept(args, allowed=())
    cfg = state.config
    configured: list[dict[str, Any]] = []
    for member in getattr(cfg, "members", None) or []:
        configured.append({
            "name": getattr(member, "name", ""),
            "model": getattr(member, "model", ""),
            "configured": bool(getattr(member, "configured", False)),
        })
    available_method = getattr(cfg, "available_members", None)
    try:
        available = [m.name for m in available_method()] if callable(available_method) else []
    except Exception:
        available = []
    return {
        "ok": True,
        "settings": _settings_view(state),
        "concurrency": _concurrency(state),
        "members": configured,
        "available_members": available,
        "member_config_conflict": bool(getattr(cfg, "member_config_conflict", False)),
        "editable": list(SETTING_KEYS),
    }


def settings_update(state, args: dict[str, Any], *, actor: str, session_id: str) -> dict[str, Any]:
    args = _accept(args, allowed=SETTING_KEYS)
    if not args:
        raise ManagementError("no settings provided; pass at least one of " + ", ".join(SETTING_KEYS))
    cfg = state.config
    candidate = cfg.model_copy(deep=True)
    for key, value in args.items():
        if key == "max_members_per_project":
            value = _require_int(value, key, minimum=1, maximum=10)
            candidate.runtime.max_members_per_project = value
        elif key == "worker_capacity":
            value = _require_int(value, key, minimum=1, maximum=10)
            candidate.runtime.worker_capacity = value
        elif key == "max_concurrent_tasks":
            value = _require_int(value, key, minimum=1, maximum=10)
            candidate.limits.max_concurrent_tasks = value
        elif key == "total_cpu":
            value = _require_int(value, key, minimum=1, maximum=256)
            candidate.limits.total_cpu = value
        elif key == "network":
            if not isinstance(value, bool):
                raise ManagementError("network must be a boolean")
            candidate.limits.network = value
        elif key == "mem_limit":
            if not isinstance(value, str) or not _MEM_LIMIT_RE.fullmatch(value.strip()):
                raise ManagementError("mem_limit must look like 512m, 2g or 1024k")
            candidate.limits.mem_limit = value.strip()
        elif key == "pids_limit":
            value = _require_int(value, key, minimum=16, maximum=65536)
            candidate.limits.pids_limit = value
        elif key == "log_enabled":
            if not isinstance(value, bool):
                raise ManagementError("log_enabled must be a boolean")
            candidate.log_enabled = value
        elif key == "wp_enabled":
            if not isinstance(value, bool):
                raise ManagementError("wp_enabled must be a boolean")
            candidate.wp_enabled = value
    try:
        validated = AppConfig.model_validate(candidate.model_dump())
    except Exception as exc:
        raise ManagementError(f"invalid settings: {exc}") from exc
    save = getattr(state, "save_config", None)
    if not callable(save):
        raise ManagementError("Settings cannot be saved in this runtime", 503)
    try:
        save(validated)
    except Exception as exc:
        raise ManagementError(f"Could not save settings: {exc}", 500) from exc
    audit(state, "settings_updated", actor=actor, session_id=session_id, target_type="settings", target_id="app",
          detail={"changes": {key: args[key] for key in args}})
    return {"ok": True, "settings": _settings_view(state), "changed": sorted(args)}


def ops_workspace(state, args: dict[str, Any], *, session_id: str, owner: str) -> dict[str, Any]:
    args = _accept(args, allowed=("session_id",))
    target = args.get("session_id") or session_id
    if not isinstance(target, str) or not _SESSION_RE.fullmatch(target):
        raise ManagementError("invalid workspace session_id")
    if not owner:
        raise ManagementError("workspace requires the browser workspace owner")
    from backend.ops.store import OpsStore
    from backend.ops.workspace import Workspace
    try:
        store = OpsStore(state.root, state.db)
        workspace = Workspace(store, target, owner)
        files = workspace.files()
    except KeyError as exc:
        raise ManagementError("Workspace session not found", 404) from exc
    except PermissionError as exc:
        raise ManagementError(str(exc), 403) from exc
    except ValueError as exc:
        raise ManagementError(str(exc)) from exc
    total = sum(int(item.get("size") or 0) for item in files)
    return {
        "ok": True,
        "session_id": target,
        "files": files,
        "file_count": len(files),
        "total_bytes": total,
    }


def execute_management_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    state,
    session_id: str = "",
    owner: str = "",
    actor: str | None = None,
) -> dict[str, Any] | None:
    args = arguments if arguments is not None else {}
    if not isinstance(args, dict):
        raise ManagementError("arguments must be an object")
    who = actor or ("ops-agent" if session_id else "ipc")
    if name == "project_create":
        return project_create(state, args, actor=who, session_id=session_id)
    if name == "project_list":
        return project_list(state, args)
    if name == "project_get":
        return project_get(state, args)
    if name == "project_set_tags":
        return project_set_tags(state, args, actor=who, session_id=session_id)
    if name == "project_update_tags":
        return project_set_tags(state, args, actor=who, session_id=session_id)
    if name == "project_set_priority":
        return project_set_priority(state, args, actor=who, session_id=session_id)
    if name == "project_enqueue":
        return project_enqueue(state, args, actor=who, session_id=session_id)
    if name == "project_requeue":
        return project_requeue(state, args, actor=who, session_id=session_id)
    if name == "project_pause":
        return project_pause(state, args, actor=who, session_id=session_id)
    if name == "project_resume":
        return project_resume(state, args, actor=who, session_id=session_id)
    if name == "project_stop":
        return project_stop(state, args, actor=who, session_id=session_id)
    if name == "project_queue":
        return project_queue(state, args)
    if name == "project_members":
        return project_members(state, args)
    if name == "project_logs":
        return project_logs(state, args)
    if name == "project_artifacts":
        return project_artifacts(state, args)
    if name == "settings_get":
        return settings_get(state, args)
    if name == "settings_update":
        return settings_update(state, args, actor=who, session_id=session_id)
    if name == "ops_workspace":
        return ops_workspace(state, args, session_id=session_id, owner=owner)
    return None


def list_audit(state, args: dict[str, Any] | None = None) -> dict[str, Any]:
    args = _accept(args or {}, allowed=("limit", "action", "target_type", "target_id"))
    limit = _require_int(args.get("limit", 100), "limit", minimum=1, maximum=200)
    clauses: list[str] = []
    params: list[Any] = []
    for field in ("action", "target_type", "target_id"):
        value = args.get(field)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > 120:
            raise ManagementError(f"{field} must be a short non-empty string")
        clauses.append(f"{field} = %s")
        params.append(value.strip())
    sql = "SELECT id, actor, session_id, action, target_type, target_id, detail, created_at FROM ops_audit_log"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(limit)
    with state.db.connect() as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    entries: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if isinstance(item.get("detail"), str):
            try:
                item["detail"] = json.loads(item["detail"])
            except ValueError:
                item["detail"] = {}
        entries.append(item)
    return {"ok": True, "entries": entries, "count": len(entries)}


_PROJECT_ID_SCHEMA = {
    "type": "string",
    "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$",
    "description": "Project id such as proj_001.",
}
_TAGS_SCHEMA = {
    "type": "array",
    "items": {"type": "string", "minLength": 1, "maxLength": MAX_TAG_LENGTH},
    "maxItems": MAX_TAG_COUNT,
    "description": "Group tags; also usable as project groups.",
}


def _definition(name: str, description: str, properties: dict[str, Any] | None = None, required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties or {},
            "required": list(required),
            "additionalProperties": False,
        },
    }


def management_tool_definitions() -> list[dict[str, Any]]:
    return [
        _definition(
            "project_create",
            "Create a normal project without queueing it. Use only for explicit operator requests. Returns the project id.",
            {
                "title": {"type": "string", "maxLength": 200},
                "origin": {"type": "string", "maxLength": 2000, "description": "Public origin or scope of the task."},
                "goal": {"type": "string", "maxLength": 8000},
                "category": {"type": "string", "enum": list(CATEGORIES)},
                "external_id": {"type": "string", "maxLength": 240},
                "priority": {"type": "integer", "minimum": PRIORITY_MIN, "maximum": PRIORITY_MAX},
                "tags": _TAGS_SCHEMA,
            },
            ("title", "origin", "goal"),
        ),
        _definition(
            "project_list",
            "List normal projects with optional status, category, tag/group filter and pagination.",
            {
                "status": {"type": "string", "enum": list(PROJECT_STATUSES)},
                "category": {"type": "string", "enum": list(CATEGORIES)},
                "tag": {"type": "string", "maxLength": MAX_TAG_LENGTH},
                "group": {"type": "string", "maxLength": MAX_TAG_LENGTH, "description": "Alias of tag."},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_LIMIT},
                "offset": {"type": "integer", "minimum": 0},
            },
        ),
        _definition(
            "project_get",
            "Get one project's state, runtime phase, errors, priority, tags, dispatch history and counts.",
            {"project_id": _PROJECT_ID_SCHEMA},
            ("project_id",),
        ),
        _definition(
            "project_set_priority",
            "Set a project's queue priority (higher runs first). Only for explicit operator requests.",
            {
                "project_id": _PROJECT_ID_SCHEMA,
                "priority": {"type": "integer", "minimum": PRIORITY_MIN, "maximum": PRIORITY_MAX},
            },
            ("project_id", "priority"),
        ),
        _definition(
            "project_set_tags",
            "Replace a project's tags/group labels. Only for explicit operator requests.",
            {"project_id": _PROJECT_ID_SCHEMA, "tags": _TAGS_SCHEMA},
            ("project_id", "tags"),
        ),
        _definition(
            "project_enqueue",
            "Queue a created or stopped project in the normal queue. Only for explicit operator requests.",
            {"project_id": _PROJECT_ID_SCHEMA},
            ("project_id",),
        ),
        _definition(
            "project_pause",
            "Pause a running/queued project. Only for explicit operator requests.",
            {"project_id": _PROJECT_ID_SCHEMA},
            ("project_id",),
        ),
        _definition(
            "project_resume",
            "Resume a paused project. Only for explicit operator requests.",
            {"project_id": _PROJECT_ID_SCHEMA},
            ("project_id",),
        ),
        _definition(
            "project_stop",
            "Stop a project. Only for explicit operator requests.",
            {"project_id": _PROJECT_ID_SCHEMA},
            ("project_id",),
        ),
        _definition(
            "project_requeue",
            "Requeue a stopped/failed project into the normal queue. Only for explicit operator requests.",
            {"project_id": _PROJECT_ID_SCHEMA},
            ("project_id",),
        ),
        _definition(
            "project_queue",
            "Show the normal project queue order and current concurrency limits.",
        ),
        _definition(
            "project_members",
            "Show a project's members and the available member configuration (read-only).",
            {"project_id": _PROJECT_ID_SCHEMA},
            ("project_id",),
        ),
        _definition(
            "project_logs",
            "Read recent bounded project logs or activity events.",
            {
                "project_id": _PROJECT_ID_SCHEMA,
                "kind": {"type": "string", "enum": list(LOG_KINDS)},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LOG_LIMIT},
            },
            ("project_id",),
        ),
        _definition(
            "project_artifacts",
            "List project files/attachments and writeup availability, bounded to the project workspace.",
            {
                "project_id": _PROJECT_ID_SCHEMA,
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ARTIFACTS},
            },
            ("project_id",),
        ),
        _definition(
            "settings_get",
            "Read editable non-secret concurrency settings and member configuration.",
        ),
        _definition(
            "settings_update",
            "Update editable non-secret concurrency/logging settings. Only for explicit operator requests; credentials and DSNs are not editable.",
            {
                "max_members_per_project": {"type": "integer", "minimum": 1, "maximum": 10},
                "worker_capacity": {"type": "integer", "minimum": 1, "maximum": 10},
                "max_concurrent_tasks": {"type": "integer", "minimum": 1, "maximum": 10},
                "total_cpu": {"type": "integer", "minimum": 1, "maximum": 256},
                "network": {"type": "boolean"},
                "mem_limit": {"type": "string", "pattern": r"^[0-9]+(\.[0-9]+)?[bkmgBKMG]?$"},
                "pids_limit": {"type": "integer", "minimum": 16, "maximum": 65536},
                "log_enabled": {"type": "boolean"},
                "wp_enabled": {"type": "boolean"},
            },
        ),
        _definition(
            "ops_workspace",
            "List files inside this conversation's ops workspace when the browser workspace owner matches.",
            {"session_id": {"type": "string", "pattern": r"^ops_[a-f0-9]{16}$", "description": "Defaults to the current session."}},
        ),
    ]
