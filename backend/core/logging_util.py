from __future__ import annotations

import hashlib
import logging
import json
import os
import threading
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from backend.core.log_import import log_name
from backend.core.redaction import redact_flag


def _utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class IPCLogger:
    KINDS: ClassVar[dict] = {
        "project": "project_logs",
        "tool": "tool_logs",
        "llm": "llm_logs",
        "memory": "memory_logs",
    }

    def __init__(
        self,
        root: str | Path = "logs",
        enabled: bool = True,
        project_filename_resolver: Callable[[str], str | None] | None = None,
    ):
        self.root = Path(root)
        self._enabled = enabled
        self._lock = threading.Lock()
        self._file_locks = tuple(threading.RLock() for _ in range(64))
        self._stats_cache: dict[Path, dict] = {}
        self._filename_cache: dict[str, str] = {}
        self._project_locks = tuple(threading.RLock() for _ in range(64))
        self._pending: dict[str, deque[tuple[str, str]]] = {}
        self._pending_bytes = 0
        self._project_filename_resolver = project_filename_resolver

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, value: bool) -> None:
        self._enabled = value

    def remember_project_filename(self, project_id: str, filename: str | None) -> None:
        if not project_id or not filename:
            return
        with self._project_locks[hash(project_id) % len(self._project_locks)]:
            self._filename_cache[project_id] = log_name(filename)

    def project_lock(self, project_id: str) -> threading.RLock:
        return self._project_locks[hash(project_id) % len(self._project_locks)]

    def archive_sources(self, project_id: str) -> dict[str, Path]:
        filename = self._project_filename(project_id)
        return {kind: self.root / folder / filename for kind, folder in self.KINDS.items()}

    def _path_lock(self, path: Path) -> threading.RLock:
        return self._file_locks[hash(path) % len(self._file_locks)]

    def _file(self, kind: str, project_id: str | None) -> Path:
        sub = self.KINDS.get(kind, "project_logs")
        folder = self.root / sub
        if project_id in (None, "", "startup"):
            folder = folder / ".system"
        folder.mkdir(parents=True, exist_ok=True)
        name = self._project_filename(project_id) if project_id else "global.jsonl"
        return folder / name

    def _project_filename(self, project_id: str) -> str:
        with self._project_locks[hash(project_id) % len(self._project_locks)]:
            filename = self._filename_cache.get(project_id)
            if not filename:
                resolved = self._project_filename_resolver(project_id) if self._project_filename_resolver else None
                filename = log_name(resolved or f"{project_id}.jsonl")
                if resolved:
                    self._filename_cache[project_id] = filename
            queue = self._pending.get(project_id)
            while queue:
                kind, payload = queue[0]
                folder = self.root / self.KINDS.get(kind, "project_logs")
                if project_id == "startup":
                    folder /= ".system"
                folder.mkdir(parents=True, exist_ok=True)
                self._append(folder / filename, payload)
                with self._lock:
                    queue.popleft()
                    self._pending_bytes -= len(payload.encode())
                    if not queue:
                        self._pending.pop(project_id, None)
            return filename

    @staticmethod
    def _file_id(stat) -> str:
        return f"{stat.st_dev}:{stat.st_ino}"

    @staticmethod
    def _fingerprint(handle, offset: int) -> str:
        handle.seek(max(0, offset - 256))
        return hashlib.blake2s(handle.read(min(offset, 256)), digest_size=12).hexdigest()

    @staticmethod
    def _public_stats(stats: dict) -> dict:
        return {
            "entry_count": stats["entry_count"],
            "file_id": stats["file_id"],
            "size": stats["size"],
            "scan_offset": stats["scan_offset"],
        }

    def file_stats(self, path: str | Path) -> dict:
        path = Path(path)
        with self._path_lock(path):
            try:
                stat = path.stat()
            except FileNotFoundError:
                self._stats_cache.pop(path, None)
                return {"entry_count": 0, "file_id": "", "size": 0, "scan_offset": 0}
            identity = self._file_id(stat)
            cached = self._stats_cache.get(path)
            if (
                cached
                and cached["file_id"] == identity
                and cached["size"] == stat.st_size
                and cached["mtime_ns"] == stat.st_mtime_ns
            ):
                return self._public_stats(cached)

            offset = 0
            count = 0
            if (
                cached
                and cached["file_id"] == identity
                and stat.st_size > cached["size"]
            ):
                offset = cached["scan_offset"]
                count = cached["entry_count"]
            with path.open("rb") as handle:
                if offset and cached["fingerprint"] != self._fingerprint(handle, offset):
                    offset = count = 0
                handle.seek(offset)
                data = handle.read(stat.st_size - offset)
                fingerprint = self._fingerprint(handle, offset + data.rfind(b"\n") + 1)
            complete_end = data.rfind(b"\n") + 1
            for line in data[:complete_end].splitlines():
                try:
                    entry = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(entry, dict):
                    count += 1
            stats = {
                "entry_count": count,
                "file_id": identity,
                "size": stat.st_size,
                "scan_offset": offset + complete_end,
                "fingerprint": fingerprint,
                "mtime_ns": stat.st_mtime_ns,
            }
            self._stats_cache[path] = stats
            return self._public_stats(stats)

    def count_file(self, path: str | Path) -> int:
        return self.file_stats(path)["entry_count"]

    def log(self, log_kind: str, event: str, project_id: str | None = None, **fields) -> None:
        """Append one log record.

        ``log_kind`` selects the destination stream.  Keep that name distinct
        from a record's optional ``kind`` field: IPC runtime events legitimately
        mirror their own kind (for example ``tool`` or ``status``) into the LLM
        log, and using ``kind`` for both caused ``multiple values`` failures.
        """
        if not self._enabled:
            return
        safe_fields = dict(fields)
        for key in ("flag", "candidate", "normalized_flag", "secret", "password", "token"):
            if key in safe_fields and safe_fields[key] is not None:
                safe_fields[key] = redact_flag(str(safe_fields[key]))
        record = {"ts": _utcnow(), "event": event, "project_id": project_id, **safe_fields}
        payload = json.dumps(record, ensure_ascii=False) + "\n"
        with self._project_locks[hash(project_id) % len(self._project_locks)]:
            try:
                path = self._file(log_kind, project_id)
                self._append(path, payload)
            except Exception:
                if not project_id:
                    raise
                with self._lock:
                    size = len(payload.encode())
                    if self._pending_bytes + size > 4 * 1024 * 1024:
                        raise RuntimeError("Log retry buffer is full") from None
                    self._pending.setdefault(project_id, deque()).append((log_kind, payload))
                    self._pending_bytes += size
                logging.getLogger(__name__).warning("Log unavailable; queued record for %s", project_id)

    def _append(self, path: Path, payload: str) -> None:
        with self._path_lock(path):
            try:
                before = path.stat()
            except FileNotFoundError:
                before = None
            data = payload.encode("utf-8")
            with path.open("a+b") as fh:
                if fh.tell():
                    fh.seek(-1, os.SEEK_END)
                    if fh.read(1) != b"\n":
                        data = b"\n" + data
                fh.write(data)
            cached = self._stats_cache.get(path)
            if cached is None:
                return
            after = path.stat()
            if (
                before is not None
                and cached["file_id"] == self._file_id(before)
                and cached["mtime_ns"] == before.st_mtime_ns
                and cached["size"] == before.st_size
                and cached["scan_offset"] == before.st_size
                and after.st_size == before.st_size + len(data)
                and not data.startswith(b"\n")
            ):
                with path.open("rb") as handle:
                    fingerprint = self._fingerprint(handle, after.st_size)
                self._stats_cache[path] = {
                    **cached,
                    "fingerprint": fingerprint,
                    "entry_count": cached["entry_count"] + 1,
                    "size": after.st_size,
                    "scan_offset": after.st_size,
                    "mtime_ns": after.st_mtime_ns,
                }
            else:
                self._stats_cache.pop(path, None)

    def project(self, event: str, project_id: str, **f) -> None:
        self.log("project", event, project_id, **f)

    def tool(self, event: str, project_id: str, **f) -> None:
        self.log("tool", event, project_id, **f)

    def llm(self, event: str, project_id: str, **f) -> None:
        self.log("llm", event, project_id, **f)

    def memory(self, event: str, project_id: str | None = None, **f) -> None:
        self.log("memory", event, project_id, **f)

    def read_log(self, kind: str, project_id: str | None, limit: int | None = 500) -> list[dict]:
        path = self._file(kind, project_id)
        return self._tail(path, limit)

    def read_tail_page(self, kind: str, project_id: str | None, limit: int | None = 500) -> dict:
        """Newest records plus the byte cursor a client should poll from."""

        return self.read_file_tail_page(self._file(kind, project_id), limit)

    @staticmethod
    def read_file_tail_page(path: str | Path, limit: int | None = 500) -> dict:
        """Tail a log file and return the offset that follows the records read."""

        path = Path(path)
        if not path.is_file():
            return {"entries": [], "next_offset": 0, "file_id": "", "has_more": False}
        with path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            entries, offset = IPCLogger._tail_handle(handle, stat.st_size, limit)
            fingerprint = IPCLogger._fingerprint(handle, offset)
        return {
            "entries": entries,
            "next_offset": offset,
            "file_id": IPCLogger._file_id(stat),
            "fingerprint": fingerprint,
            "has_more": False,
        }

    @staticmethod
    def read_file(path: str | Path, limit: int | None = 500) -> list[dict]:
        """Read an exported IPC JSONL log without creating a live log file."""

        return IPCLogger._tail(Path(path), limit)

    def delete_project_logs(self, project_id: str, *, filename: str | None = None) -> None:
        with self._project_locks[hash(project_id) % len(self._project_locks)]:
            self._delete_logs(project_id, filename or self._project_filename(project_id))

    def _delete_logs(self, project_id: str, filename: str) -> None:
        if Path(filename).name != filename or filename in {'.', '..'}:
            raise ValueError("invalid project log filename")
        for sub in self.KINDS.values():
            path = self.root / sub / log_name(filename)
            with self._path_lock(path):
                path.unlink(missing_ok=True)
                self._stats_cache.pop(path, None)
        with self._lock:
            self._filename_cache.pop(project_id, None)
            for _, payload in self._pending.pop(project_id, []):
                self._pending_bytes -= len(payload.encode())

    @staticmethod
    def _tail_handle(handle, end: int, limit: int | None) -> tuple[list[dict], int]:
        position = end
        offset = None
        entries = []
        partial = b""
        while position:
            size = min(position, 65536)
            position -= size
            handle.seek(position)
            chunk = handle.read(size)
            if offset is None:
                last = chunk.rfind(b"\n")
                if last < 0:
                    continue
                offset = position + last + 1
                if limit is not None and limit <= 0:
                    return [], offset
                chunk = chunk[:last]
            lines = (chunk + partial).split(b"\n")
            partial = lines[0] if position else b""
            for line in reversed(lines[1:] if position else lines):
                try:
                    entry = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(entry, dict):
                    entries.append(entry)
                    if limit is not None and len(entries) >= limit:
                        return entries[::-1], offset
        return entries[::-1], offset or 0

    @staticmethod
    def _tail(path: Path, limit: int | None) -> list[dict]:
        if not path.is_file():
            return []
        if limit is not None and limit <= 0:
            return []
        with path.open("rb") as handle:
            handle.seek(0, 2)
            entries, _ = IPCLogger._tail_handle(handle, handle.tell(), limit)
            return entries

    def read_since(self, kind: str, project_id: str, *, after: int = 0,
                   limit: int = 500, file_id: str = "", fingerprint: str = "") -> dict:
        return self.read_file_since(
            self._file(kind, project_id), after=after, limit=limit, file_id=file_id, fingerprint=fingerprint
        )

    @staticmethod
    def read_file_since(path: str | Path, *, after: int = 0,
                        limit: int = 500, file_id: str = "", fingerprint: str = "") -> dict:
        path = Path(path)
        if not path.is_file():
            return {"entries": [], "next_offset": 0, "file_id": "", "has_more": False}
        if limit <= 0:
            return {"entries": [], "next_offset": after, "file_id": file_id, "has_more": False}
        records = []
        with path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            identity = IPCLogger._file_id(stat)
            reset = bool((file_id and file_id != identity) or after > stat.st_size or (
                fingerprint and IPCLogger._fingerprint(handle, max(0, after)) != fingerprint
            ))
            if not reset and after > 0:
                handle.seek(after - 1)
                reset = handle.read(1) != b"\n"
            if reset:
                after = 0
            handle.seek(max(0, after))
            while len(records) < max(1, min(1000, limit)):
                position = handle.tell()
                line = handle.readline()
                if not line or not line.endswith(b"\n"):
                    handle.seek(position)
                    break
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(record, dict):
                    records.append(record)
            offset = handle.tell()
            more = handle.readline().endswith(b"\n")
            signature = IPCLogger._fingerprint(handle, offset)
        return {"entries": records, "next_offset": offset, "file_id": identity,
                "has_more": more, "fingerprint": signature, "reset": reset}

    @staticmethod
    def jsonl_text(entries: list[dict]) -> str:
        return "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries)
