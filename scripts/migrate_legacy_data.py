#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
from contextlib import closing, contextmanager, nullcontext
import sqlite3
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from alembic import command
from alembic.config import Config

_recovery_logger = logging.getLogger(__name__)

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from backend.core.log_import import convert_log, log_name  # noqa: E402
from backend.persistence.database import Database  # noqa: E402 - repository bootstrap above

GRAPH_TABLES = (
    "settings",
    "projects",
    "attachments",
    "broadcasts",
    "counters",
    "scoped_counters",
)
OPS_TABLES = (
    "sessions",
    "messages",
    "runs",
    "events",
    "session_projects",
    "workflows",
)
SERIAL_TABLES = ("broadcasts", "messages", "events")
LEGACY_PROJECT_STATUS = {
    "created": "created",
    "running": "created",
    "flag_found": "flag_found",
    "wp_writing": "flag_found",
    "memory_writing": "flag_found",
    "completed": "flag_found",
    "solved": "flag_found",
    "stopped": "stopped",
    "timeout": "timeout",
    "infra_error": "infra_error",
    "failed": "failed",
}
JSON_COLUMNS = {
    ("memories", "tags"),
    ("runs", "response_json"),
    ("workflows", "spec_json"),
}

SERVER_DEFAULT_COLUMNS = {
    "settings": {"id", "intent_timeout", "reason_timeout"},
    "projects": {
        "category",
        "status",
        "postprocess_status",
        "runtime_phase",
        "lease_version",
    },
    "broadcasts": {"id"},
    "counters": {"value"},
    "scoped_counters": {"value"},
    "memories": {"tags", "source"},
    "mem_counter": {"value"},
    "messages": {"id"},
    "runs": {"cancel_requested"},
    "events": {"id"},
    "workflows": {"status"},
}

REQUIRED_COLUMNS = {
    "projects": {"id", "title", "created_at", "updated_at"},
    "attachments": {"id", "project_id", "filename", "path", "created_at"},
    "broadcasts": {"title", "flag", "created_at"},
    "counters": {"name"},
    "scoped_counters": {"project_id", "kind"},
    "memories": {"id", "category", "title", "content", "created_at"},
    "mem_counter": {"name"},
    "sessions": {"id", "title", "created_at", "updated_at"},
    "messages": {"session_id", "role", "content", "created_at"},
    "runs": {"id", "session_id", "status", "started_at", "updated_at"},
    "events": {"session_id", "kind", "label", "text", "created_at"},
    "session_projects": {"session_id", "project_id", "created_at"},
    "workflows": {
        "id",
        "source",
        "name",
        "spec_json",
        "spec_digest",
        "created_at",
        "updated_at",
    },
}

PROJECT_CHILD_TABLES = {
    "attachments",
    "scoped_counters",
}
SESSION_CHILD_TABLES = {"messages", "runs", "events", "session_projects"}


@dataclass
class ImportStats:
    imported: dict[str, int] = field(default_factory=dict)
    conflicts: dict[str, int] = field(default_factory=dict)
    created_files: list[Path] = field(default_factory=list)

    def add(self, name: str, *, imported: int = 0, conflicts: int = 0) -> None:
        self.imported[name] = self.imported.get(name, 0) + imported
        self.conflicts[name] = self.conflicts.get(name, 0) + conflicts


class LegacyRowError(ValueError):
    """A legacy row cannot satisfy the target schema without inventing data."""


def _utcnow() -> str:
    return datetime.now(UTC).isoformat()


