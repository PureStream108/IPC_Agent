from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import threading
from pathlib import Path
from typing import BinaryIO

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_SESSION_BYTES = 100 * 1024 * 1024
_LOCK = threading.RLock()


class Workspace:
    def __init__(self, store, session_id: str, owner: str = ""):
        if not re.fullmatch(r"ops_[a-f0-9]{16}", session_id):
            raise KeyError(session_id)
        self.owner = hashlib.sha256(owner.encode()).hexdigest() if owner else ""
        self.store = store
        self.session_id = session_id
        self.root = Path(store.root).resolve() / "workspace" / "sessions" / session_id

    def _folder(self) -> Path:
        self.store.get_session(self.session_id)
        for folder in (self.root.parent.parent, self.root.parent, self.root):
            if folder.is_symlink() or folder.resolve() != folder:
                raise PermissionError("Invalid workspace directory")
        if self.root.exists():
            marker = self.root / ".owner"
            if (not self.owner or marker.is_symlink() or not marker.is_file()
                    or not hmac.compare_digest(marker.read_bytes(), self.owner.encode())):
                raise PermissionError("Open this workspace in the browser that imported the files")
        return self.root

    @staticmethod
    def _entry(folder: Path, file_id: str) -> tuple[dict, Path]:
        if not re.fullmatch(r"file_[a-f0-9]{32}", file_id):
            raise KeyError(file_id)
        data = folder / file_id
        meta = data.with_suffix(".json")
        for path in (meta, data):
            if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
                raise KeyError(file_id)
        info = json.loads(meta.read_text(encoding="utf-8"))
        return {"id": file_id, "name": info["name"], "size": data.stat().st_size}, data

    def files(self) -> list[dict]:
        with _LOCK:
            return self._list(self._folder())

    def _list(self, folder: Path) -> list[dict]:
        result = []
        for meta in folder.glob("file_*.json"):
            try:
                info, _ = self._entry(folder, meta.stem)
            except (ValueError, KeyError, OSError, TypeError):
                continue
            result.append(info)
        return sorted(result, key=lambda item: item["name"].casefold())

    def save(self, name: str, source: BinaryIO) -> dict:
        name = name.strip()
        if not name or len(name) > 180 or name in {".", ".."} or any(
            ch in "/\\:" or not ch.isprintable() for ch in name
        ):
            raise ValueError("Invalid filename")
        with _LOCK:
            folder = self._folder()
            files = self._list(folder)
            if len(files) >= 100:
                raise ValueError("Workspace file limit reached")
            limit = min(MAX_FILE_BYTES, MAX_SESSION_BYTES - sum(f["size"] for f in files))
            source.seek(0, os.SEEK_END)
            if source.tell() > limit:
                raise ValueError("File or workspace size limit exceeded")
            source.seek(0)
            if not self.owner:
                raise PermissionError("A browser workspace is required")
            if not folder.exists():
                folder.mkdir(parents=True, mode=0o700)
                with (folder / ".owner").open("x", encoding="ascii") as marker:
                    marker.write(self.owner)
            file_id = "file_" + secrets.token_hex(16)
            dest = folder / file_id
            total = 0
            output = dest.open("xb")
            try:
                with output:
                    while chunk := source.read(65536):
                        total += len(chunk)
                        if total > limit:
                            raise ValueError("File or workspace size limit exceeded")
                        output.write(chunk)
                with dest.with_suffix(".json").open("x", encoding="utf-8") as handle:
                    json.dump({"name": name}, handle)
            except Exception:
                dest.unlink(missing_ok=True)
                raise
            return {"id": file_id, "name": name, "size": total}

    def read(self, file_id: str) -> tuple[dict, bytes]:
        with _LOCK:
            info, path = self._entry(self._folder(), file_id)
            if info["size"] > MAX_FILE_BYTES:
                raise ValueError("File size limit exceeded")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(path, flags), "rb") as f:
                return info, f.read(MAX_FILE_BYTES)

    def remove(self, file_id: str) -> None:
        with _LOCK:
            _, path = self._entry(self._folder(), file_id)
            path.unlink()
            path.with_suffix(".json").unlink()
            if not any(path.parent.glob("file_*")):
                (path.parent / ".owner").unlink()
                path.parent.rmdir()

    def delete_session(self) -> bool:
        with _LOCK:
            folder = self._folder()
            deleted = self.store.delete_session(self.session_id)
            if deleted and folder.exists():
                shutil.rmtree(folder)
            return deleted
