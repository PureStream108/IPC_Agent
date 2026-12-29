from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from backend.api.deps import get_state
from backend.api.project_groups import competition_project_ids
from backend.projects import store as project_store
from backend.core.archive import list_archived_projects, project_archive_id
from backend.core.redaction import redact_object
from backend.core.state import AppState
from backend.filename_util import numbered_filename

router = APIRouter(tags=["logs"])
LOG_GROUPS = (
    ("project", "project_log"),
    ("llm", "llm_log"),
    ("tool", "tool_log"),
    ("memory", "memory_log"),
)
LOG_KINDS = tuple(kind for kind, _ in LOG_GROUPS)
ARCHIVE_PREFIX = "archive:"


class LogToggle(BaseModel):
    enabled: bool



_GET_STATE_DEPENDENCY = Depends(get_state)


def live_log_path(state: AppState, kind: str, filename: str):
    """Resolve one live project log file without trusting caller paths."""

    return state.logger.root / state.logger.KINDS[kind] / filename


def export_log_path(state: AppState, kind: str, filename: str):
    """Resolve one exported/archived log file inside the export directory."""

    return state.log_export_dir / state.logger.KINDS[kind] / filename


def project_log_rows(conn) -> list[dict]:
    rows = conn.execute(
        """
        SELECT id, title, status, created_at, log_filename, archive_uid
        FROM projects
        ORDER BY created_at, id
        """
    ).fetchall()
    return [
        {
            "project_id": str(row["id"]),
            "title": str(row["title"]),
            "status": str(row["status"]),
            "created_at": str(row["created_at"]),
            "archive_uid": row.get("archive_uid"),
            "log_filename": str(row["log_filename"] or "") or f"{row['id']}.jsonl",
        }
        for row in rows
    ]


def _entry_count(state: AppState, kind: str, filename: str) -> int:
    return state.logger.count_file(live_log_path(state, kind, filename))


def _archive_entry_count(state: AppState, archive: dict, kind: str) -> int:
    counts = archive.get("log_counts")
    if isinstance(counts, dict):
        value = counts.get(kind)
        if isinstance(value, int) and value >= 0:
            return value
    return state.logger.count_file(export_log_path(state, kind, str(archive["log_filename"])))


def _competition_filter(state: AppState, competition_id: str) -> set[str] | None:
    text = str(competition_id or "").strip()
    if not text:
        return None
    try:
        with state.db.connect() as conn:
            return competition_project_ids(conn, text)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="competition not found") from exc


@router.get("/logs/status")
def log_status(state: AppState = _GET_STATE_DEPENDENCY):
    return {"enabled": state.logger.enabled}


@router.put("/logs/status")
def set_log_status(body: LogToggle, state: AppState = _GET_STATE_DEPENDENCY):
    with state.config_lock:
        state.save_config(state.config.model_copy(update={"log_enabled": body.enabled}))
        return {"enabled": state.logger.enabled}


@router.get("/logs/projects")
def read_project_logs(competition_id: str = "", state: AppState = _GET_STATE_DEPENDENCY):
    """List nonempty logs; fetch records from the per-project endpoint."""
    allowed = _competition_filter(state, competition_id)
    with state.db.connect() as conn:
        projects = project_log_rows(conn)
    if allowed is not None:
        projects = [project for project in projects if project["project_id"] in allowed]

    logs = []
    live_archive_ids: set[str] = set()
    for project in projects:
        live_archive_ids.add(project_archive_id(project["project_id"], project["created_at"], project.get("archive_uid")))
        item = {
            "project_id": project["project_id"],
            "title": project["title"],
            "status": project["status"],
            "archived": False,
        }
        entry_count = 0
        for kind, key in LOG_GROUPS:
            filename = project["log_filename"]
            count = _entry_count(state, kind, filename)
            entry_count += count
            item[key] = {"filename": filename, "count": count}
        item["entry_count"] = entry_count
        if entry_count:
            logs.append(item)

    for archive in list_archived_projects(state):
        if archive["archive_id"] in live_archive_ids:
            continue
        source_project_id = str(archive["project_id"])
        if allowed is not None and source_project_id not in allowed:
            continue
        item = {
            "project_id": f"{ARCHIVE_PREFIX}{archive['archive_id']}",
            "source_project_id": source_project_id,
            "title": archive["title"],
            "status": archive.get("status") or "archived",
            "archived": True,
        }
        entry_count = 0
        for kind, key in LOG_GROUPS:
            count = _archive_entry_count(state, archive, kind)
            entry_count += count
            item[key] = {"filename": archive["log_filename"], "count": count}
        item["entry_count"] = entry_count
        if entry_count:
            logs.append(item)
    return {"logs": logs}