def _upgrade_database(database_url: str, revision: str) -> None:
    config = Config(str(REPOSITORY_ROOT / "alembic.ini"))
    config.attributes["ipc_database_url"] = database_url
    command.upgrade(config, revision)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_entry(path: Path | None, kind: str) -> dict[str, Any] | None:
    if path is None:
        return None
    resolved = path.resolve()
    entry: dict[str, Any] = {
        "kind": kind,
        "path": str(resolved),
        "exists": resolved.exists(),
    }
    if resolved.is_file():
        entry.update({"size": resolved.stat().st_size, "sha256": _sha256(resolved)})
    elif resolved.is_dir():
        files = sorted(item for item in resolved.rglob("*") if item.is_file())
        digest = hashlib.sha256()
        size = 0
        for item in files:
            relative = item.relative_to(resolved).as_posix()
            file_digest = _sha256(item)
            digest.update(relative.encode("utf-8", "surrogateescape"))
            digest.update(b"\0")
            digest.update(file_digest.encode("ascii"))
            size += item.stat().st_size
        entry.update({"files": len(files), "size": size, "sha256": digest.hexdigest()})
    return entry


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _rows(connection: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    if not _table_exists(connection, table):
        return []
    return [
        dict(row) for row in connection.execute(f'SELECT * FROM "{table}"').fetchall()
    ]


def _json_text(value: Any, fallback: Any) -> str:
    if value in (None, ""):
        return json.dumps(fallback, ensure_ascii=False)
    if isinstance(value, (dict, list, bool, int, float)):
        return json.dumps(value, ensure_ascii=False)
    try:
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        return json.dumps(json.loads(str(value)), ensure_ascii=False)
    except (TypeError, ValueError):
        return json.dumps(fallback, ensure_ascii=False)


def _legacy_tags(value: Any) -> str:
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False)
    if not value:
        return "[]"
    try:
        parsed = json.loads(str(value))
        if isinstance(parsed, list):
            return json.dumps(parsed, ensure_ascii=False)
    except (TypeError, ValueError):
        pass
    return json.dumps(
        [part.strip() for part in str(value).split(",") if part.strip()],
        ensure_ascii=False,
    )


def _legacy_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in {
            "",
            "0",
            "false",
            "no",
            "off",
            "none",
            "null",
        }
    return bool(value)


