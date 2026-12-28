from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from psycopg.types.json import Jsonb

from backend.browser.errors import BrowserError
from backend.browser.policy import (
    CLICKABLE_ROLES,
    FILLABLE_INPUT_TYPES,
    SENSITIVE_AUTOCOMPLETE,
    UNTRUSTED_NOTICE,
    sensitive_click_name,
    sensitive_hint,
)
from backend.browser.schema import BROWSER_SCHEMA

PAIR_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIR_CODE_LENGTH = 10
PAIR_CODE_TTL_SECONDS = 300
PAIR_CODE_ISSUE_COOLDOWN_SECONDS = 0
CLAIM_WINDOW_SECONDS = 300
CLAIM_MAX_FAILURES = 20
TOKEN_BYTES = 32
OFFLINE_AFTER_SECONDS = 12
MAX_POLL_WAIT_SECONDS = 15
COMMAND_TIMEOUT_SECONDS = 20
COMMAND_LEASE_SECONDS = 10
COMMAND_POLL_INTERVAL_SECONDS = 0.2
REF_TTL_SECONDS = 180
FINISHED_COMMAND_RETENTION_SECONDS = 86400
MAX_LIVE_TABS = 8
MAX_READ_CHARS = 12000
MIN_READ_CHARS = 200
DEFAULT_READ_CHARS = 6000
MAX_TABLES = 6
MAX_TABLE_ROWS = 30
MAX_TABLE_COLUMNS = 12
MAX_TABLE_CELL_CHARS = 400
MAX_CONTROLS = 80
MAX_SCREENSHOT_BYTES = 2_000_000
MAX_ACTION_RESULT_BYTES = 600_000
MAX_RESULT_BYTES = 4_000_000
MAX_ERROR_CHARS = 500
MAX_FILL_VALUE_CHARS = 2000
MAX_PATH_CHARS = 2048
MAX_TITLE_CHARS = 200
MAX_LABEL_CHARS = 48
MAX_SCROLL_AMOUNT = 2000
MIN_SCROLL_AMOUNT = 40
DEFAULT_SCROLL_AMOUNT = 600

