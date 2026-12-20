from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def log_name(value: str) -> str:
    if not value or Path(value).name != value or value in {".", ".."} or "\\" in value:
        raise ValueError("invalid log filename")
    stem, _, suffix = value.rpartition(".")
    return (stem if stem and suffix.lower() in {"log", "json", "jsonl"} else value) + ".jsonl"


def convert_log(source: Path, target: Path) -> bool:
    # Conversion is one-way. Never replace a different stream on a retry.
    source_text = source.read_text(encoding="utf-8-sig").strip()
    if not source_text:
        entries = []
    elif source_text.startswith("["):
        entries = json.loads(source_text)
    else:
        try:
            entries = [json.loads(source_text)]
        except json.JSONDecodeError:
            entries = [json.loads(line) for line in source_text.split("\n") if line.strip()]
    if not all(isinstance(entry, dict) for entry in entries):
        raise ValueError(f"Expected log objects in {source.name}")
    data = b"".join((json.dumps(item, ensure_ascii=False) + "\n").encode() for item in entries)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if target.read_bytes() != data:
            raise FileExistsError(f"Conflicting JSONL log: {target.name}")
        return False
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as fh:
        tmp = Path(fh.name)
        try:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        except BaseException:
            fh.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        if tmp.read_bytes() != data:
            raise OSError(f"Log conversion verification failed: {source.name}")
        os.link(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def migrate_logs(state) -> None:
    # Only the four log directories contain events; manifests are metadata.
    backup = state.artifact_root / ".log-backup"
    converted = []
    for root in (state.logs_dir, state.log_export_dir):
        for sub in state.logger.KINDS.values():
            for source in (root / sub).glob("*"):
                if source.suffix.lower() not in {".log", ".json"} or not source.is_file():
                    continue
                target = source.with_name(log_name(source.name))
                convert_log(source, target)
                converted.append(source)
    for path in (state.log_export_dir / ".ipc-archives").glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        old = record.get("log_filename") if isinstance(record, dict) else None
        if not isinstance(old, str) or not old.endswith((".log", ".json")):
            continue
        try:
            new = log_name(old)
        except ValueError:
            continue
        record["log_filename"] = new
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as fh:
            tmp = Path(fh.name)
            json.dump(record, fh, ensure_ascii=False, indent=2)
        tmp.replace(path)
    with state.db.connect() as conn:
        for table, key in (("projects", "id"), ("project_file_cleanup", "project_id")):
            rows = conn.execute(
                f"SELECT {key}, log_filename FROM {table} WHERE log_filename IS NOT NULL "
                "AND log_filename <> '' AND right(log_filename, 6) <> '.jsonl' FOR UPDATE"
            ).fetchall()
            for row in rows:
                conn.execute(f"UPDATE {table} SET log_filename = %s WHERE {key} = %s",
                             (log_name(row["log_filename"]), row[key]))
    for source in converted:
        dest = backup / source.relative_to(state.artifact_root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            if dest.read_bytes() != source.read_bytes():
                raise FileExistsError(f"Conflicting backup: {dest.name}")
            source.unlink()
        else:
            source.rename(dest)