def _clean_timestamp(value: Any) -> Any:
    """Return NULL for blank legacy timestamps; preserve valid DB values."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return value


def _coerce_counter(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _set_if_blank(row: dict[str, Any], key: str, value: Any) -> None:
    if row.get(key) is None or (isinstance(row.get(key), str) and not row[key].strip()):
        row[key] = value


def _project_row(row: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    _set_if_blank(row, "id", str(row.get("external_id") or "").strip() or None)
    _set_if_blank(
        row, "title", row.get("name") or row.get("external_id") or row.get("id")
    )
    created_at = _clean_timestamp(row.get("created_at")) or _utcnow()
    row["created_at"] = created_at
    row["updated_at"] = _clean_timestamp(row.get("updated_at")) or created_at
    flag = str(row.get("flag") or "").strip() or None
    legacy = str(row.get("status") or "created").strip().lower()
    status = LEGACY_PROJECT_STATUS.get(legacy, "failed")
    if status == "flag_found" and not flag:
        status = "failed"
    row["status"] = status
    row["terminal_reason"] = (
        "legacy import: flag must be re-verified"
        if status == "flag_found"
        else (
            "legacy import: interrupted running project requeued"
            if legacy == "running"
            else None
        )
    )
    row["postprocess_status"] = "not_started"
    row["flag"] = flag
    row["flag_verified_at"] = None
    row["lease_owner"] = None
    row["lease_token"] = None
    row["lease_version"] = 0
    row["lease_expires_at"] = None
    row["last_heartbeat_at"] = None
    wp_path = str(row.get("wp_path") or "").strip()
    copied = None
    if wp_path:
        paths = context.get("writeup_paths", {})
        source = wp_path.replace("\\", "/")
        matches = [key for key in paths if source == key or source.endswith("/" + key)]
        if not matches:
            matches = [key for key in paths if Path(key).name == Path(source).name]
            if len(matches) > 1:
                raise LegacyRowError(f"Ambiguous writeup for {row['id']}: {wp_path}")
        if matches:
            copied = paths[max(matches, key=len)]
        elif "writeup_paths" in context and not Path(wp_path).is_file():
            raise LegacyRowError(f"Missing writeup for {row['id']}: {wp_path}")
    if copied:
        row["wp_path"] = str(copied)
    if row.get("log_filename"):
        row["log_filename"] = log_name(row["log_filename"])
    return row


def _created_row(row: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    row["created_at"] = _clean_timestamp(row.get("created_at")) or _utcnow()
    return row


def _attachment_row(row: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    project_id = str(row.get("project_id") or "")
    filename = Path(str(row.get("filename") or row.get("path") or "").replace("\\", "/")).name
    row["filename"] = filename
    relative = Path(project_id) / "attachments" / filename
    candidate = context.get("project_paths", {}).get(relative.as_posix())
    if candidate is None and "project_paths" not in context:
        candidate = context["artifact_root"] / "projects" / relative
    if candidate is None or not candidate.is_file():
        raise LegacyRowError(f"Missing source attachment: {relative}")
    row["path"] = str(candidate)
    row["filename"] = candidate.name
    row["created_at"] = _clean_timestamp(row.get("created_at")) or _utcnow()
    return row


def _memory_row(row: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    row["tags"] = _legacy_tags(row.get("tags"))
    if str(row.get("project_id") or "") not in context["project_ids"]:
        row["project_id"] = None
    row["category"] = str(row.get("category") or "lessons")
    row["source"] = str(row.get("source") or "legacy")
    row["created_at"] = _clean_timestamp(row.get("created_at")) or _utcnow()
    return row


def _run_row(row: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    row["cancel_requested"] = _legacy_bool(row.get("cancel_requested"))
    status = str(row.get("status") or "abandoned").strip().lower()
    if status == "running":
        row["status"] = "abandoned"
        row["error"] = row.get("error") or "legacy import: interrupted run abandoned"
    else:
        row["status"] = status
    if row.get("response_json") not in (None, ""):
        row["response_json"] = _json_text(row.get("response_json"), {})
    else:
        row["response_json"] = None
    row["started_at"] = _clean_timestamp(row.get("started_at")) or _utcnow()
    row["updated_at"] = _clean_timestamp(row.get("updated_at")) or row["started_at"]
    return row


def _session_row(row: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    row["created_at"] = _clean_timestamp(row.get("created_at")) or _utcnow()
    row["updated_at"] = _clean_timestamp(row.get("updated_at")) or row["created_at"]
    _set_if_blank(row, "title", row.get("id") or "legacy session")
    return row


def _message_row(row: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    row["created_at"] = _clean_timestamp(row.get("created_at")) or _utcnow()
    return row


def _workflow_row(row: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    row["spec_json"] = _json_text(row.get("spec_json"), {})
    if str(row.get("session_id") or "") not in _context.get("session_ids", set()):
        row["session_id"] = None
    _set_if_blank(row, "source", "legacy")
    _set_if_blank(row, "name", row.get("id") or "legacy workflow")
    _set_if_blank(
        row, "spec_digest", hashlib.sha256(row["spec_json"].encode("utf-8")).hexdigest()
    )
    row["created_at"] = _clean_timestamp(row.get("created_at")) or _utcnow()
    row["updated_at"] = _clean_timestamp(row.get("updated_at")) or row["created_at"]
    return row


def _broadcast_row(row: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    if str(row.get("project_id") or "") not in context["project_ids"]:
        row["project_id"] = None
    row["created_at"] = _clean_timestamp(row.get("created_at")) or _utcnow()
    return row


def _event_row(row: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    if str(row.get("run_id") or "") not in context.get("run_ids", set()):
        row["run_id"] = None
    _set_if_blank(row, "kind", "event")
    _set_if_blank(row, "label", row.get("kind") or "legacy")
    _set_if_blank(row, "text", "")
    row["created_at"] = _clean_timestamp(row.get("created_at")) or _utcnow()
    return row


def _counter_row(row: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    if row.get("value") is not None:
        row["value"] = _coerce_counter(row["value"])
    return row


def _serial_row(row: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    """Accept integer SQLite ids, but let PostgreSQL allocate bad/missing ids."""
    value = row.get("id")
    if not _valid_serial_id(value):
        row.pop("id", None)
    else:
        try:
            row["id"] = int(value)
        except (TypeError, ValueError):
            row.pop("id", None)
    return row


def _valid_serial_id(value: Any) -> bool:
    try:
        return value not in (None, "") and int(value) > 0
    except (TypeError, ValueError):
        return False


def _sync_serial_sequence(target, table: str) -> None:
    """Advance a serial/identity sequence after explicit legacy ids."""
    sequence_row = target.execute(
        "SELECT pg_get_serial_sequence(%s, 'id') AS sequence_name",
        (table,),
    ).fetchone()
    sequence_name = sequence_row.get("sequence_name") if sequence_row else None
    if not sequence_name:
        return
    max_row = target.execute(f'SELECT MAX(id) AS max_id FROM "{table}"').fetchone()
    max_id = max_row.get("max_id") if max_row else None
    if max_id is None:
        return
    state = target.execute(
        f"SELECT last_value, is_called FROM {sequence_name}"
    ).fetchone()
    if (
        state
        and bool(state.get("is_called"))
        and int(state.get("last_value") or 0) >= int(max_id)
    ):
        return
    target.execute(
        "SELECT setval(%s::regclass, %s, true)", (sequence_name, int(max_id))
    )


def _refresh_context(target, context: dict[str, Any]) -> None:
    """Refresh parent keys inside the current transaction after each batch."""
    context["project_ids"] = {
        str(row["id"]) for row in target.execute('SELECT id FROM "projects"').fetchall()
    }
    context["session_ids"] = {
        str(row["id"]) for row in target.execute('SELECT id FROM "sessions"').fetchall()
    }
    context["run_ids"] = {
        str(row["id"]) for row in target.execute('SELECT id FROM "runs"').fetchall()
    }


def _orphaned_parent(
    table: str, row: Mapping[str, Any], context: Mapping[str, Any]
) -> bool:
    project_id = str(row.get("project_id") or "")
    if project_id and project_id in context.get("blocked_projects", set()):
        return True
    if table in PROJECT_CHILD_TABLES and project_id not in context.get(
        "project_ids", set()
    ):
        return True
    if table in SESSION_CHILD_TABLES:
        return str(row.get("session_id") or "") not in context.get("session_ids", set())
    return False


TRANSFORMS: dict[str, Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]] = {
    "projects": _project_row,
    "attachments": _attachment_row,
    "broadcasts": _broadcast_row,
    "memories": _memory_row,
    "runs": _run_row,
    "events": _event_row,
    "sessions": _session_row,
    "messages": _message_row,
    "session_projects": _created_row,
    "counters": _counter_row,
    "scoped_counters": _counter_row,
    "mem_counter": _counter_row,
    "workflows": _workflow_row,
}

for _serial_table in SERIAL_TABLES:
    TRANSFORMS.setdefault(_serial_table, _serial_row)


TARGET_COLUMNS: dict[str, tuple[str, ...]] = {
    "settings": ("id", "intent_timeout", "reason_timeout"),
    "projects": (
        "id",
        "external_id",
        "title",
        "category",
        "status",
        "postprocess_status",
        "terminal_reason",
        "flag",
        "flag_verified_at",
        "wp_path",
        "log_filename",
        "runtime_phase",
        "runtime_error",
        "created_at",
        "updated_at",
        "reason_worker",
        "reason_trigger",
        "reason_started_at",
        "reason_last_heartbeat_at",
        "lease_owner",
        "lease_token",
        "lease_version",
        "lease_expires_at",
        "last_heartbeat_at",
    ),
    "attachments": ("id", "project_id", "filename", "path", "created_at"),
    "broadcasts": ("id", "project_id", "title", "flag", "created_at"),
    "counters": ("name", "value"),
    "scoped_counters": ("project_id", "kind", "value"),
    "memories": (
        "id",
        "category",
        "title",
        "content",
        "tags",
        "project_id",
        "source",
        "created_at",
    ),
    "mem_counter": ("name", "value"),
    "sessions": ("id", "title", "created_at", "updated_at"),
    "messages": ("id", "session_id", "role", "content", "created_at"),
    "runs": (
        "id",
        "session_id",
        "status",
        "cancel_requested",
        "response_json",
        "error",
        "started_at",
        "updated_at",
        "finished_at",
    ),
    "events": ("id", "session_id", "run_id", "kind", "label", "text", "created_at"),
    "session_projects": ("session_id", "project_id", "created_at"),
    "workflows": (
        "id",
        "session_id",
        "source",
        "name",
        "spec_json",
        "spec_digest",
        "status",
        "confirmed_digest",
        "capability_hash",
        "created_at",
        "updated_at",
    ),
}


CONFLICT_COLUMNS: dict[str, tuple[str, ...]] = {
    "settings": ("id",),
    "projects": ("id",),
    "attachments": ("id", "project_id"),
    "broadcasts": ("id",),
    "counters": ("name",),
    "scoped_counters": ("project_id", "kind"),
    "memories": ("id",),
    "mem_counter": ("name",),
    "sessions": ("id",),
    "messages": ("id",),
    "runs": ("id",),
    "events": ("id",),
    "session_projects": ("session_id", "project_id"),
    "workflows": ("id",),
}


def _import_rows(
    target, table: str, rows: Iterable[Mapping[str, Any]], context: dict[str, Any]
) -> tuple[int, int]:
    columns = TARGET_COLUMNS[table]
    conflict = CONFLICT_COLUMNS[table]
    imported = 0
    conflicts = 0
    transform = TRANSFORMS.get(table)
    source_rows = list(rows)
    if table in SERIAL_TABLES:
        source_rows.sort(key=lambda source: not _valid_serial_id(source.get("id")))
    for source in source_rows:
        row = dict(source)
        if table == "projects" and str(row.get("id") or row.get("external_id") or "").strip() in context.get("blocked_projects", set()):
            conflicts += 1
            continue
        if row.get("project_id") in context.get("blocked_projects", set()):
            conflicts += 1
            continue
        source_columns = set(row)
        if table == "settings":
            row.setdefault("id", 1)
            source_columns.add("id")
        if table in SERIAL_TABLES:
            row = _serial_row(row, context)
            if "id" not in row:
                _sync_serial_sequence(target, table)
        if transform is not None:
            row = transform(row, context)
        missing = sorted(
            column
            for column in REQUIRED_COLUMNS.get(table, set())
            if row.get(column) is None
        )
        if missing:
            raise LegacyRowError(
                f"{table} row cannot be imported; missing required column(s): {', '.join(missing)}"
            )
        if _orphaned_parent(table, row, context):
            conflicts += 1
            continue

        insert_columns = tuple(
            column
            for column in columns
            if column in row
            and row[column] is not None
            and not (
                column not in source_columns
                and column in SERVER_DEFAULT_COLUMNS.get(table, set())
                and column not in REQUIRED_COLUMNS.get(table, set())
            )
        )
        if table == "settings" and "id" not in insert_columns:
            insert_columns = ("id",) + insert_columns
            row["id"] = 1
        if not insert_columns:
            conflicts += 1
            continue
        placeholders = [
            "%s::jsonb" if (table, column) in JSON_COLUMNS else "%s"
            for column in insert_columns
        ]
        sql = (
            f'INSERT INTO "{table}" ({", ".join(insert_columns)}) '
            f"VALUES ({', '.join(placeholders)}) "
            f"ON CONFLICT ({', '.join(conflict)}) DO NOTHING"
        )
        values = [row[column] for column in insert_columns]
        if table == "settings" and {"reason_timeout", "intent_timeout"}.intersection(insert_columns):
            updates = ", ".join(f"{key} = EXCLUDED.{key}" for key in insert_columns if key != "id")
            sql = sql.removesuffix("DO NOTHING") + f"DO UPDATE SET {updates} WHERE settings.intent_timeout = 30 AND settings.reason_timeout = 30"
        if table in {"counters", "scoped_counters", "mem_counter"} and "value" in insert_columns:
            sql = sql.removesuffix("DO NOTHING") + (
                f'DO UPDATE SET value = GREATEST("{table}".value, EXCLUDED.value)'
            )
        cursor = target.execute(sql, values)
        if cursor.rowcount:
            imported += 1
        else:
            if table == "projects":
                context.setdefault("blocked_projects", set()).add(str(row["id"]))
            conflicts += 1
    if table in SERIAL_TABLES:
        _sync_serial_sequence(target, table)
    return imported, conflicts


def _open_legacy(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _import_sqlite(
    database: Database,
    path: Path | None,
    tables: Iterable[str],
    context: dict[str, Any],
    stats: ImportStats,
) -> None:
    if path is None or not path.is_file():
        return
    with closing(_open_legacy(path)) as source, database.connect() as target:
        for table in tables:
            _refresh_context(target, context)
            values = _rows(source, table)
            if not values:
                continue
            imported, conflicts = _import_rows(target, table, values, context)
            stats.add(table, imported=imported, conflicts=conflicts)
        _refresh_context(target, context)


def _copy_file(source: Path, destination: Path) -> tuple[Path, bool]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file():
        if _sha256(source) == _sha256(destination):
            return destination, False
        destination = destination.with_name(
            f"{destination.stem}.legacy-{_sha256(source)[:10]}{destination.suffix}"
        )
        if destination.is_file():
            if _sha256(source) != _sha256(destination):
                raise LegacyRowError(f"Conflict copy differs from source: {destination}")
            return destination, False
    with source.open("rb") as incoming:
        output = destination.open("xb")
        try:
            with output:
                shutil.copyfileobj(incoming, output)
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
    return destination, True


def _copy_tree(
    source: Path | None,
    destination: Path,
    stats: ImportStats,
    key: str,
    suffixes: set[str] | None = None,
    *,
    skip_roots: set[str] | None = None,
    skip_logs: set[str] | None = None,
) -> dict[str, Path]:
    copied: dict[str, Path] = {}
    if source is None or not source.is_dir():
        return copied
    for item in sorted(path for path in source.rglob("*") if path.is_file()):
        if suffixes is not None and item.suffix.lower() not in suffixes:
            continue
        relative = item.relative_to(source)
        if skip_roots and relative.parts[0] in skip_roots:
            stats.add(key, conflicts=1)
            continue
        if skip_logs and log_name(item.name).casefold() in skip_logs:
            stats.add(key, conflicts=1)
            continue
        target = destination / relative
        if key in {"log_artifacts", "log_exports"} and ".ipc-archives" not in item.relative_to(source).parts:
            target = target.with_name(log_name(item.name))
            created = convert_log(item, target)
        else:
            target, created = _copy_file(item, target)
        if created:
            stats.created_files.append(target)
        copied[item.relative_to(source).as_posix()] = target
        stats.add(key, imported=int(created), conflicts=int(not created))
    return copied


def _parse_memory_markdown(path: Path) -> dict[str, Any] | None:
    if path.name == "_index.md":
        return None
    text = path.read_text(encoding="utf-8", errors="replace")
    metadata: dict[str, Any] = {}
    body = text
    if text.startswith("---\n"):
        marker = text.find("\n---", 4)
        if marker >= 0:
            parsed = yaml.safe_load(text[4:marker]) or {}
            if isinstance(parsed, dict):
                metadata = parsed
            body = text[marker + 4 :].lstrip("\r\n")
    lines = body.splitlines()
    title = next(
        (line[2:].strip() for line in lines if line.startswith("# ")), path.stem
    )
    if lines and lines[0].startswith("# "):
        content = "\n".join(lines[1:]).lstrip()
    else:
        content = body.strip()
    if metadata.get("ipc_note") == 1 and "title" in metadata:
        title = str(metadata["title"])
        content = body.removeprefix(f"# {title}\n\n").rsplit("\n<!-- ipc:footer -->\n", 1)[0].removesuffix("\n")
    memory_id = str(metadata.get("id") or path.stem).strip()
    if not memory_id or not content:
        return None
    category = str(metadata.get("category") or path.parent.name or "lessons").strip()
    tags = metadata.get("tags") or []
    return {
        "id": memory_id,
        "category": category,
        "title": title,
        "content": content,
        "tags": _legacy_tags(tags),
        "project_id": str(metadata.get("project") or "").strip() or None,
        "source": str(metadata.get("source") or "legacy-markdown"),
        "created_at": str(
            metadata.get("created_at")
            or datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
        ),
    }


def _import_memory_markdown(
    database: Database, source: Path | None, context: dict[str, Any], stats: ImportStats
) -> None:
    if source is None or not source.is_dir():
        return
    values = [
        value
        for path in sorted(source.rglob("*.md"))
        if (value := _parse_memory_markdown(path))
    ]
    if values:
        with database.connect() as target:
            _refresh_context(target, context)
            imported, conflicts = _import_rows(target, "memories", values, context)
        stats.add("memory_markdown", imported=imported, conflicts=conflicts)


def _reset_sequences(database: Database) -> None:
    with database.connect() as connection:
        connection.execute("SELECT value FROM counters WHERE name = 'project' FOR UPDATE")
        connection.execute(
            "UPDATE counters SET value = GREATEST(value, COALESCE("
            "(SELECT MAX(substring(id FROM 6)::bigint) FROM projects WHERE id ~ '^proj_[0-9]+$'), 0)) "
            "WHERE name = 'project'"
        )
        for table in SERIAL_TABLES:
            _sync_serial_sequence(connection, table)


def _start_run(database: Database, manifest: list[dict[str, Any]]) -> int:
    with database.connect() as connection:
        row = connection.execute(
            "INSERT INTO migration_runs (source_manifest, status) VALUES (%s::jsonb, 'running') RETURNING id",
            (json.dumps(manifest, ensure_ascii=False),),
        ).fetchone()
    return int(row["id"])


def _finish_run(
    database: Database, run_id: int, stats: ImportStats, error: str | None = None
) -> None:
    with database.connect() as connection:
        connection.execute(
            """
            UPDATE migration_runs
            SET status = %s, imported_counts = %s::jsonb, conflict_counts = %s::jsonb,
                error = %s, finished_at = now()
            WHERE id = %s
            """,
            (
                "failed" if error else "completed",
                json.dumps(stats.imported, ensure_ascii=False),
                json.dumps(stats.conflicts, ensure_ascii=False),
                error,
                run_id,
            ),
        )


def _paths(args: argparse.Namespace) -> dict[str, Path | None]:
    root = args.legacy_root.resolve()

    def explicit(value: Path | None, default: Path) -> Path:
        return value.resolve() if value else default

    return {
        "graph_db": explicit(args.graph_db, root / "data" / "graph.db"),
        "memory_db": explicit(args.memory_db, root / "data" / "memory.db"),
        "ops_db": explicit(args.ops_db, root / "data" / "ops-agent" / "history.db"),
        "projects": explicit(args.projects_dir, root / "projects"),
        "writeups": explicit(args.writeups_dir, root / "wp"),
        "writeup_exports": explicit(args.writeup_export_dir, root / "exports" / "Wp"),
        "logs": explicit(args.logs_dir, root / "logs"),
        "log_exports": explicit(args.log_export_dir, root / "exports" / "logs"),
        "memory_markdown": explicit(args.memory_markdown_dir, root / "memory"),
        "memory_exports": explicit(args.memory_export_dir, root / "exports" / "memory"),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy-root", type=Path, default=Path("."))
    parser.add_argument("--graph-db", type=Path)
    parser.add_argument("--memory-db", type=Path)
    parser.add_argument("--ops-db", type=Path)
    parser.add_argument("--projects-dir", type=Path)
    parser.add_argument("--writeups-dir", type=Path)
    parser.add_argument("--writeup-export-dir", type=Path)
    parser.add_argument("--logs-dir", type=Path)
    parser.add_argument("--log-export-dir", type=Path)
    parser.add_argument("--memory-markdown-dir", type=Path)
    parser.add_argument("--memory-export-dir", type=Path)
    parser.add_argument(
        "--artifact-root",
        type=Path,
        default=Path(os.environ.get("IPC_ARTIFACT_ROOT", "data/artifacts")),
    )
    parser.add_argument(
        "--database-url", default=os.environ.get("IPC_DATABASE_URL", "")
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the resolved manifest only"
    )
    return parser


class _Batch:
    def __init__(self, connection):
        self.connection = connection

    def connect(self):
        return nullcontext(self.connection)


@contextmanager
def _import_batch(database: Database, pending: ImportStats):
    try:
        with database.connect() as connection:
            yield _Batch(connection)
    except BaseException:
        for path in reversed(pending.created_files):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                _recovery_logger.exception("Cannot roll back imported file %s", path)
        raise


def run(args: argparse.Namespace) -> dict[str, Any]:
    sources = _paths(args)
    artifact_root = args.artifact_root.resolve()
    manifest = [
        entry
        for key, path in sources.items()
        if (entry := _source_entry(path, key)) is not None
    ]
    result: dict[str, Any] = {
        "started_at": _utcnow(),
        "artifact_root": str(artifact_root),
        "sources": manifest,
    }
    if args.dry_run:
        result["status"] = "dry_run"
        return result

    legacy = sources["graph_db"]
    source_projects = []
    if legacy and legacy.is_file():
        with closing(_open_legacy(legacy)) as source:
            for table in ("facts", "intents", "intent_sources", "agents", "agent_links", "hints"):
                if _table_exists(source, table) and source.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone():
                    raise LegacyRowError(f"Cannot import obsolete table {table}; no files or rows changed")
            source_projects = _rows(source, "projects")
    database = Database(args.database_url or None)
    _upgrade_database(database.dsn, "head")
    database.open()
    stats = ImportStats()
    run_id = _start_run(database, manifest)
    result["migration_run_id"] = run_id
    error: str | None = "Import interrupted before commit"
    try:
        pending = ImportStats()
        with _import_batch(database, pending) as batch:
            with batch.connect() as connection:
                connection.execute("SELECT value FROM counters WHERE name = 'project' FOR UPDATE")
                owners = connection.execute(
                    "SELECT id, log_filename FROM projects UNION ALL "
                    "SELECT project_id AS id, log_filename FROM project_file_cleanup"
                ).fetchall()
            existing_ids = {row["id"] for row in owners}
            reserved_logs = {log_name(row["log_filename"] or f"{row['id']}.jsonl").casefold() for row in owners}
            blocked = set()
            incoming_logs = set()
            for row in source_projects:
                pid = str(row.get("id") or row.get("external_id") or "").strip()
                name = log_name(row.get("log_filename") or f"{pid}.jsonl").casefold()
                if pid in existing_ids:
                    blocked.add(pid)
                    reserved_logs.add(name)
                elif name in reserved_logs or name in incoming_logs:
                    raise LegacyRowError(f"Log filename already assigned: {name}")
                else:
                    incoming_logs.add(name)
            if incoming_logs & reserved_logs:
                raise LegacyRowError("Incoming log filename conflicts with a skipped project")
            project_paths = _copy_tree(
                sources["projects"], artifact_root / "projects", pending, "project_artifacts",
                skip_roots=existing_ids,
            )
            writeup_paths = _copy_tree(
                sources["writeups"],
                artifact_root / "writeups",
                pending,
                "writeup_artifacts",
                {".md"},
            )
            _copy_tree(
                sources["writeup_exports"],
                artifact_root / "exports" / "writeups",
                pending,
                "writeup_exports",
                {".md"},
            )
            _copy_tree(
                sources["logs"],
                artifact_root / "logs",
                pending,
                "log_artifacts",
                {".jsonl", ".json", ".log"},
                skip_logs=reserved_logs,
            )
            _copy_tree(
                sources["log_exports"],
                artifact_root / "exports" / "logs",
                pending,
                "log_exports",
                {".jsonl", ".json", ".log"},
            )
            _copy_tree(
                sources["memory_markdown"],
                artifact_root / "exports" / "memory",
                pending,
                "memory_artifacts",
                {".md"},
            )
            _copy_tree(
                sources["memory_exports"],
                artifact_root / "exports" / "memory",
                pending,
                "memory_exports",
                {".md"},
            )
            with batch.connect() as connection:
                project_ids = {
                    row["id"]
                    for row in connection.execute("SELECT id FROM projects").fetchall()
                }
            context = {
                "artifact_root": artifact_root,
                "writeup_paths": writeup_paths,
                "project_paths": project_paths,
                "blocked_projects": blocked,
                "project_ids": project_ids,
            }
            _import_sqlite(batch, sources["graph_db"], GRAPH_TABLES, context, pending)
            with batch.connect() as connection:
                context["project_ids"] = {
                    row["id"]
                    for row in connection.execute("SELECT id FROM projects").fetchall()
                }
            _import_sqlite(
                batch, sources["memory_db"], ("memories", "mem_counter"), context, pending
            )
            _import_memory_markdown(batch, sources["memory_markdown"], context, pending)
            _import_memory_markdown(batch, sources["memory_exports"], context, pending)
            _import_sqlite(batch, sources["ops_db"], OPS_TABLES, context, pending)
            _reset_sequences(batch)
        stats = pending
        error = None
        result.update(
            {
                "status": "completed",
                "imported": stats.imported,
                "conflicts": stats.conflicts,
            }
        )
        return result
    except BaseException as exc:
        if error is not None:
            error = f"{type(exc).__name__}: {exc}"[:4000]
        result.update({"status": "failed", "error": error})
        raise
    finally:
        try:
            database.open()
            _finish_run(database, run_id, stats, error=error)
        finally:
            database.close()


def main() -> int:
    args = build_parser().parse_args()
    try:
        result = run(args)
    except Exception as exc:
        _recovery_logger.debug('Error handled in main', exc_info=True)
        print(
            json.dumps(
                {"status": "failed", "error": f"{type(exc).__name__}: {exc}"},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