_PRUNE_INTERVAL_SECONDS = 30
_REF_RE = re.compile(r"^e[1-9][0-9]{0,2}$")
_COMMAND_ID_RE = re.compile(r"^cmd_[a-f0-9]{24}$")
_SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_PAIR_INPUT_RE = re.compile(r"^[A-Z0-9]{6,24}$")
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")
_REVOKE_TAB_CODES = frozenset({"tab_not_authorized", "tab_closed", "cross_origin_navigation"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_pair_code(code: Any) -> str:
    if not isinstance(code, str):
        return ""
    compact = re.sub(r"[\s-]+", "", code.strip().upper())
    return compact if _PAIR_INPUT_RE.fullmatch(compact) else ""


def _generate_pair_code() -> str:
    return "".join(secrets.choice(PAIR_CODE_ALPHABET) for _ in range(PAIR_CODE_LENGTH))


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _normalize_token(token: Any) -> str:
    if not isinstance(token, str) or not token.startswith("ipcb_"):
        return ""
    if len(token) < 16 or len(token) > 200:
        return ""
    return token


def normalize_owner(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw:
        return ""
    if _SHA256_RE.fullmatch(raw):
        return raw
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def normalize_origin(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 512:
        return ""
    raw = value.strip()
    if not raw or raw == "null":
        return ""
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.netloc or not parts.hostname:
        return ""
    if parts.username is not None or parts.password is not None:
        return ""
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return ""
    host = parts.hostname.lower()
    if ":" in host:
        host = "[" + host + "]"
    default_port = 443 if parts.scheme == "https" else 80
    netloc = host if port in (None, default_port) else host + ":" + str(port)
    return parts.scheme + "://" + netloc


def _clean_text(value: Any, limit: int, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        return default
    cleaned = _WHITESPACE_RE.sub(" ", _CONTROL_RE.sub(" ", value)).strip()
    return cleaned[:limit]


def _clean_error(value: Any) -> str:
    text = _clean_text(value, MAX_ERROR_CHARS)
    return text or "The Edge extension reported an error."


def _clean_page_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = value.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CONTROL_RE.sub("", cleaned)
    return cleaned[:limit]


def _clean_path(value: Any) -> str:
    if not isinstance(value, str):
        return "/"
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", value).split("#", 1)[0].split("?", 1)[0]
    if not cleaned.startswith("/") or cleaned.startswith("//"):
        return "/"
    return cleaned[:MAX_PATH_CHARS]


def _clean_token(value: Any, limit: int = 32) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"[^a-z0-9_-]", "", value.strip().lower())[:limit]


def _parse_tab_id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 2_147_483_647:
        raise BrowserError(400, "invalid_tab", "A valid tab_id is required.")
    return value


def _json_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError):
        return 10**12


def _meta_sensitive(meta: dict[str, Any]) -> bool:
    return bool(
        meta.get("type") == "password"
        or meta.get("autocomplete", "") in SENSITIVE_AUTOCOMPLETE
        or sensitive_hint(meta.get("name", ""))
        or sensitive_hint(meta.get("ident", ""))
    )


class _ResultInvalid(Exception):
    def __init__(self, message: str, code: str = "invalid_result") -> None:
        super().__init__(message)
        self.code = code


class _CrossOrigin(Exception):
    pass


class BrowserService:
    def __init__(self, state: Any) -> None:
        self.state = state
        self.db = state.db
        self.root = Path(state.root)
        self._schema_ready = False
        self._schema_lock = threading.Lock()
        self._wake = threading.Condition()
        self._rate_lock = threading.Lock()
        self._claim_failures: dict[str, deque[float]] = {}
        self._next_prune = 0.0

    def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            with self.db.connect() as conn:
                for statement in BROWSER_SCHEMA:
                    conn.execute(statement)
            self._schema_ready = True

    def _notify(self) -> None:
        with self._wake:
            self._wake.notify_all()

    def _session_lock(self, conn: Any, session_id: str) -> None:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("ipc-browser-session:" + session_id,))

    def _sweep(self, conn: Any, connection_id: str | None = None) -> None:
        scope = ""
        extra: tuple[Any, ...] = ()
        if connection_id is not None:
            scope = " AND connection_id = %s"
            extra = (connection_id,)
        conn.execute(
            "UPDATE browser_commands SET status = 'expired', error_code = 'timeout', "
            "error = %s, finished_at = NOW(), payload = payload - 'value' "
            "WHERE status = 'pending' AND expires_at <= NOW()" + scope,
            ("The browser command expired before the extension picked it up.", *extra),
        )
        conn.execute(
            "UPDATE browser_commands SET status = 'failed', error_code = 'timeout', "
            "error = %s, finished_at = NOW(), payload = payload - 'value' "
            "WHERE status = 'leased' AND lease_expires_at <= NOW()" + scope,
            ("The browser command lease expired before it finished and it will not be retried.", *extra),
        )

    def _maybe_prune(self, conn: Any) -> None:
        now = time.monotonic()
        if now < self._next_prune:
            return
        self._next_prune = now + _PRUNE_INTERVAL_SECONDS
        conn.execute(
            "DELETE FROM browser_commands WHERE finished_at IS NOT NULL "
            "AND finished_at < NOW() - make_interval(secs => %s)",
            (FINISHED_COMMAND_RETENTION_SECONDS,),
        )

    def _claim_rate_ok(self, client: str) -> bool:
        now = time.monotonic()
        with self._rate_lock:
            failures = self._claim_failures.get(client)
            if failures is None:
                return True
            while failures and failures[0] < now - CLAIM_WINDOW_SECONDS:
                failures.popleft()
            return len(failures) < CLAIM_MAX_FAILURES

    def _claim_rate_fail(self, client: str) -> None:
        now = time.monotonic()
        with self._rate_lock:
            failures = self._claim_failures.setdefault(client, deque())
            failures.append(now)

    def _claim_rate_clear(self, client: str) -> None:
        with self._rate_lock:
            self._claim_failures.pop(client, None)

    def _workspace_dir(self, session_id: str) -> Path | None:
        try:
            base = (self.root / "data" / "ops-agent" / "workspace" / "sessions").resolve()
            target = (base / session_id).resolve()
        except OSError:
            return None
        if target.parent != base:
            return None
        return target

    def _workspace_owner(self, session_id: str) -> str | None:
        directory = self._workspace_dir(session_id)
        if directory is None:
            return "__invalid__"
        marker = directory / ".owner"
        try:
            if not marker.exists():
                return None
            if marker.is_symlink() or not marker.is_file():
                return "__invalid__"
            if marker.stat().st_size > 128:
                return "__invalid__"
            return marker.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return "__invalid__"

    def _claim_workspace_owner(self, session_id: str, owner_hash: str) -> None:
        directory = self._workspace_dir(session_id)
        if directory is None:
            return
        marker = directory / ".owner"
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        existing = self._workspace_owner(session_id)
        if existing is not None:
            if existing != owner_hash:
                raise BrowserError(403, "owner_mismatch", "This ops session belongs to another browser workspace.")
            return
        try:
            fd = os.open(str(marker), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            existing = self._workspace_owner(session_id)
            if existing is not None and existing != owner_hash:
                raise BrowserError(403, "owner_mismatch", "This ops session belongs to another browser workspace.")
            return
        except OSError:
            return
        try:
            os.write(fd, owner_hash.encode("ascii"))
        finally:
            os.close(fd)

    def _require_session(self, conn: Any, session_id: str) -> None:
        if not isinstance(session_id, str) or not session_id:
            raise BrowserError(404, "session_not_found", "The ops session was not found.")
        row = conn.execute("SELECT id FROM sessions WHERE id = %s", (session_id,)).fetchone()
        if row is None:
            raise BrowserError(404, "session_not_found", "The ops session was not found.")

    def _recorded_owners(self, conn: Any, session_id: str) -> set[str]:
        rows = conn.execute(
            "SELECT owner_hash FROM browser_connections WHERE session_id = %s "
            "UNION SELECT owner_hash FROM browser_pair_codes WHERE session_id = %s",
            (session_id, session_id),
        ).fetchall()
        return {str(row["owner_hash"]) for row in rows if row.get("owner_hash")}

    def _check_page_owner(self, conn: Any, session_id: str, owner_hash: str) -> None:
        if not owner_hash:
            raise BrowserError(403, "owner_required", "A browser workspace cookie is required.")
        workspace_owner = self._workspace_owner(session_id)
        if workspace_owner == "__invalid__":
            raise BrowserError(403, "owner_mismatch", "This ops session belongs to another browser workspace.")
        if workspace_owner is not None and workspace_owner != owner_hash:
            raise BrowserError(403, "owner_mismatch", "This ops session belongs to another browser workspace.")
        owners = self._recorded_owners(conn, session_id)
        if owners and owner_hash not in owners:
            raise BrowserError(403, "owner_mismatch", "This ops session belongs to another browser workspace.")

    def _enforce_tool_owner(self, conn: Any, session_id: str, owner_hash: str) -> None:
        if not owner_hash:
            return
        workspace_owner = self._workspace_owner(session_id)
        if workspace_owner is not None and workspace_owner != owner_hash:
            raise BrowserError(403, "owner_mismatch", "This ops session belongs to another browser workspace.")
        owners = self._recorded_owners(conn, session_id)
        if owners and owner_hash not in owners:
            raise BrowserError(403, "owner_mismatch", "This ops session belongs to another browser workspace.")

    def _fetch_connection(
        self,
        conn: Any,
        where: str,
        params: tuple[Any, ...] = (),
        *,
        lock: bool = False,
        touch: bool = False,
    ) -> dict[str, Any] | None:
        if touch:
            conn.execute(f"UPDATE browser_connections AS c SET last_seen_at = NOW() WHERE {where}", params)
        sql = (
            "SELECT c.*, (c.last_seen_at IS NOT NULL AND c.last_seen_at >= "
            "NOW() - make_interval(secs => %s)) AS online FROM browser_connections c WHERE "
            + where
        )
        if lock:
            sql += " FOR UPDATE OF c"
        return conn.execute(sql, (OFFLINE_AFTER_SECONDS, *params)).fetchone()

    def _latest_connection(self, conn: Any, session_id: str, *, lock: bool = False) -> dict[str, Any] | None:
        where = "c.session_id = %s"
        if lock:
            where += " AND c.status <> 'revoked'"
        sql = (
            "SELECT c.*, (c.last_seen_at IS NOT NULL AND c.last_seen_at >= "
            "NOW() - make_interval(secs => %s)) AS online FROM browser_connections c WHERE "
            + where
            + " ORDER BY (c.status <> 'revoked') DESC, c.created_at DESC, c.id DESC LIMIT 1"
        )
        if lock:
            sql += " FOR UPDATE OF c"
        return conn.execute(sql, (OFFLINE_AFTER_SECONDS, session_id)).fetchone()

    def _conn_view(self, row: dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "id": row.get("id"),
            "session_id": row.get("session_id"),
            "label": row.get("label", ""),
            "status": row.get("status", "revoked"),
            "online": bool(row.get("online")),
            "created_at": row.get("created_at"),
            "last_seen_at": row.get("last_seen_at"),
            "paused_at": row.get("paused_at"),
            "disconnected_at": row.get("disconnected_at"),
            "revoked_at": row.get("revoked_at"),
        }

    def _tab_rows(self, conn: Any, connection_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT tab_id, origin, url_path, title, authorized_at, last_seen_at, refs, "
            "refs_snapshot_id, refs_at, "
            "(refs_snapshot_id IS NOT NULL AND refs_at IS NOT NULL AND "
            "refs_at > NOW() - make_interval(secs => %s)) AS refs_valid "
            "FROM browser_tabs WHERE connection_id = %s ORDER BY authorized_at ASC, tab_id ASC",
            (REF_TTL_SECONDS, connection_id),
        ).fetchall()
        return rows

    def _tab_view(self, row: dict[str, Any]) -> dict[str, Any]:
        refs_valid = bool(row.get("refs_valid"))
        refs = row.get("refs") if isinstance(row.get("refs"), dict) else {}
        return {
            "tab_id": row.get("tab_id"),
            "origin": row.get("origin"),
            "url_path": row.get("url_path"),
            "title": row.get("title", ""),
            "authorized_at": row.get("authorized_at"),
            "last_seen_at": row.get("last_seen_at"),
            "refs_valid": refs_valid,
            "ref_count": len(refs) if refs_valid else 0,
        }

    def _tabs(self, conn: Any, connection_id: str) -> list[dict[str, Any]]:
        return [self._tab_view(row) for row in self._tab_rows(conn, connection_id)]

    def _now_value(self, conn: Any) -> str:
        row = conn.execute("SELECT NOW() AS now").fetchone()
        return row["now"] if row else _utc_now_iso()

    def _build_state(self, conn: Any, session_id: str, row: dict[str, Any] | None) -> dict[str, Any]:
        return {
            "session_id": session_id,
            "connection": self._conn_view(row),
            "tabs": self._tabs(conn, row["id"]) if row is not None else [],
            "online": bool(row is not None and row.get("online")),
            "server_time": self._now_value(conn),
        }

    def get_state(self, session_id: str, owner_cookie: str) -> dict[str, Any]:
        owner_hash = normalize_owner(owner_cookie)
        self.ensure_schema()
        with self.db.connect() as conn:
            self._require_session(conn, session_id)
            self._check_page_owner(conn, session_id, owner_hash)
            row = self._latest_connection(conn, session_id)
            return self._build_state(conn, session_id, row)

    def issue_pair_code(self, session_id: str, owner_cookie: str) -> dict[str, Any]:
        owner_hash = normalize_owner(owner_cookie)
        self.ensure_schema()
        with self.db.connect() as conn:
            self._require_session(conn, session_id)
            self._check_page_owner(conn, session_id, owner_hash)
            self._session_lock(conn, session_id)
            self._check_page_owner(conn, session_id, owner_hash)
            self._claim_workspace_owner(session_id, owner_hash)
            conn.execute(
                "UPDATE browser_pair_codes SET expires_at = LEAST(expires_at, NOW()) "
                "WHERE session_id = %s AND used_at IS NULL AND expires_at > NOW()",
                (session_id,),
            )
            for _ in range(8):
                code = _generate_pair_code()
                code_hash = hashlib.sha256(code.encode("ascii")).hexdigest()
                existing = conn.execute(
                    "SELECT 1 AS present FROM browser_pair_codes WHERE code_hash = %s",
                    (code_hash,),
                ).fetchone()
                if existing is None:
                    break
            else:
                raise BrowserError(503, "pair_code_unavailable", "A new pairing code could not be generated.")
            row = conn.execute(
                "INSERT INTO browser_pair_codes "
                "(code_hash, session_id, owner_hash, created_at, expires_at) "
                "VALUES (%s, %s, %s, NOW(), NOW() + make_interval(secs => %s)) "
                "RETURNING created_at, expires_at",
                (code_hash, session_id, owner_hash, PAIR_CODE_TTL_SECONDS),
            ).fetchone()
        return {
            "code": code,
            "expires_at": row["expires_at"],
            "created_at": row["created_at"],
            "ttl_seconds": int(PAIR_CODE_TTL_SECONDS),
        }

    def claim_pair_code(self, code: Any, label: Any = "", client: str = "") -> dict[str, Any]:
        self.ensure_schema()
        rate_key = _clean_text(client, 96, "unknown") or "unknown"
        if not self._claim_rate_ok(rate_key):
            raise BrowserError(429, "rate_limited", "Too many invalid pairing attempts. Try again later.")
        normalized = _normalize_pair_code(code)
        if not normalized:
            self._claim_rate_fail(rate_key)
            raise BrowserError(400, "invalid_code", "The pairing code is invalid or expired.")
        code_hash = hashlib.sha256(normalized.encode("ascii")).hexdigest()
        clean_label = _clean_text(label, MAX_LABEL_CHARS) or "Edge"
        token = "ipcb_" + secrets.token_urlsafe(TOKEN_BYTES)
        token_hash = _hash_token(token)
        connection_id = "brc_" + secrets.token_hex(12)
        failure = False
        result: dict[str, Any] = {}
        with self.db.connect() as conn:
            code_row = conn.execute(
                "SELECT *, (expires_at <= NOW()) AS expired FROM browser_pair_codes "
                "WHERE code_hash = %s FOR UPDATE",
                (code_hash,),
            ).fetchone()
            if code_row is None:
                failure = True
            elif (
                code_row.get("used_at") is not None
                or bool(code_row.get("expired"))
                or int(code_row.get("attempts") or 0) >= 10
            ):
                failure = True
                conn.execute(
                    "UPDATE browser_pair_codes SET attempts = attempts + 1 WHERE code_hash = %s",
                    (code_hash,),
                )
            else:
                session_id = code_row["session_id"]
                owner_hash = code_row["owner_hash"]
                self._session_lock(conn, session_id)
                live_rows = conn.execute(
                    "SELECT id FROM browser_connections WHERE session_id = %s AND status <> 'revoked' "
                    "ORDER BY created_at DESC FOR UPDATE",
                    (session_id,),
                ).fetchall()
                for old in live_rows:
                    self._revoke_connection_rows(conn, old["id"], "replaced")
                claimed = conn.execute(
                    "UPDATE browser_pair_codes SET used_at = NOW(), attempts = attempts + 1 "
                    "WHERE code_hash = %s AND used_at IS NULL AND expires_at > NOW() RETURNING session_id",
                    (code_hash,),
                ).fetchone()
                if claimed is None:
                    failure = True
                else:
                    conn.execute(
                        "UPDATE browser_pair_codes SET expires_at = LEAST(expires_at, NOW()) "
                        "WHERE session_id = %s AND used_at IS NULL AND expires_at > NOW()",
                        (session_id,),
                    )
                    conn.execute(
                        "INSERT INTO browser_connections "
                        "(id, token_hash, session_id, owner_hash, label, status, created_at, last_seen_at) "
                        "VALUES (%s, %s, %s, %s, %s, 'active', NOW(), NOW())",
                        (connection_id, token_hash, session_id, owner_hash, clean_label),
                    )
                    row = conn.execute(
                        "SELECT created_at FROM browser_connections WHERE id = %s", (connection_id,)
                    ).fetchone()
                    result = {
                        "token": token,
                        "connection_id": connection_id,
                        "session_id": session_id,
                        "status": "active",
                        "label": clean_label,
                        "created_at": row["created_at"] if row else _utc_now_iso(),
                    }
        if failure:
            self._claim_rate_fail(rate_key)
            raise BrowserError(400, "invalid_code", "The pairing code is invalid or expired.")
        self._claim_rate_clear(rate_key)
        self._notify()
        return result

    def _live_connection_for_update(self, conn: Any, session_id: str) -> dict[str, Any] | None:
        return self._fetch_connection(
            conn,
            "c.session_id = %s AND c.status <> 'revoked'",
            (session_id,),
            lock=True,
        )

    def _require_page_live(self, conn: Any, session_id: str, owner_hash: str) -> dict[str, Any] | None:
        self._check_page_owner(conn, session_id, owner_hash)
        return self._live_connection_for_update(conn, session_id)

    def pause(self, session_id: str, owner_cookie: str) -> dict[str, Any]:
        owner_hash = normalize_owner(owner_cookie)
        self.ensure_schema()
        with self.db.connect() as conn:
            self._require_session(conn, session_id)
            self._session_lock(conn, session_id)
            live = self._require_page_live(conn, session_id, owner_hash)
            if live is None:
                raise BrowserError(409, "no_connection", "No Edge browser is paired with this conversation.")
            if live["status"] == "disconnected":
                raise BrowserError(409, "disconnected", "The Edge extension is disconnected. Re-authorize the tab from the extension popup.")
            if live["status"] != "paused":
                conn.execute(
                    "UPDATE browser_connections SET status = 'paused', paused_at = NOW(), "
                    "disconnected_at = NULL WHERE id = %s",
                    (live["id"],),
                )
                self._pause_rows(conn, live["id"])
            row = self._fetch_connection(conn, "c.id = %s", (live["id"],))
        self._notify()
        return self._build_state_from_connection(row)

    def resume(self, session_id: str, owner_cookie: str, *, takeover: bool = False) -> dict[str, Any]:
        owner_hash = normalize_owner(owner_cookie)
        self.ensure_schema()
        with self.db.connect() as conn:
            self._require_session(conn, session_id)
            self._session_lock(conn, session_id)
            live = self._require_page_live(conn, session_id, owner_hash)
            if live is None:
                raise BrowserError(409, "no_connection", "No Edge browser is paired with this conversation.")
            if live["status"] == "disconnected":
                raise BrowserError(409, "disconnected", "The Edge extension is disconnected. Re-authorize the tab from the extension popup.")
            if live["status"] == "paused" or takeover:
                conn.execute(
                    "UPDATE browser_connections SET status = 'active', paused_at = NULL, "
                    "disconnected_at = NULL WHERE id = %s",
                    (live["id"],),
                )
                conn.execute(
                    "UPDATE browser_tabs SET refs = '{}'::jsonb, refs_snapshot_id = NULL, refs_at = NULL "
                    "WHERE connection_id = %s",
                    (live["id"],),
                )
            row = self._fetch_connection(conn, "c.id = %s", (live["id"],))
        self._notify()
        return self._build_state_from_connection(row)

    def revoke(self, session_id: str, owner_cookie: str) -> dict[str, Any]:
        owner_hash = normalize_owner(owner_cookie)
        self.ensure_schema()
        with self.db.connect() as conn:
            self._require_session(conn, session_id)
            self._session_lock(conn, session_id)
            self._check_page_owner(conn, session_id, owner_hash)
            live = self._live_connection_for_update(conn, session_id)
            if live is not None:
                self._revoke_connection_rows(conn, live["id"], "revoked")
            self._expire_pair_codes(conn, session_id)
            row = self._latest_connection(conn, session_id)
        self._notify()
        return self._build_state_with_connection(row)

    def disconnect(self, session_id: str, owner_cookie: str) -> dict[str, Any]:
        owner_hash = normalize_owner(owner_cookie)
        self.ensure_schema()
        with self.db.connect() as conn:
            self._require_session(conn, session_id)
            self._session_lock(conn, session_id)
            live = self._require_page_live(conn, session_id, owner_hash)
            if live is not None and live["status"] != "disconnected":
                self._disconnect_rows(conn, live["id"])
            row = self._latest_connection(conn, session_id)
        self._notify()
        return self._build_state_with_connection(row)

    def _build_state_from_connection(self, row: dict[str, Any]) -> dict[str, Any]:
        with self.db.connect() as conn:
            return self._build_state(conn, row["session_id"], row)

    def _build_state_with_connection(self, row: dict[str, Any] | None) -> dict[str, Any]:
        with self.db.connect() as conn:
            if row is None:
                raise BrowserError(404, "session_not_found", "The ops session was not found.")
            return self._build_state(conn, row["session_id"], row)

    def _pause_rows(self, conn: Any, connection_id: str) -> None:
        conn.execute(
            "UPDATE browser_commands SET status = 'cancelled', error_code = 'paused', error = %s, "
            "finished_at = NOW(), payload = payload - 'value' "
            "WHERE connection_id = %s AND status = 'pending'",
            ("Browser control is paused in IPC; the command was cancelled before dispatch.", connection_id),
        )
        conn.execute(
            "UPDATE browser_tabs SET refs = '{}'::jsonb, refs_snapshot_id = NULL, refs_at = NULL "
            "WHERE connection_id = %s",
            (connection_id,),
        )

    def _expire_pair_codes(self, conn: Any, session_id: str) -> None:
        conn.execute(
            "UPDATE browser_pair_codes SET expires_at = LEAST(expires_at, NOW()) "
            "WHERE session_id = %s AND used_at IS NULL AND expires_at > NOW()",
            (session_id,),
        )

    def _revoke_connection_rows(self, conn: Any, connection_id: str, reason: str) -> None:
        conn.execute(
            "UPDATE browser_connections SET status = 'revoked', revoked_at = NOW() "
            "WHERE id = %s AND status <> 'revoked'",
            (connection_id,),
        )
        conn.execute("DELETE FROM browser_tabs WHERE connection_id = %s", (connection_id,))
        messages = {
            "replaced": "The browser connection was replaced by a newer pairing.",
            "revoked": "Browser access was revoked in IPC. Pair the Edge extension again.",
            "command": "Browser access was revoked while the command was running.",
        }
        error = messages.get(reason, "Browser access was revoked.")
        conn.execute(
            "UPDATE browser_commands SET status = 'cancelled', error_code = %s, error = %s, "
            "finished_at = NOW(), payload = payload - 'value' "
            "WHERE connection_id = %s AND status IN ('pending', 'leased')",
            ("replaced" if reason == "replaced" else "revoked", error, connection_id),
        )
        conn.execute(
            "UPDATE browser_commands SET result = result - 'image' "
            "WHERE connection_id = %s AND result ? 'image'",
            (connection_id,),
        )

    def _disconnect_rows(self, conn: Any, connection_id: str) -> None:
        conn.execute(
            "UPDATE browser_connections SET status = 'disconnected', disconnected_at = NOW(), "
            "paused_at = NULL WHERE id = %s AND status <> 'revoked'",
            (connection_id,),
        )
        conn.execute("DELETE FROM browser_tabs WHERE connection_id = %s", (connection_id,))
        conn.execute(
            "UPDATE browser_commands SET status = 'cancelled', error_code = 'disconnected', error = %s, "
            "finished_at = NOW(), payload = payload - 'value' "
            "WHERE connection_id = %s AND status IN ('pending', 'leased')",
            ("The browser connection was disconnected; the command was cancelled.", connection_id),
        )
        conn.execute(
            "UPDATE browser_commands SET result = result - 'image' "
            "WHERE connection_id = %s AND result ? 'image'",
            (connection_id,),
        )

    def _cancel_tab_commands(self, conn: Any, connection_id: str, tab_id: int, code: str, error: str) -> None:
        conn.execute(
            "UPDATE browser_commands SET status = 'cancelled', error_code = %s, error = %s, "
            "finished_at = NOW(), payload = payload - 'value' "
            "WHERE connection_id = %s AND tab_id = %s AND status IN ('pending', 'leased')",
            (code, error, connection_id, tab_id),
        )
        conn.execute(
            "UPDATE browser_commands SET result = result - 'image' "
            "WHERE connection_id = %s AND tab_id = %s AND result ? 'image'",
            (connection_id, tab_id),
        )

    def _token_connection(
        self,
        conn: Any,
        token: Any,
        *,
        lock: bool = False,
        touch: bool = False,
    ) -> dict[str, Any]:
        raw = _normalize_token(token)
        if not raw:
            raise BrowserError(401, "invalid_token", "The browser extension is not paired. Pair it from the IPC browser panel.")
        row = self._fetch_connection(conn, "c.token_hash = %s", (_hash_token(raw),), lock=lock, touch=touch)
        if row is None:
            raise BrowserError(401, "invalid_token", "The browser extension is not paired. Pair it from the IPC browser panel.")
        if row["status"] == "revoked":
            raise BrowserError(401, "revoked", "Browser access was revoked in IPC. Pair the extension again.")
        return row

    def heartbeat(self, token: Any) -> dict[str, Any]:
        self.ensure_schema()
        with self.db.connect() as conn:
            row = self._token_connection(conn, token, lock=True, touch=True)
            fresh = self._fetch_connection(conn, "c.id = %s", (row["id"],))
            return self._build_state(conn, fresh["session_id"], fresh)

    def extension_state(self, token: Any) -> dict[str, Any]:
        return self.heartbeat(token)

    def authorize_tab(self, token: Any, data: Any) -> dict[str, Any]:
        self.ensure_schema()
        if not isinstance(data, dict):
            raise BrowserError(400, "invalid_tab", "A JSON tab description is required.")
        with self.db.connect() as conn:
            row = self._token_connection(conn, token, lock=True)
            tab_id = _parse_tab_id(data.get("tab_id"))
            origin = normalize_origin(data.get("origin"))
            if not origin:
                raise BrowserError(400, "invalid_tab", "Only a normal http or https tab can be authorized.")
            path = _clean_path(data.get("path", data.get("url_path", "/")))
            title = _clean_text(data.get("title", ""), MAX_TITLE_CHARS)
            connection_id = row["id"]
            existing = conn.execute(
                "SELECT origin FROM browser_tabs WHERE connection_id = %s AND tab_id = %s FOR UPDATE",
                (connection_id, tab_id),
            ).fetchone()
            if existing is None:
                count = conn.execute(
                    "SELECT count(*) AS total FROM browser_tabs WHERE connection_id = %s", (connection_id,)
                ).fetchone()["total"]
                if int(count) >= MAX_LIVE_TABS:
                    raise BrowserError(409, "tab_limit", f"At most {MAX_LIVE_TABS} tabs can be authorized per connection.")
                conn.execute(
                    "INSERT INTO browser_tabs (connection_id, tab_id, origin, url_path, title, "
                    "authorized_at, last_seen_at, refs, refs_snapshot_id, refs_at) "
                    "VALUES (%s, %s, %s, %s, %s, NOW(), NOW(), '{}'::jsonb, NULL, NULL)",
                    (connection_id, tab_id, origin, path, title),
                )
            else:
                conn.execute(
                    "UPDATE browser_tabs SET origin = %s, url_path = %s, title = %s, "
                    "authorized_at = NOW(), last_seen_at = NOW(), refs = '{}'::jsonb, "
                    "refs_snapshot_id = NULL, refs_at = NULL "
                    "WHERE connection_id = %s AND tab_id = %s",
                    (origin, path, title, connection_id, tab_id),
                )
                self._cancel_tab_commands(
                    conn,
                    connection_id,
                    tab_id,
                    "tab_reauth",
                    "The tab authorization was renewed; the previous command was cancelled.",
                )
            if row["status"] == "disconnected":
                conn.execute(
                    "UPDATE browser_connections SET status = 'active', disconnected_at = NULL, "
                    "paused_at = NULL, last_seen_at = NOW() WHERE id = %s",
                    (connection_id,),
                )
            else:
                conn.execute(
                    "UPDATE browser_connections SET last_seen_at = NOW() WHERE id = %s", (connection_id,)
                )
            fresh = self._fetch_connection(conn, "c.id = %s", (connection_id,))
            state = self._build_state(conn, fresh["session_id"], fresh)
        self._notify()
        return state

    def revoke_tab(self, token: Any, tab_id: Any, reason: str = "") -> dict[str, Any]:
        self.ensure_schema()
        with self.db.connect() as conn:
            row = self._token_connection(conn, token, lock=True)
            tab = _parse_tab_id(tab_id)
            connection_id = row["id"]
            conn.execute(
                "DELETE FROM browser_tabs WHERE connection_id = %s AND tab_id = %s",
                (connection_id, tab),
            )
            self._cancel_tab_commands(
                conn,
                connection_id,
                tab,
                "tab_not_authorized",
                "The tab authorization was revoked; the command was cancelled.",
            )
            conn.execute(
                "UPDATE browser_connections SET last_seen_at = NOW() WHERE id = %s", (connection_id,)
            )
            fresh = self._fetch_connection(conn, "c.id = %s", (connection_id,))
            state = self._build_state(conn, fresh["session_id"], fresh)
        self._notify()
        return state

    def disconnect_extension(self, token: Any) -> dict[str, Any]:
        self.ensure_schema()
        with self.db.connect() as conn:
            row = self._token_connection(conn, token, lock=True)
            self._disconnect_rows(conn, row["id"])
            fresh = self._fetch_connection(conn, "c.id = %s", (row["id"],))
            state = self._build_state(conn, fresh["session_id"], fresh)
        self._notify()
        return state

    def _claim_next(self, conn: Any, connection_id: str, *, touch: bool) -> dict[str, Any]:
        row = self._fetch_connection(conn, "c.id = %s", (connection_id,), lock=True, touch=touch)
        if row is None:
            raise BrowserError(401, "invalid_token", "The browser extension is not paired. Pair it from the IPC browser panel.")
        if row["status"] == "revoked":
            raise BrowserError(401, "revoked", "Browser access was revoked in IPC. Pair the extension again.")
        state = self._build_state(conn, row["session_id"], row)
        state["status"] = row["status"]
        state["command"] = None
        if row["status"] != "active":
            return state
        command = conn.execute(
            "SELECT * FROM browser_commands WHERE connection_id = %s AND status = 'pending' "
            "AND expires_at > NOW() ORDER BY created_at ASC, id ASC LIMIT 1 FOR UPDATE",
            (connection_id,),
        ).fetchone()
        if command is None:
            return state
        lease_token = "lse_" + secrets.token_urlsafe(24)
        leased = conn.execute(
            "UPDATE browser_commands SET status = 'leased', lease_token = %s, leased_at = NOW(), "
            "lease_expires_at = LEAST(expires_at, NOW() + make_interval(secs => %s)) "
            "WHERE id = %s AND status = 'pending' RETURNING *",
            (lease_token, COMMAND_LEASE_SECONDS, command["id"]),
        ).fetchone()
        if leased is None:
            return state
        state["command"] = {
            "id": leased["id"],
            "kind": leased["kind"],
            "tab_id": leased["tab_id"],
            "payload": leased.get("payload") if isinstance(leased.get("payload"), dict) else {},
            "lease_token": leased["lease_token"],
            "created_at": leased["created_at"],
            "expires_at": leased["expires_at"],
            "lease_expires_at": leased["lease_expires_at"],
        }
        return state

    def poll_commands(self, token: Any, wait_seconds: Any = 0) -> dict[str, Any]:
        self.ensure_schema()
        with self.db.connect() as conn:
            row = self._token_connection(conn, token)
            connection_id = row["id"]
        try:
            wait_value = float(wait_seconds) if wait_seconds is not None else 0.0
        except (TypeError, ValueError):
            wait_value = 0.0
        if wait_value != wait_value:
            wait_value = 0.0
        wait = max(0.0, min(wait_value, float(MAX_POLL_WAIT_SECONDS)))
        deadline = time.monotonic() + wait
        last_touch = 0.0
        touch_interval = max(1.0, OFFLINE_AFTER_SECONDS / 3.0)
        while True:
            now = time.monotonic()
            touch = last_touch == 0.0 or (now - last_touch) >= touch_interval
            with self.db.connect() as conn:
                outcome = self._claim_next(conn, connection_id, touch=touch)
            if touch:
                last_touch = now
            if (
                outcome.get("command") is not None
                or outcome.get("status") != "active"
                or time.monotonic() >= deadline
            ):
                return outcome
            with self._wake:
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    self._wake.wait(timeout=min(COMMAND_POLL_INTERVAL_SECONDS, remaining))

    def _result_location(self, result: Any, tab: dict[str, Any]) -> tuple[str, str, str]:
        if not isinstance(result, dict):
            raise _ResultInvalid("The extension result must be an object.")
        raw_origin = result.get("origin")
        if raw_origin is not None:
            origin = normalize_origin(raw_origin)
            if not origin or origin != tab["origin"]:
                raise _CrossOrigin()
        path = _clean_path(result.get("path", tab["url_path"]))
        title = _clean_text(result.get("title", tab["title"]), MAX_TITLE_CHARS)
        return tab["origin"], path, title

    def _clean_controls(
        self, raw: Any
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], bool]:
        refs: dict[str, dict[str, Any]] = {}
        controls: list[dict[str, Any]] = []
        if raw is None:
            return refs, controls, False
        if not isinstance(raw, list):
            raise _ResultInvalid("controls must be a list.")
        truncated = len(raw) > MAX_CONTROLS
        for item in raw[:MAX_CONTROLS]:
            if not isinstance(item, dict):
                continue
            ref = item.get("ref")
            if not isinstance(ref, str) or not _REF_RE.fullmatch(ref) or ref in refs:
                continue
            meta = {
                "role": _clean_token(item.get("role"), 24),
                "tag": _clean_token(item.get("tag"), 16),
                "type": _clean_token(item.get("type"), 24),
                "autocomplete": _clean_token(item.get("autocomplete"), 32),
                "name": _clean_text(item.get("name"), 200),
                "ident": _clean_text(item.get("ident"), 100),
                "disabled": bool(item.get("disabled", False)),
            }
            refs[ref] = meta
            controls.append({"ref": ref, **meta, "sensitive": _meta_sensitive(meta)})
        return refs, controls, truncated

    def _clean_tables(self, raw: Any) -> tuple[list[dict[str, Any]], bool]:
        if raw is None:
            return [], False
        if not isinstance(raw, list):
            raise _ResultInvalid("tables must be a list.")
        truncated = len(raw) > MAX_TABLES
        tables: list[dict[str, Any]] = []

        def cell(value: Any) -> str:
            if value is None:
                return ""
            if not isinstance(value, str):
                value = str(value)
            return _clean_text(value, MAX_TABLE_CELL_CHARS)

        for table in raw[:MAX_TABLES]:
            if not isinstance(table, dict):
                raise _ResultInvalid("Each table must be an object.")
            headers = table.get("headers", [])
            rows = table.get("rows", [])
            if headers is None:
                headers = []
            if rows is None:
                rows = []
            if not isinstance(headers, list) or not isinstance(rows, list):
                raise _ResultInvalid("Table headers and rows must be lists.")
            if len(headers) > MAX_TABLE_COLUMNS or len(rows) > MAX_TABLE_ROWS:
                truncated = True
            clean_rows: list[list[str]] = []
            for row in rows[:MAX_TABLE_ROWS]:
                if not isinstance(row, list):
                    raise _ResultInvalid("Each table row must be a list.")
                if len(row) > MAX_TABLE_COLUMNS:
                    truncated = True
                clean_rows.append([cell(value) for value in row[:MAX_TABLE_COLUMNS]])
            tables.append(
                {
                    "headers": [cell(value) for value in headers[:MAX_TABLE_COLUMNS]],
                    "rows": clean_rows,
                }
            )
        return tables, truncated

    def _validate_read(
        self, result: Any, tab: dict[str, Any], payload: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]], str]:
        origin, path, title = self._result_location(result, tab)
        raw_text = result.get("text", "")
        if not isinstance(raw_text, str):
            raise _ResultInvalid("The page text must be a string.")
        raw_max = payload.get("max_chars", DEFAULT_READ_CHARS)
        if isinstance(raw_max, bool) or not isinstance(raw_max, int):
            raw_max = DEFAULT_READ_CHARS
        max_chars = max(MIN_READ_CHARS, min(MAX_READ_CHARS, raw_max))
        text = _clean_page_text(raw_text, MAX_READ_CHARS + 1)
        truncated = bool(result.get("truncated", False))
        if len(text) > max_chars:
            text = text[:max_chars]
            truncated = True
        include_tables = payload.get("include_tables", True)
        tables: list[dict[str, Any]] = []
        if include_tables is not False:
            tables, tables_truncated = self._clean_tables(result.get("tables"))
            truncated = truncated or tables_truncated
        refs, controls, controls_truncated = self._clean_controls(result.get("controls", []))
        truncated = truncated or controls_truncated
        snapshot_id = result.get("snapshot_id")
        if not isinstance(snapshot_id, str) or not _SNAPSHOT_ID_RE.fullmatch(snapshot_id):
            raise _ResultInvalid("A valid snapshot_id is required.")
        cleaned = {
            "origin": origin,
            "path": path,
            "title": title,
            "text": text,
            "tables": tables,
            "controls": controls,
            "truncated": truncated,
            "snapshot_id": snapshot_id,
        }
        return cleaned, refs, snapshot_id

    def _validate_screenshot(self, result: Any, tab: dict[str, Any]) -> dict[str, Any]:
        origin, path, title = self._result_location(result, tab)
        if result.get("media_type") != "image/jpeg":
            raise _ResultInvalid("Screenshots must be JPEG images.")
        data = result.get("data")
        if not isinstance(data, str) or not data:
            raise _ResultInvalid("Screenshot data is missing.")
        if len(data) > (MAX_SCREENSHOT_BYTES * 4) // 3 + 16:
            raise _ResultInvalid("The screenshot is too large.")
        if not _BASE64_RE.fullmatch(data):
            raise _ResultInvalid("Screenshot data is not valid base64.")
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            raise _ResultInvalid("Screenshot data is not valid base64.") from None
        if not raw or len(raw) > MAX_SCREENSHOT_BYTES:
            raise _ResultInvalid("The screenshot is too large.")
        if not raw.startswith(b"\xff\xd8\xff"):
            raise _ResultInvalid("Screenshots must be JPEG images.")
        canonical = base64.b64encode(raw).decode("ascii")
        return {
            "origin": origin,
            "path": path,
            "title": title,
            "image": {"media_type": "image/jpeg", "data": canonical},
        }

    def _validate_scroll(self, result: Any, tab: dict[str, Any]) -> dict[str, Any]:
        origin, path, title = self._result_location(result, tab)
        cleaned: dict[str, Any] = {"origin": origin, "path": path, "title": title}
        for key in ("scroll_x", "scroll_y"):
            value = result.get(key, 0)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value < 0
                or value > 100_000_000
            ):
                raise _ResultInvalid("Scroll positions must be non-negative numbers.")
            cleaned[key] = int(value)
        return cleaned

    def _validate_action(
        self, result: Any, tab: dict[str, Any], payload: dict[str, Any], kind: str
    ) -> dict[str, Any]:
        origin, path, title = self._result_location(result, tab)
        cleaned: dict[str, Any] = {"origin": origin, "path": path, "title": title}
        if kind in ("click", "fill"):
            expected = payload.get("ref")
            if not isinstance(expected, str) or not _REF_RE.fullmatch(expected):
                raise _ResultInvalid("The command is missing its element reference.")
            given = result.get("ref")
            if given is not None and given != expected:
                raise _ResultInvalid("The extension returned a mismatched element reference.")
            cleaned["ref"] = expected
        return cleaned

    def _apply_command_result(
        self,
        conn: Any,
        crow: dict[str, Any],
        cmd: dict[str, Any],
        ok: bool,
        result_payload: dict[str, Any] | None,
        error_code_raw: Any,
        error_text_raw: Any,
    ) -> dict[str, Any]:
        command_id = cmd["id"]
        connection_id = crow["id"]
        kind = cmd["kind"]
        tab_id = cmd.get("tab_id")
        payload = cmd.get("payload") if isinstance(cmd.get("payload"), dict) else {}
        tab = None
        if tab_id is not None:
            tab = conn.execute(
                "SELECT * FROM browser_tabs WHERE connection_id = %s AND tab_id = %s FOR UPDATE",
                (connection_id, tab_id),
            ).fetchone()
        final_ok = ok
        final_code: str | None = None
        final_error: str | None = None
        final_result: dict[str, Any] | None = None
        refs_update: dict[str, dict[str, Any]] | None = None
        snapshot_id: str | None = None
        new_path: str | None = None
        new_title: str | None = None
        tab_revoke = False
        try:
            if final_ok:
                if tab is None:
                    raise _ResultInvalid("The authorized tab no longer exists.", code="tab_not_authorized")
                if kind == "read":
                    cleaned_read, refs, snapshot_id = self._validate_read(result_payload or {}, tab, payload)
                    final_result = cleaned_read
                    refs_update = refs
                    new_path = cleaned_read["path"]
                    new_title = cleaned_read["title"]
                elif kind == "screenshot":
                    cleaned_shot = self._validate_screenshot(result_payload or {}, tab)
                    final_result = cleaned_shot
                    new_path = cleaned_shot["path"]
                    new_title = cleaned_shot["title"]
                elif kind == "scroll":
                    cleaned_scroll = self._validate_scroll(result_payload or {}, tab)
                    final_result = cleaned_scroll
                    new_path = cleaned_scroll["path"]
                    new_title = cleaned_scroll["title"]
                elif kind in ("click", "fill"):
                    cleaned_action = self._validate_action(result_payload or {}, tab, payload, kind)
                    final_result = cleaned_action
                    new_path = cleaned_action["path"]
                    new_title = cleaned_action["title"]
                else:
                    raise _ResultInvalid("Unsupported browser command.")
        except _CrossOrigin:
            final_ok = False
            final_code = "cross_origin_navigation"
            final_error = (
                "The tab navigated to a different origin; its authorization was revoked. "
                "Authorize the tab again in the extension popup."
            )
            final_result = None
            tab_revoke = True
        except _ResultInvalid as exc:
            final_ok = False
            final_code = exc.code if _ERROR_CODE_RE.fullmatch(str(exc.code or "")) else "invalid_result"
            final_error = _clean_error(str(exc))
            final_result = None
        if not final_ok:
            if final_code is None:
                final_code = (
                    error_code_raw
                    if isinstance(error_code_raw, str) and _ERROR_CODE_RE.fullmatch(error_code_raw)
                    else "extension_error"
                )
                final_error = _clean_error(error_text_raw)
            if final_code in _REVOKE_TAB_CODES:
                tab_revoke = True
        if final_ok:
            conn.execute(
                "UPDATE browser_commands SET status = 'succeeded', result = %s, error = NULL, "
                "error_code = NULL, finished_at = NOW(), payload = payload - 'value' WHERE id = %s",
                (Jsonb(final_result), command_id),
            )
            if kind == "read":
                conn.execute(
                    "UPDATE browser_tabs SET url_path = %s, title = %s, refs = %s, "
                    "refs_snapshot_id = %s, refs_at = NOW(), last_seen_at = NOW() "
                    "WHERE connection_id = %s AND tab_id = %s",
                    (new_path, new_title, Jsonb(refs_update or {}), snapshot_id, connection_id, tab_id),
                )
            elif kind in ("click", "fill"):
                conn.execute(
                    "UPDATE browser_tabs SET url_path = %s, title = %s, refs = '{}'::jsonb, "
                    "refs_snapshot_id = NULL, refs_at = NULL, last_seen_at = NOW() "
                    "WHERE connection_id = %s AND tab_id = %s",
                    (new_path, new_title, connection_id, tab_id),
                )
            else:
                conn.execute(
                    "UPDATE browser_tabs SET url_path = %s, title = %s, last_seen_at = NOW() "
                    "WHERE connection_id = %s AND tab_id = %s",
                    (new_path, new_title, connection_id, tab_id),
                )
            status = "succeeded"
        else:
            conn.execute(
                "UPDATE browser_commands SET status = 'failed', result = NULL, error_code = %s, "
                "error = %s, finished_at = NOW(), payload = payload - 'value' WHERE id = %s",
                (final_code, final_error, command_id),
            )
            if tab_id is not None:
                conn.execute(
                    "UPDATE browser_tabs SET refs = '{}'::jsonb, refs_snapshot_id = NULL, refs_at = NULL "
                    "WHERE connection_id = %s AND tab_id = %s",
                    (connection_id, tab_id),
                )
            if tab_revoke and tab_id is not None:
                conn.execute(
                    "DELETE FROM browser_tabs WHERE connection_id = %s AND tab_id = %s",
                    (connection_id, tab_id),
                )
                self._cancel_tab_commands(
                    conn,
                    connection_id,
                    tab_id,
                    final_code,
                    "The tab authorization was removed; other commands were cancelled.",
                )
            status = "failed"
        return {
            "accepted": True,
            "duplicate": False,
            "command_id": command_id,
            "status": status,
            "ok": final_ok,
            "error_code": final_code if not final_ok else None,
        }

    def report_result(self, token: Any, command_id: Any, body: Any) -> dict[str, Any]:
        self.ensure_schema()
        if not _normalize_token(token):
            raise BrowserError(401, "invalid_token", "The browser extension is not paired. Pair it from the IPC browser panel.")
        if not isinstance(command_id, str) or not _COMMAND_ID_RE.fullmatch(command_id):
            raise BrowserError(404, "command_not_found", "The browser command was not found.")
        if not isinstance(body, dict):
            raise BrowserError(400, "invalid_result", "A JSON object is required.")
        ok = body.get("ok")
        if not isinstance(ok, bool):
            raise BrowserError(400, "invalid_result", "The result must include a boolean ok field.")
        lease_token = body.get("lease_token")
        if not isinstance(lease_token, str) or not (8 <= len(lease_token) <= 200):
            raise BrowserError(400, "invalid_lease", "A command lease_token is required.")
        result_payload = body.get("result")
        if result_payload is not None and not isinstance(result_payload, dict):
            raise BrowserError(400, "invalid_result", "The result field must be an object.")
        if result_payload is not None and _json_size(result_payload) > MAX_RESULT_BYTES:
            raise BrowserError(413, "result_too_large", "The browser result is too large.")
        conflict: BrowserError | None = None
        response: dict[str, Any] | None = None
        with self.db.connect() as conn:
            crow = self._token_connection(conn, token, lock=True)
            cmd = conn.execute(
                "SELECT *, (lease_expires_at IS NOT NULL AND lease_expires_at <= NOW()) AS lease_expired "
                "FROM browser_commands WHERE id = %s AND connection_id = %s FOR UPDATE",
                (command_id, crow["id"]),
            ).fetchone()
            if cmd is None:
                raise BrowserError(404, "command_not_found", "The browser command was not found.")
            stored_lease = cmd.get("lease_token") or ""
            if not stored_lease or not hmac.compare_digest(str(stored_lease), lease_token):
                conflict = BrowserError(409, "invalid_lease", "The command lease is not valid for this result.")
            elif cmd["status"] in ("succeeded", "failed", "expired", "cancelled"):
                response = {
                    "accepted": True,
                    "duplicate": True,
                    "command_id": command_id,
                    "status": cmd["status"],
                    "ok": cmd["status"] == "succeeded",
                }
            elif cmd["status"] != "leased":
                conflict = BrowserError(409, "command_not_leased", "The browser command is not leased.")
            elif bool(cmd.get("lease_expired")):
                conn.execute(
                    "UPDATE browser_commands SET status = 'failed', error_code = 'timeout', error = %s, "
                    "finished_at = NOW(), payload = payload - 'value' WHERE id = %s",
                    (
                        "The browser command lease expired before it finished and it will not be retried.",
                        command_id,
                    ),
                )
                conflict = BrowserError(409, "lease_expired", "The command lease expired; the result was not accepted.")
            else:
                response = self._apply_command_result(
                    conn,
                    crow,
                    cmd,
                    ok,
                    result_payload,
                    body.get("error_code"),
                    body.get("error"),
                )
        if conflict is not None:
            raise conflict
        self._notify()
        if response is None:
            raise BrowserError(500, "browser_error", "The browser command result could not be recorded.")
        return response

    def _tool_arguments(self, name: str, arguments: Any) -> dict[str, Any]:
        if arguments is None:
            raw: dict[str, Any] = {}
        elif isinstance(arguments, dict):
            raw = arguments
        else:
            raise _ResultInvalid("Browser tool arguments must be an object.", "invalid_arguments")
        if name == "browser_status":
            if raw:
                raise _ResultInvalid("browser_status does not accept arguments.", "invalid_arguments")
            return {}
        if name not in _TOOL_KIND_BY_NAME:
            raise _ResultInvalid("Unknown browser tool.", "unknown_tool")
        allowed = {
            "browser_read": {"tab_id", "max_chars", "include_tables"},
            "browser_screenshot": {"tab_id"},
            "browser_scroll": {"tab_id", "direction", "amount"},
            "browser_click": {"tab_id", "ref"},
            "browser_fill": {"tab_id", "ref", "value"},
        }[name]
        unexpected = sorted(set(raw) - allowed)
        if unexpected:
            raise _ResultInvalid("Unexpected browser tool argument: " + unexpected[0], "invalid_arguments")
        if "tab_id" not in raw:
            raise _ResultInvalid("A tab_id argument is required.", "invalid_arguments")
        tab_id = _parse_tab_id(raw.get("tab_id"))
        if name == "browser_read":
            max_chars = raw.get("max_chars", DEFAULT_READ_CHARS)
            if isinstance(max_chars, bool) or not isinstance(max_chars, int) or not (MIN_READ_CHARS <= max_chars <= MAX_READ_CHARS):
                raise _ResultInvalid("max_chars must be an integer between 200 and 12000.", "invalid_arguments")
            include_tables = raw.get("include_tables", True)
            if not isinstance(include_tables, bool):
                raise _ResultInvalid("include_tables must be a boolean.", "invalid_arguments")
            return {"tab_id": tab_id, "max_chars": max_chars, "include_tables": include_tables}
        if name == "browser_screenshot":
            return {"tab_id": tab_id}
        if name == "browser_scroll":
            direction = raw.get("direction")
            if not isinstance(direction, str) or direction not in ("up", "down", "top", "bottom"):
                raise _ResultInvalid("direction must be one of up, down, top, or bottom.", "invalid_arguments")
            amount = raw.get("amount", DEFAULT_SCROLL_AMOUNT)
            if isinstance(amount, bool) or not isinstance(amount, int) or not (MIN_SCROLL_AMOUNT <= amount <= MAX_SCROLL_AMOUNT):
                raise _ResultInvalid("amount must be an integer between 40 and 2000.", "invalid_arguments")
            return {"tab_id": tab_id, "direction": direction, "amount": amount}
        ref = raw.get("ref")
        if not isinstance(ref, str) or not _REF_RE.fullmatch(ref):
            raise _ResultInvalid("ref must be an element reference returned by browser_read.", "invalid_arguments")
        if name == "browser_click":
            return {"tab_id": tab_id, "ref": ref}
        value = raw.get("value")
        if not isinstance(value, str) or len(value) > MAX_FILL_VALUE_CHARS or "\x00" in value:
            raise _ResultInvalid("value must be a string of at most 2000 characters.", "invalid_arguments")
        return {"tab_id": tab_id, "ref": ref, "value": value}

    def execute_tool(self, session_id: Any, owner: Any, name: Any, arguments: Any) -> dict[str, Any]:
        if not isinstance(name, str) or (name != "browser_status" and name not in _TOOL_KIND_BY_NAME):
            return {"ok": False, "error": "Unknown browser tool.", "code": "unknown_tool"}
        try:
            args = self._tool_arguments(name, arguments)
            self.ensure_schema()
            owner_hash = normalize_owner(owner) if isinstance(owner, str) else ""
            sid = session_id if isinstance(session_id, str) else ""
            if name == "browser_status":
                return self._tool_status(sid, owner_hash)
            return self._tool_command(name, sid, owner_hash, args)
        except BrowserError as exc:
            return {"ok": False, "error": exc.message, "code": exc.code}
        except _ResultInvalid as exc:
            return {"ok": False, "error": str(exc), "code": exc.code}

    def _tool_status(self, session_id: str, owner_hash: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            self._require_session(conn, session_id)
            self._enforce_tool_owner(conn, session_id, owner_hash)
            self._sweep(conn)
            self._maybe_prune(conn)
            row = self._latest_connection(conn, session_id)
            state = self._build_state(conn, session_id, row)
        live = row if row is not None and row.get("status") != "revoked" else None
        online = bool(live and live.get("online"))
        ready = bool(live and live.get("status") == "active" and online and state.get("tabs"))
        return {
            "ok": True,
            "session_id": session_id,
            "connection": state["connection"],
            "tabs": state["tabs"],
            "online": online,
            "ready": ready,
            "untrusted": True,
            "warning": UNTRUSTED_NOTICE,
        }

    def _tool_command(
        self, name: str, session_id: str, owner_hash: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        kind = _TOOL_KIND_BY_NAME[name]
        tab_id = int(args["tab_id"])
        command_id = "cmd_" + secrets.token_hex(12)
        with self.db.connect() as conn:
            self._require_session(conn, session_id)
            self._enforce_tool_owner(conn, session_id, owner_hash)
            self._sweep(conn)
            live = self._fetch_connection(
                conn, "c.session_id = %s AND c.status <> %s", (session_id, "revoked"), lock=True
            )
            if live is None:
                revoked = conn.execute(
                    "SELECT 1 AS found FROM browser_connections WHERE session_id = %s AND status = 'revoked' LIMIT 1",
                    (session_id,),
                ).fetchone()
                if revoked is not None:
                    raise BrowserError(
                        409,
                        "revoked",
                        "Browser access was revoked. Pair the Edge extension again from IPC.",
                    )
                raise BrowserError(
                    409,
                    "no_connection",
                    "No Edge browser is paired with this conversation. Generate a pairing code in IPC's Edge browser panel and pair the extension.",
                )
            status = live.get("status")
            if status == "paused":
                raise BrowserError(409, "paused", "Browser control is paused in IPC. Resume it before running browser tools.")
            if status == "disconnected":
                raise BrowserError(409, "disconnected", "The Edge extension is disconnected. Authorize the active tab again from the extension popup.")
            if not live.get("online"):
                raise BrowserError(503, "extension_offline", "The Edge extension is offline. Open Edge and the extension popup, then reconnect.")
            tab = conn.execute(
                "SELECT tab_id, origin, url_path, title, refs, refs_snapshot_id, "
                "(refs_snapshot_id IS NOT NULL AND refs_at IS NOT NULL AND "
                "refs_at > NOW() - make_interval(secs => %s)) AS refs_valid "
                "FROM browser_tabs WHERE connection_id = %s AND tab_id = %s FOR UPDATE",
                (REF_TTL_SECONDS, live["id"], tab_id),
            ).fetchone()
            if tab is None:
                raise BrowserError(
                    409,
                    "tab_not_authorized",
                    "That tab is not authorized. Authorize the active tab in the Edge extension popup.",
                )
            payload: dict[str, Any] = {}
            if kind == "read":
                payload = {"max_chars": args["max_chars"], "include_tables": args["include_tables"]}
            elif kind == "scroll":
                payload = {"direction": args["direction"], "amount": args["amount"]}
            elif kind in ("click", "fill"):
                refs = tab.get("refs") if isinstance(tab.get("refs"), dict) else {}
                ref = str(args["ref"])
                meta = refs.get(ref)
                if not tab.get("refs_valid") or not tab.get("refs_snapshot_id") or not isinstance(meta, dict):
                    raise BrowserError(409, "stale_ref", "The element reference is missing or expired. Run browser_read again before using refs.")
                if bool(meta.get("disabled")):
                    if kind == "click":
                        raise BrowserError(409, "not_interactable", "That element is disabled and cannot be clicked.")
                    raise BrowserError(409, "not_interactable", "That field is disabled and cannot be filled.")
                if kind == "click":
                    if sensitive_click_name(str(meta.get("name", ""))):
                        raise BrowserError(
                            409,
                            "blocked_action",
                            "That control looks like a payment, purchase, order, or money-transfer action; browser clicks cannot perform it.",
                        )
                    if str(meta.get("role", "")) not in CLICKABLE_ROLES:
                        raise BrowserError(409, "not_interactable", "That element is not an allowed clickable control.")
                else:
                    if _meta_sensitive(meta):
                        raise BrowserError(
                            409,
                            "sensitive_field",
                            "Passwords, payment details, verification codes, tokens, and other sensitive fields cannot be filled by the browser bridge.",
                        )
                    tag = str(meta.get("tag", ""))
                    type_ = str(meta.get("type", ""))
                    if not (tag in ("textarea", "select") or (tag == "input" and type_ in FILLABLE_INPUT_TYPES)):
                        raise BrowserError(
                            409,
                            "not_interactable",
                            "Only non-sensitive text, search, email, url, tel, number, textarea, and select fields can be filled.",
                        )
                payload = {"ref": ref, "snapshot_id": tab.get("refs_snapshot_id")}
                if kind == "fill":
                    payload["value"] = args["value"]
            if kind in ("scroll", "click", "fill"):
                conn.execute(
                    "UPDATE browser_tabs SET refs = '{}'::jsonb, refs_snapshot_id = NULL, refs_at = NULL "
                    "WHERE connection_id = %s AND tab_id = %s",
                    (live["id"], tab_id),
                )
            conn.execute(
                "INSERT INTO browser_commands (id, connection_id, session_id, tab_id, kind, payload, status, created_at, expires_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'pending', NOW(), NOW() + make_interval(secs => %s))",
                (command_id, live["id"], session_id, tab_id, kind, Jsonb(payload), COMMAND_TIMEOUT_SECONDS),
            )
        self._notify()
        return self._await_command(command_id, session_id)

    def _await_command(self, command_id: str, session_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + COMMAND_TIMEOUT_SECONDS + 2.5
        while True:
            with self.db.connect() as conn:
                self._sweep(conn)
                self._maybe_prune(conn)
                row = conn.execute("SELECT * FROM browser_commands WHERE id = %s", (command_id,)).fetchone()
            if row is None:
                return {"ok": False, "error": "The browser command was not found.", "code": "command_not_found", "command_id": command_id}
            status = row.get("status")
            if status in ("succeeded", "failed", "expired", "cancelled"):
                if status == "succeeded":
                    stored = row.get("result") if isinstance(row.get("result"), dict) else {}
                    result = dict(stored)
                    image = None
                    if row.get("kind") == "screenshot":
                        image = result.pop("image", None)
                        with self.db.connect() as conn:
                            conn.execute("UPDATE browser_commands SET result = result - 'image' WHERE id = %s", (command_id,))
                    output: dict[str, Any] = {"ok": True, "tab_id": row.get("tab_id"), "command_id": command_id}
                    output.update(result)
                    if image is not None:
                        output["image"] = image
                    output["untrusted"] = True
                    output["warning"] = UNTRUSTED_NOTICE
                    if row.get("kind") == "read":
                        output["refs_ttl_seconds"] = int(REF_TTL_SECONDS)
                    return output
                code = row.get("error_code") or ("timeout" if status == "expired" else status)
                return {
                    "ok": False,
                    "error": row.get("error") or "The browser command did not complete.",
                    "code": code,
                    "tab_id": row.get("tab_id"),
                    "command_id": command_id,
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self.db.connect() as conn:
                    self._sweep(conn)
                    conn.execute(
                        "UPDATE browser_commands SET status = 'failed', error_code = 'timeout', error = %s, "
                        "finished_at = NOW(), payload = payload - 'value' "
                        "WHERE id = %s AND status IN ('pending', 'leased')",
                        ("The browser command timed out before the extension completed it.", command_id),
                    )
                    conn.execute(
                        "UPDATE browser_tabs SET refs = '{}'::jsonb, refs_snapshot_id = NULL, refs_at = NULL "
                        "WHERE connection_id = %s AND tab_id = %s",
                        (row.get("connection_id"), row.get("tab_id")),
                    )
                continue
            with self._wake:
                self._wake.wait(timeout=min(0.25, remaining))


_TOOL_KIND_BY_NAME = {
    "browser_read": "read",
    "browser_screenshot": "screenshot",
    "browser_scroll": "scroll",
    "browser_click": "click",
    "browser_fill": "fill",
}

_BROWSER_SERVICES: dict[int, BrowserService] = {}
_SERVICE_LOCK = threading.Lock()


def get_browser_service(state: Any) -> BrowserService:
    key = id(state)
    service = _BROWSER_SERVICES.get(key)
    if service is not None and service.state is state:
        return service
    with _SERVICE_LOCK:
        service = _BROWSER_SERVICES.get(key)
        if service is not None and service.state is state:
            return service
        service = BrowserService(state)
        _BROWSER_SERVICES[key] = service
        return service