@router.post("/logs/derive")
def derive_project_logs(state: AppState = _GET_STATE_DEPENDENCY, competition_id: str = ""):
    allowed = _competition_filter(state, competition_id)
    with state.db.connect() as conn:
        projects = project_log_rows(conn)
    if allowed is not None:
        projects = [row for row in projects if row["project_id"] in allowed]
    target = state.log_export_dir
    target.mkdir(parents=True, exist_ok=True)
    files: dict[str, list[str]] = {
        state.logger.KINDS[kind]: [] for kind, _ in LOG_GROUPS
    }
    folders = {
        kind: target / state.logger.KINDS[kind]
        for kind, _ in LOG_GROUPS
    }
    for kind, _ in LOG_GROUPS:
        folders[kind].mkdir(parents=True, exist_ok=True)

    with state.export_lock:
        used = {
            path.name
            for folder in folders.values()
            for path in folder.glob("*.jsonl")
        }
        for project in projects:
            contents = {
                kind: state.logger.jsonl_text(
                    state.logger.read_log(kind, project["project_id"], None)
                )
                for kind, _ in LOG_GROUPS
            }
            while True:
                filename = numbered_filename(
                    project["title"], ".jsonl", used, fallback=project["project_id"]
                )
                created = []
                try:
                    for kind, _ in LOG_GROUPS:
                        path = folders[kind] / filename
                        with path.open("x", encoding="utf-8") as fh:
                            created.append(path)
                            fh.write(contents[kind])
                except FileExistsError:
                    for path in created:
                        path.unlink(missing_ok=True)
                    used.add(filename)
                    continue
                except Exception:
                    for path in created:
                        path.unlink(missing_ok=True)
                    raise

                used.add(filename)
                for kind, _ in LOG_GROUPS:
                    files[state.logger.KINDS[kind]].append(filename)
                break
    return {"dir": str(target), "files": files}




def _normalize_kind(kind: str) -> str:
    text = str(kind or "").strip()
    return text if text in LOG_KINDS else "project"


def _archive_by_id(state: AppState, archive_id: str) -> dict:
    for archive in list_archived_projects(state):
        if archive["archive_id"] == archive_id:
            return archive
    raise HTTPException(status_code=404, detail="archive not found")


@router.get("/logs/{project_id}")
def read_logs(project_id: str, kind: str = "project", limit: int = Query(default=500, ge=1, le=1000),
              after: int | None = Query(default=None, ge=0), file_id: str = "", fingerprint: str = "", state: AppState = _GET_STATE_DEPENDENCY):
    kind = _normalize_kind(kind)
    if project_id.startswith(ARCHIVE_PREFIX):
        archive = _archive_by_id(state, project_id[len(ARCHIVE_PREFIX):])
        with state.db.connect() as conn:
            row = project_store.get_project_row(conn, str(archive["project_id"]))
        secret = row["flag"] if row else None
        path = export_log_path(state, kind, str(archive["log_filename"]))
        if after is not None:
            page = state.logger.read_file_since(path, after=after, limit=limit, file_id=file_id, fingerprint=fingerprint)
            page["entries"] = [redact_object(entry, secret) for entry in page["entries"]]
            return page
        page = state.logger.read_file_tail_page(path, limit)
        page["entries"] = [redact_object(entry, secret) for entry in page["entries"]]
        return page
    with state.db.connect() as conn:
        row = project_store.get_project_row(conn, project_id)
    secret = row["flag"] if row else None
    if after is not None:
        page = state.logger.read_since(kind, project_id, after=after, limit=limit, file_id=file_id, fingerprint=fingerprint)
        page["entries"] = [redact_object(entry, secret) for entry in page["entries"]]
        return page
    page = state.logger.read_tail_page(kind, project_id, limit)
    page["entries"] = [redact_object(entry, secret) for entry in page["entries"]]
    return page
