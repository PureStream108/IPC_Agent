"""Platform SKILL.md discovery, session draft files and the personal library."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backend.ops import platform_docs
from backend.platform_skills.errors import (
    PlatformSkillConflict,
    PlatformSkillError,
    PlatformSkillForbidden,
    PlatformSkillNotFound,
    PlatformSkillUnavailable,
    PlatformSkillValidationError,
)
from backend.skills.store import skill_frontmatter, skill_summary

SKILL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SESSION_ID_RE = re.compile(r"^ops_[a-f0-9]{16}$")
MAX_SKILL_BYTES = 256 * 1024
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n.*?^(?:---|\.\.\.)[ \t]*(?:\r?\n|$)", re.M | re.S)
_LOCK = threading.RLock()


def owner_hash(owner: str) -> str:
    return hashlib.sha256(str(owner).encode("utf-8")).hexdigest()


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def strip_frontmatter(text: str) -> str:
    if skill_frontmatter(text):
        return _FRONTMATTER_RE.sub("", text, count=1).strip()
    return text.strip()


def _require_skill_id(skill_id: Any) -> str:
    if not isinstance(skill_id, str) or not SKILL_ID_RE.fullmatch(skill_id):
        raise PlatformSkillValidationError(
            "skill_id must match [a-z0-9][a-z0-9_-]{0,63}"
        )
    return skill_id


class MemoryPlatformSkillRepository:
    """In-memory library used by unit tests; production always uses PostgreSQL."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], dict[str, Any]] = {}
        self._lock = threading.RLock()

    def list_for_owner(self, owner_digest: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                {
                    key: row[key]
                    for key in (
                        "skill_id", "name", "description", "digest", "created_at", "updated_at"
                    )
                }
                for (digest, _), row in self._rows.items()
                if digest == owner_digest
            ]
        return sorted(rows, key=lambda item: item["skill_id"])

    def get(self, owner_digest: str, skill_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._rows.get((owner_digest, skill_id))
            return dict(row) if row else None

    def upsert(self, owner_digest: str, row: dict[str, Any]) -> None:
        with self._lock:
            key = (owner_digest, row["skill_id"])
            saved = dict(row)
            previous = self._rows.get(key)
            saved["created_at"] = previous["created_at"] if previous else row["created_at"]
            self._rows[key] = saved

    def delete(self, owner_digest: str, skill_id: str) -> bool:
        with self._lock:
            return self._rows.pop((owner_digest, skill_id), None) is not None


class DatabasePlatformSkillRepository:
    def __init__(self, database: Any) -> None:
        self._database = database

    def _connect(self):
        try:
            return self._database.connect()
        except Exception as exc:
            raise PlatformSkillUnavailable("personal platform skill library is unavailable") from exc

    def list_for_owner(self, owner_digest: str) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT skill_id, name, description, digest, created_at, updated_at "
                    "FROM platform_skills WHERE owner_hash = %s ORDER BY skill_id",
                    (owner_digest,),
                ).fetchall()
        except PlatformSkillError:
            raise
        except Exception as exc:
            raise PlatformSkillUnavailable("personal platform skill library is unavailable") from exc
        return [dict(row) for row in rows]

    def get(self, owner_digest: str, skill_id: str) -> dict[str, Any] | None:
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT owner_hash, skill_id, name, description, content, digest, "
                    "created_at, updated_at FROM platform_skills "
                    "WHERE owner_hash = %s AND skill_id = %s",
                    (owner_digest, skill_id),
                ).fetchone()
        except PlatformSkillError:
            raise
        except Exception as exc:
            raise PlatformSkillUnavailable("personal platform skill library is unavailable") from exc
        return dict(row) if row is not None else None

    def upsert(self, owner_digest: str, row: dict[str, Any]) -> None:
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO platform_skills "
                    "(owner_hash, skill_id, name, description, content, digest, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (owner_hash, skill_id) DO UPDATE SET "
                    "name = EXCLUDED.name, description = EXCLUDED.description, "
                    "content = EXCLUDED.content, digest = EXCLUDED.digest, "
                    "updated_at = EXCLUDED.updated_at",
                    (
                        owner_digest, row["skill_id"], row["name"], row["description"],
                        row["content"], row["digest"], row["created_at"], row["updated_at"],
                    ),
                )
        except PlatformSkillError:
            raise
        except Exception as exc:
            raise PlatformSkillUnavailable("personal platform skill library is unavailable") from exc

    def delete(self, owner_digest: str, skill_id: str) -> bool:
        try:
            with self._connect() as conn:
                cursor = conn.execute(
                    "DELETE FROM platform_skills WHERE owner_hash = %s AND skill_id = %s",
                    (owner_digest, skill_id),
                )
                return bool(cursor.rowcount)
        except PlatformSkillError:
            raise
        except Exception as exc:
            raise PlatformSkillUnavailable("personal platform skill library is unavailable") from exc


