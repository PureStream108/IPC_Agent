from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backend.projects import store as project_store
from backend.core.project_cache import invalidate_project
from backend.core.wp_writer import validate_writeup
from backend.filename_util import safe_stem

_ARCHIVE_VERSION = 1
_LOG_KINDS = ("project", "llm", "tool", "memory")


def project_archive_id(project_id: str, created_at: str, uid: str | None = None) -> str:
    digest = hashlib.sha256(
        f"{project_id}\0{uid or created_at}".encode("utf-8", "replace")
    ).hexdigest()[:16]
    return f"{safe_stem(project_id, fallback='project', max_length=64)}-{digest}"


def archive_completed_project(
    state,
    project_id: str,
    *,
    connection=None,
    allow_logs_only: bool = False,
) -> dict[str, Any]:
    """Write one idempotent, durable WP + log bundle for a completed project."""

    if connection is None:
        with state.db.connect() as own_connection:
            row = project_store.get_project_row(own_connection, project_id)
            counts = _foundation_counts(own_connection, project_id) if row else {}
    else:
        row = project_store.get_project_row(connection, project_id)
        counts = _foundation_counts(connection, project_id) if row else {}
    if row is None:
        raise ValueError(f"project not found: {project_id}")
    if row["status"] not in {"solved", "completed"}:
        raise ValueError(f"project {project_id} is not solved")
    content = None
    if row["wp_path"] or not allow_logs_only:
        wp_path = Path(str(row["wp_path"] or ""))
        if not wp_path.is_file():
            raise ValueError(f"project {project_id} does not have a readable writeup")
        content = wp_path.read_text(encoding="utf-8")
        if row.get("completion_policy") == "goals":
            from backend.pentest.report import validate_report
            writeup_errors = validate_report(content)
        else:
            writeup_errors = validate_writeup(
                content,
                expected_flag=str(row["flag"] or "") or None,
                require_complete=True,
            )
        if writeup_errors:
            raise ValueError(
                f"project {project_id} does not have a valid final writeup: {'; '.join(writeup_errors)}"
            )

    archive_id = project_archive_id(str(row["id"]), str(row["created_at"]), row.get("archive_uid"))
    manifest_dir = state.log_export_dir / ".ipc-archives"
    manifest_path = manifest_dir / f"{archive_id}.json"
    with state.export_lock, state.logger.project_lock(project_id):
        state.logger.remember_project_filename(project_id, row.get("log_filename"))
        sources = state.logger.archive_sources(project_id)
        signatures = {k: _signature(sources[k]) for k in _LOG_KINDS}
        existing = _read_manifest(manifest_path)
        if (
            existing and existing["archive_id"] == archive_id
            and existing["project_id"] == project_id and existing["created_at"] == str(row["created_at"])
            and existing.get("log_digests") == signatures
            and existing.get("foundation") == counts
            and existing.get("title") == row["title"]
            and (content is None or existing["wp_filename"])
            and _complete(state, existing, verify=True)
            and (content is None or (state.wp_export_dir / existing["wp_filename"]).read_text(encoding="utf-8") == content)
        ):
            if existing.get("status") != row["status"]:
                existing["status"] = row["status"]
                _publish_manifest(manifest_path, existing)
            invalidate_project(project_id)
            return existing

        state.wp_export_dir.mkdir(parents=True, exist_ok=True)
        folders = {
            kind: state.log_export_dir / state.logger.KINDS[kind]
            for kind in _LOG_KINDS
        }
        for folder in folders.values():
            folder.mkdir(parents=True, exist_ok=True)
        manifest_dir.mkdir(parents=True, exist_ok=True)

        stem = _available_stem(
            str(row["title"]),
            str(row["id"]),
            state.wp_export_dir,
            tuple(folders.values()),
        )
        wp_filename = f"{stem}.md" if content is not None else ""
        log_filename = f"{stem}.jsonl"
        created: list[Path] = []
        try:
            if content is not None:
                wp_target = state.wp_export_dir / wp_filename
                with wp_target.open("x", encoding="utf-8") as handle:
                    created.append(wp_target)
                    handle.write(content)
            log_counts = {}
            for kind, folder in folders.items():
                target = folder / log_filename
                with target.open("xb") as handle:
                    created.append(target)
                    try:
                        source = sources[kind].open("rb")
                    except FileNotFoundError:
                        source = None
                    if source is not None:
                        with source:
                            for line in source:
                                if not line.endswith(b"\n") or not isinstance(json.loads(line), dict):
                                    raise ValueError(f"Incomplete {kind} log")
                                handle.write(line)
                    handle.flush()
                    os.fsync(handle.fileno())
                log_counts[kind] = state.logger.count_file(target)

            manifest = {
                "version": _ARCHIVE_VERSION,
                "status": row["status"],
                "archive_id": archive_id,
                "project_id": str(row["id"]),
                "title": str(row["title"]),
                "created_at": str(row["created_at"]),
                "updated_at": str(row["updated_at"]),
                "archived_at": datetime.now(UTC).isoformat(),
                "verdict": str(row.get("verdict") or ""),
                "foundation": counts,
                "wp_filename": wp_filename,
                "logs_only": content is None,
                "log_filename": log_filename,
                "log_counts": log_counts,
                "log_digests": signatures,
            }
            if not _complete(state, manifest, verify=True):
                raise OSError("Archive verification failed")
            _publish_manifest(manifest_path, manifest)
            invalidate_project(project_id)
            return manifest
        except Exception:
            for path in created:
                path.unlink(missing_ok=True)
            raise