class PlatformSkillService:
    """No package loading or execution: every skill is a SKILL.md document."""

    def __init__(
        self,
        *,
        database: Any = None,
        ops_root: str | Path | None = None,
        session_checker: Any = None,
        repository: Any = None,
    ) -> None:
        self._repository = (
            repository
            if repository is not None
            else (DatabasePlatformSkillRepository(database) if database is not None else None)
        )
        self._ops_root = Path(ops_root) if ops_root is not None else None
        self._session_checker = session_checker

    def _builtin_docs(self) -> list[dict[str, str]]:
        return platform_docs.platform_documents()

    def list_skills(self, *, owner: str = "", refresh: bool = False) -> list[dict[str, str]]:
        docs = self._builtin_docs()
        seen = {item["id"] for item in docs}
        if owner and self._repository is not None:
            try:
                rows = self._repository.list_for_owner(owner_hash(owner))
            except PlatformSkillUnavailable:
                rows = []
            for row in rows:
                skill_id = str(row.get("skill_id") or "")
                if not skill_id or skill_id in seen or not SKILL_ID_RE.fullmatch(skill_id):
                    continue
                seen.add(skill_id)
                docs.append(
                    {
                        "id": skill_id,
                        "name": str(row.get("name") or skill_id),
                        "description": str(row.get("description") or ""),
                    }
                )
        return sorted(docs, key=lambda item: item["id"])

    def refresh(self) -> dict[str, Any]:
        return {"refreshed": len(self._builtin_docs())}

    def get_skill(self, skill_id: str, *, owner: str = "") -> dict[str, str]:
        if not isinstance(skill_id, str) or not SKILL_ID_RE.fullmatch(skill_id):
            raise PlatformSkillNotFound(skill_id)
        try:
            return platform_docs.platform_document(skill_id)
        except KeyError:
            pass
        if not owner or self._repository is None:
            raise PlatformSkillNotFound(skill_id)
        row = self._repository.get(owner_hash(owner), skill_id)
        if row is None:
            raise PlatformSkillNotFound(skill_id)
        content = str(row.get("content") or "")
        return {
            "id": skill_id,
            "name": str(row.get("name") or skill_id),
            "description": str(row.get("description") or ""),
            "content": strip_frontmatter(content),
        }

    def _require_owner(self, owner: str) -> str:
        if not owner:
            raise PlatformSkillForbidden("a browser workspace is required")
        return owner_hash(owner)

    def _require_repository(self) -> Any:
        if self._repository is None or self._ops_root is None:
            raise PlatformSkillUnavailable("personal platform skills are unavailable")
        return self._repository

    def _validate_session(self, session_id: str) -> str:
        if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
            raise PlatformSkillValidationError("invalid workspace session id")
        if self._session_checker is not None:
            try:
                session = self._session_checker(session_id)
            except KeyError as exc:
                raise PlatformSkillNotFound("workspace session not found") from exc
            except Exception as exc:
                raise PlatformSkillUnavailable("workspace session store is unavailable") from exc
            if not session:
                raise PlatformSkillNotFound("workspace session not found")
        return session_id

    def _sessions_root(self) -> Path:
        root = self._ops_root
        if root is None:
            raise PlatformSkillUnavailable("personal platform skills are unavailable")
        resolved = root.resolve()
        for folder in (resolved, resolved / "workspace", resolved / "workspace" / "sessions"):
            if folder.is_symlink() or (folder.exists() and folder.resolve() != folder):
                raise PlatformSkillForbidden("invalid workspace directory")
        return resolved / "workspace" / "sessions"

    def _session_root(self, session_id: str, owner_digest: str, *, create: bool) -> Path:
        sessions = self._sessions_root()
        root = sessions / session_id
        for folder in (root, root / "platform-skills"):
            if folder.is_symlink() or (folder.exists() and folder.resolve() != folder):
                raise PlatformSkillForbidden("invalid workspace directory")
        marker = root / ".owner"
        if root.exists():
            if (
                marker.is_symlink()
                or not marker.is_file()
                or not hmac.compare_digest(marker.read_bytes(), owner_digest.encode("ascii"))
            ):
                raise PlatformSkillForbidden("workspace belongs to another browser")
        elif create:
            root.mkdir(parents=True, mode=0o700)
            with marker.open("x", encoding="ascii") as handle:
                handle.write(owner_digest)
        else:
            raise PlatformSkillNotFound("workspace session not found")
        return root

    def _draft_path(self, session_id: str, owner_digest: str, skill_id: str) -> Path:
        root = self._session_root(session_id, owner_digest, create=True)
        folder = root / "platform-skills" / skill_id
        if folder.is_symlink() or (folder.exists() and folder.resolve() != folder):
            raise PlatformSkillForbidden("invalid workspace directory")
        return folder

    def _read_draft_raw(
        self, owner: str, session_id: str, skill_id: str
    ) -> tuple[Path, str, dict[str, str], str]:
        digest = self._require_owner(owner)
        self._require_repository()
        self._validate_session(session_id)
        _require_skill_id(skill_id)
        root = self._session_root(session_id, digest, create=False)
        folder = root / "platform-skills" / skill_id
        path = folder / "SKILL.md"
        for candidate in (root / "platform-skills", folder):
            if candidate.is_symlink() or (candidate.exists() and candidate.resolve() != candidate):
                raise PlatformSkillForbidden("invalid workspace directory")
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_SKILL_BYTES:
            raise PlatformSkillNotFound(skill_id)
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise PlatformSkillNotFound(skill_id) from exc
        meta = skill_frontmatter(text)
        body = strip_frontmatter(text)
        meta = {
            "name": meta.get("name") or skill_id,
            "description": meta.get("description") or skill_summary(body),
        }
        return path, text, meta, body

    def write_draft(
        self, owner: str, session_id: str, skill_id: str, content: str
    ) -> dict[str, Any]:
        owner_digest = self._require_owner(owner)
        self._require_repository()
        self._validate_session(session_id)
        _require_skill_id(skill_id)
        if not isinstance(content, str) or not content.strip():
            raise PlatformSkillValidationError("SKILL.md content is required")
        if len(content.encode("utf-8")) > MAX_SKILL_BYTES:
            raise PlatformSkillValidationError("SKILL.md exceeds 256 KiB")
        if skill_id in {item["id"] for item in self._builtin_docs()}:
            raise PlatformSkillConflict("skill_id conflicts with a platform skill")
        with _LOCK:
            folder = self._draft_path(session_id, owner_digest, skill_id)
            folder.mkdir(parents=True, mode=0o700, exist_ok=True)
            path = folder / "SKILL.md"
            if path.is_symlink():
                raise PlatformSkillForbidden("invalid workspace file")
            temporary = folder / f".SKILL.md.{secrets.token_hex(8)}.tmp"
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(content)
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        return self.read_draft(owner, session_id, skill_id)

    def read_draft(self, owner: str, session_id: str, skill_id: str) -> dict[str, Any]:
        _, text, meta, body = self._read_draft_raw(owner, session_id, skill_id)
        return {
            "skill_id": skill_id,
            "session_id": session_id,
            "name": meta["name"],
            "description": meta["description"],
            "content": body,
            "digest": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "updated_at": now_iso(),
        }

    def publish_draft(self, owner: str, session_id: str, skill_id: str) -> dict[str, Any]:
        owner_digest = self._require_owner(owner)
        repository = self._require_repository()
        _, text, meta, body = self._read_draft_raw(owner, session_id, skill_id)
        if skill_id in {item["id"] for item in self._builtin_docs()}:
            raise PlatformSkillConflict("skill_id conflicts with a platform skill")
        if not body or not meta["description"]:
            raise PlatformSkillValidationError(
                "SKILL.md needs a description in frontmatter or a summary line"
            )
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        stamp = now_iso()
        with _LOCK:
            repository.upsert(
                owner_digest,
                {
                    "skill_id": skill_id,
                    "name": meta["name"],
                    "description": meta["description"],
                    "content": text,
                    "digest": digest,
                    "created_at": stamp,
                    "updated_at": stamp,
                },
            )
        return {
            "skill_id": skill_id,
            "name": meta["name"],
            "description": meta["description"],
            "digest": digest,
            "published": True,
            "updated_at": stamp,
        }

    def delete_personal(self, owner: str, skill_id: str) -> dict[str, Any]:
        owner_digest = self._require_owner(owner)
        repository = self._require_repository()
        _require_skill_id(skill_id)
        with _LOCK:
            deleted = repository.delete(owner_digest, skill_id)
        if not deleted:
            raise PlatformSkillNotFound(skill_id)
        return {"deleted": True, "skill_id": skill_id}


def service_for_state(state: Any) -> PlatformSkillService:
    cached = getattr(state, "platform_skill_service", None)
    if cached is not None:
        return cached
    database = getattr(state, "db", None)
    ops_service = getattr(state, "ops_agent_service", None)
    if ops_service is None:
        try:
            from backend.ops.service import OpsAgentService

            ops_service = OpsAgentService(state)
            state.ops_agent_service = ops_service
        except Exception:
            ops_service = None
    store = getattr(ops_service, "store", None)
    ops_root = getattr(store, "root", None)
    service = PlatformSkillService(
        database=database,
        ops_root=ops_root,
        session_checker=getattr(store, "get_session", None) if store is not None else None,
    )
    if database is not None and ops_root is not None:
        state.platform_skill_service = service
    return service