def _publish_manifest(path: Path, value: dict) -> None:
    temp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as handle:
            temp = Path(handle.name)
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)


def _signature(path: Path) -> str:
    try:
        with path.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()
    except FileNotFoundError:
        return hashlib.sha256(b"").hexdigest()


def _complete(state, record: dict, *, verify: bool = False) -> bool:
    if not record.get("logs_only"):
        doc = state.wp_export_dir / record["wp_filename"]
        if not doc.is_file() or not doc.stat().st_size:
            return False
    counts = record.get("log_counts")
    for kind in _LOG_KINDS:
        path = state.log_export_dir / state.logger.KINDS[kind] / record["log_filename"]
        if not path.is_file():
            return False
        if verify and (not isinstance(record.get("log_digests"), dict) or record["log_digests"].get(kind) != _signature(path)):
            return False
        if verify and (not isinstance(counts, dict) or counts.get(kind) != state.logger.count_file(path)):
            return False
    return True


def list_archived_projects(state) -> list[dict[str, Any]]:
    manifest_dir = state.log_export_dir / ".ipc-archives"
    if not manifest_dir.is_dir():
        return []
    archives: list[dict[str, Any]] = []
    for path in sorted(manifest_dir.glob("*.json")):
        value = _read_manifest(path)
        if value is None:
            continue
        if not _complete(state, value):
            continue
        archives.append(value)
    archives.sort(key=lambda item: (str(item.get("created_at", "")), str(item["archive_id"])))
    return archives


def _foundation_counts(connection, project_id: str) -> dict[str, int]:
    """Snapshot the contract/observation counts the archive records with its files."""

    row = connection.execute(
        project_store.PROJECT_TOTALS_SQL + " WHERE p.id = %s", (project_id,)
    ).fetchone()
    if row is None:
        return {}
    return {
        key: int(row[key] or 0)
        for key in (
            "item_count",
            "open_item_count",
            "observation_count",
            "open_work_count",
            "member_count",
        )
    }


def _read_manifest(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("version") != _ARCHIVE_VERSION:
        return None
    required = {
        "archive_id",
        "project_id",
        "title",
        "created_at",
        "archived_at",
        "wp_filename",
        "log_filename",
    }
    if not required <= value.keys():
        return None
    if value.get("logs_only") is True and value["wp_filename"] == "":
        required.remove("wp_filename")
    elif value.get("logs_only"):
        return None
    for key in required:
        if not isinstance(value.get(key), str) or not value[key]:
            return None
    for key in required.intersection({"wp_filename", "log_filename"}):
        filename = Path(value[key])
        if filename.is_absolute() or filename.name != value[key] or value[key] in {".", ".."}:
            return None
    return value


def _available_stem(
    title: str,
    project_id: str,
    wp_dir: Path,
    log_dirs: tuple[Path, ...],
) -> str:
    base = safe_stem(title, fallback=project_id)
    used_wp = {path.name.casefold() for path in wp_dir.glob("*.md")}
    used_logs = {
        path.name.casefold()
        for folder in log_dirs
        for path in folder.glob("*.jsonl")
    }
    counter = 0
    while True:
        stem = base if counter == 0 else f"{base}{counter:02d}"
        if f"{stem}.md".casefold() not in used_wp and f"{stem}.jsonl".casefold() not in used_logs:
            return stem
        counter += 1
