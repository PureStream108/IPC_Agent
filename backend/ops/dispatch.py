"""Preview and confirm project dispatch for Ops conversations."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from typing import Any, Callable

from backend.core.config import CATEGORIES
from backend.ops import management
from backend.ops.management import ManagementError
from backend.projects import store as project_store

logger = logging.getLogger("ipc.ops.dispatch")

MAX_ITEMS = 25
MAX_CONFIG_BYTES = 16384
MAX_CONFIRM_TEXT = 200
DEFAULT_MODE = "queue"
ITEM_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SESSION_RE = re.compile(r"^ops_[a-f0-9]{16}$")
DISPATCH_ID_RE = re.compile(r"^dsp_[a-f0-9]{16}$")
PLATFORM_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SKILL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
WORKSPACE_COOKIE = "ipc_workspace"

_ITEM_FIELDS = (
    "item_key", "temp_id", "title", "goal", "category", "platform", "external_id",
    "origin", "priority", "tags", "skill_id", "config",
)
_WORKSPACE_MARKERS = ("预览", "preview", "分发", "dispatch", "确认")


class DispatchError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class DispatchNotFound(DispatchError):
    def __init__(self, message: str = "dispatch not found"):
        super().__init__(message, 404)


class DispatchForbidden(DispatchError):
    def __init__(self, message: str = "dispatch belongs to another workspace"):
        super().__init__(message, 403)


class DispatchConflict(DispatchError):
    def __init__(self, message: str = "dispatch conflict"):
        super().__init__(message, 409)


class DispatchStale(DispatchError):
    def __init__(self, message: str = "dispatch preview has changed"):
        super().__init__(message, 409)


def _owner_hash(owner: str) -> str:
    if not isinstance(owner, str) or not owner:
        return ""
    return hashlib.sha256(owner.encode("utf-8")).hexdigest()


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def canonical_digest(payload: Any) -> str:
    return hashlib.sha256(_dumps(payload).encode("utf-8")).hexdigest()


def _loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


def _as_message_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value <= 9223372036854775807 else None
    if isinstance(value, str) and value.isdigit():
        number = int(value)
        return number if 0 < number <= 9223372036854775807 else None
    return None


def _require_session(session_id: Any) -> str:
    if not isinstance(session_id, str) or not SESSION_RE.fullmatch(session_id):
        raise DispatchError("invalid ops session id")
    return session_id


def _require_dispatch_id(dispatch_id: Any) -> str:
    if not isinstance(dispatch_id, str) or not DISPATCH_ID_RE.fullmatch(dispatch_id):
        raise DispatchError("invalid dispatch_id")
    return dispatch_id


def _mgt(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return function(*args, **kwargs)
    except ManagementError as exc:
        raise DispatchError(str(exc), getattr(exc, "status_code", 400)) from exc


def item_label(item: dict[str, Any]) -> str:
    tag = item.get("platform") or item.get("category") or "misc"
    return f"{item.get('title', '')} [{tag}]"


def validate_items(
    items: Any,
    *,
    session_id: str = "",
    resolve_skill: Callable[[str], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        raise DispatchError("items must be a list")
    if not items or len(items) > MAX_ITEMS:
        raise DispatchError(f"items must contain between 1 and {MAX_ITEMS} entries")
    normalized: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for index, raw in enumerate(items):
        number = index + 1
        if not isinstance(raw, dict):
            raise DispatchError(f"item {number} must be an object")
        unknown = sorted(key for key in raw if key not in _ITEM_FIELDS)
        if unknown:
            raise DispatchError(f"item {number} has unexpected field(s): " + ", ".join(unknown))
        explicit_key = raw.get("item_key")
        temp_id = raw.get("temp_id")
        if explicit_key is not None and temp_id is not None and explicit_key != temp_id:
            raise DispatchError(f"item {number}: item_key and temp_id must match")
        key_value = explicit_key if explicit_key is not None else temp_id
        if key_value is None:
            key = f"item-{number}"
        elif isinstance(key_value, str) and ITEM_KEY_RE.fullmatch(key_value.strip()):
            key = key_value.strip()
        else:
            raise DispatchError(f"item {number}: invalid item_key")
        if key.casefold() in seen_keys:
            raise DispatchError(f"duplicate item_key: {key}")
        seen_keys.add(key.casefold())
        title = _mgt(management._require_text, raw.get("title"), "title", max_length=200, single_line=True)
        goal = _mgt(management._require_text, raw.get("goal"), "goal", max_length=8000)
        origin_raw = raw.get("origin")
        if origin_raw is not None and (not isinstance(origin_raw, str) or origin_raw.strip()):
            origin = _mgt(management._require_text, origin_raw, "origin", max_length=2000)
        else:
            prefix = f"Dispatched from Ops session {session_id}" if session_id else "Dispatched from Ops"
            origin = f"{prefix}: {title}"
        category = raw.get("category", "misc")
        if category is None:
            category = "misc"
        if not isinstance(category, str) or category not in CATEGORIES:
            raise DispatchError(f"item {number}: category must be one of " + ", ".join(CATEGORIES))
        platform = raw.get("platform")
        if platform is not None:
            if not isinstance(platform, str) or not PLATFORM_RE.fullmatch(platform.strip()):
                raise DispatchError(f"item {number}: invalid platform")
            platform = platform.strip()
        external_id = None
        if raw.get("external_id") is not None:
            external_id = _mgt(management._optional_text, raw.get("external_id"), "external_id", max_length=240)
        priority = _mgt(
            management._require_int, raw.get("priority", 0), "priority",
            minimum=management.PRIORITY_MIN, maximum=management.PRIORITY_MAX,
        )
        tags = _mgt(management._tags, raw.get("tags") if raw.get("tags") is not None else [], field="tags")
        skill_id = raw.get("skill_id")
        if skill_id is not None:
            if not isinstance(skill_id, str) or not SKILL_ID_RE.fullmatch(skill_id.strip()):
                raise DispatchError(f"item {number}: invalid skill_id")
            skill_id = skill_id.strip()
        skill = None
        if skill_id is not None:
            if resolve_skill is None:
                raise DispatchError("platform skill resolution is unavailable")
            try:
                meta = resolve_skill(skill_id)
            except DispatchError:
                raise
            except Exception as exc:
                raise DispatchError(f"unknown platform skill: {skill_id}") from exc
            if not isinstance(meta, dict) or meta.get("id") != skill_id or not isinstance(meta.get("name"), str):
                raise DispatchError(f"unknown platform skill: {skill_id}")
            skill = {
                "id": skill_id,
                "name": meta.get("name"),
                "description": str(meta.get("description") or ""),
            }
        config = raw.get("config", {})
        if config is None:
            config = {}
        if not isinstance(config, dict):
            raise DispatchError(f"item {number}: config must be an object")
        try:
            encoded = json.dumps(config, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise DispatchError(f"item {number}: config is not valid JSON") from exc
        if len(encoded.encode("utf-8")) > MAX_CONFIG_BYTES:
            raise DispatchError(f"item {number}: config is too large")
        normalized.append({
            "item_key": key,
            "title": title,
            "goal": goal,
            "category": category,
            "platform": platform,
            "external_id": external_id,
            "origin": origin,
            "priority": priority,
            "tags": tags,
            "skill": skill,
            "config": config,
        })
    return normalized


def _normalize_mode(mode: Any) -> str:
    if mode is None:
        return DEFAULT_MODE
    if mode not in ("queue", "draft"):
        raise DispatchError("mode must be queue or draft")
    return mode


def build_preview(items: list[dict[str, Any]], *, mode: str = DEFAULT_MODE) -> tuple[dict[str, Any], str]:
    mode = _normalize_mode(mode)
    ordered = sorted(enumerate(items), key=lambda pair: (-int(pair[1].get("priority") or 0), pair[0]))
    queue_order = [item["item_key"] for _, item in ordered]
    preview = {"schema_version": 1, "mode": mode, "queue_order": queue_order, "items": items}
    return preview, canonical_digest(preview)


_QUESTION_RE = re.compile("能不能|可不可以|行不行|好不好|要不要|是否|是不是|对不对|确认一下|看一下|看看")
_REJECT_RE = re.compile(
    "取消|不要|不用|先不|暂不|先别|别开始|别分发|别执行|别创建|别弄|别动|不确认|不行|不可以|不同意|不好|不对|拒绝|算了|"
    "停止|暂停|驳回|等一下|等等|等一等|先等|稍等|再看看|再考虑|再想想|改一下|修改|更改|换成|换一个|重新生成|重新做|重新确认|重新来|重做|调整|"
    r"\bchange\b|\bcancel\b|\breject\b|\bstop\b|\bwait\b|\bhold\b|\bmodify\b|\bedit\b|\brevise\b|\bupdate\b|"
    r"\bnope\b|\bnah\b|\babort\b|\bnot now\b|\bnot yet\b|\bdon['’]?t\b|\bdo not\b|\bno\b|\bnever\s*mind\b|\bgo back\b"
)
_AFFIRM_TOKENS = tuple(sorted({
    "没问题", "确认分发", "确认开始", "确认执行", "确认创建", "确认", "确定", "可以", "行", "好", "好的", "好吧",
    "同意", "批准", "通过", "开始", "执行", "创建", "继续", "提交", "运行", "分发", "就这", "就这样", "就这个",
    "按这个来", "按这个办", "按这个执行", "按这个", "是的", "是", "嗯", "对",
    "okay", "ok", "yes", "yep", "yeah", "sure", "confirm", "confirmed", "proceed", "start", "approved",
    "approve", "lgtm", "goahead", "doit", "doitnow", "shipit", "createthem", "dispatchit", "runit", "startit",
    "create", "dispatch", "run", "execute", "continue", "accept", "accepted", "agree",
}, key=len, reverse=True))
_AFFIRM_FILLERS = tuple(sorted({
    "吧", "啊", "呀", "哦", "了", "哈", "啦", "嘛", "都", "全", "全部", "的",
    "please", "then", "now", "and", "just", "all", "everything", "it", "them",
}, key=len, reverse=True))


def _is_affirmation(text: str) -> bool:
    compact = re.sub(r"[\s，,。.!！~～、;；:：]+", "", text)
    if not compact:
        return False
    index = 0
    matched = False
    while index < len(compact):
        token = next((entry for entry in _AFFIRM_TOKENS if compact.startswith(entry, index)), None)
        if token is not None:
            matched = True
            index += len(token)
            continue
        filler = next((entry for entry in _AFFIRM_FILLERS if compact.startswith(entry, index)), None)
        if filler is not None:
            index += len(filler)
            continue
        return False
    return matched


def classify_confirmation(text: Any) -> str:
    if not isinstance(text, str):
        return "not_confirmation"
    stripped = text.strip()
    if not stripped or len(stripped) > MAX_CONFIRM_TEXT:
        return "not_confirmation"
    lowered = stripped.lower()
    if "?" in lowered or "？" in lowered:
        return "not_confirmation"
    compact = " ".join(lowered.split())
    tail = compact.rstrip("。.!！~～,，、;； ")
    if re.search(r"(吗|呢|么|嘛)$", tail):
        return "not_confirmation"
    if re.fullmatch(r"no problem(?: at all)?\s*[.!。]*", compact):
        return "confirmed"
    if _REJECT_RE.search(compact):
        return "rejected"
    if _QUESTION_RE.search(compact):
        return "not_confirmation"
    if _is_affirmation(compact):
        return "confirmed"
    return "not_confirmation"


def _mentions(content: str, row: dict[str, Any], markers: tuple[str, ...]) -> bool:
    lowered = (content or "").lower()
    dispatch_id = str(row.get("id") or "")
    digest = str(row.get("preview_digest") or "")
    if dispatch_id and dispatch_id in lowered:
        return True
    if digest and digest[:12] in lowered:
        return True
    return any(marker in lowered for marker in markers)


_DISPATCH_TOKEN_RE = re.compile(r"dsp_[a-f0-9]{16}")


def _quotes_exact_preview(content: str, row: dict[str, Any]) -> bool:
    lowered = (content or "").lower()
    row_id = str(row.get("id") or "")
    digest = str(row.get("preview_digest") or "").lower()
    others = _DISPATCH_TOKEN_RE.findall(lowered)
    if any(other != row_id for other in others):
        return False
    if row_id and row_id in lowered:
        return True
    return bool(digest and digest[:12] in lowered)


class DispatchService:
    def __init__(self, state) -> None:
        self.state = state

    def _skill_resolver(self, owner: str) -> Callable[[str], dict[str, Any]]:
        cache: dict[str, dict[str, Any]] = {}

        def resolve(skill_id: str) -> dict[str, Any]:
            if skill_id in cache:
                return cache[skill_id]
            from backend.platform_skills.service import service_for_state

            meta = service_for_state(self.state).get_skill(skill_id, owner=owner)
            cache[skill_id] = meta
            return meta

        return resolve

    def _fetch_row(self, conn: Any, dispatch_id: str) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM ops_dispatches WHERE id = %s", (dispatch_id,)).fetchone()
        return dict(row) if row is not None else None

    def _item_rows(self, conn: Any, dispatch_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT item_key, position, project_id FROM ops_dispatch_items WHERE dispatch_id = %s ORDER BY position, item_key",
            (dispatch_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def _load_view(self, dispatch_id: str) -> dict[str, Any]:
        with self.state.db.connect() as conn:
            row = self._fetch_row(conn, dispatch_id)
            if row is None:
                raise DispatchNotFound()
            items = self._item_rows(conn, dispatch_id)
        return _view(row, items)

    def _check_owner(self, row: dict[str, Any], owner: str, strict: bool) -> None:
        given = _owner_hash(owner)
        stored = str(row.get("owner_hash") or "")
        if stored and stored != given:
            raise DispatchForbidden()
        if strict and not given:
            raise DispatchForbidden("workspace owner is required")

    def _latest(self, session_id: str, *, status: str | None = None) -> dict[str, Any] | None:
        sql = "SELECT * FROM ops_dispatches WHERE session_id = %s"
        params: list[Any] = [session_id]
        if status is not None:
            sql += " AND status = %s"
            params.append(status)
        sql += " ORDER BY preview_version DESC, id DESC LIMIT 1"
        with self.state.db.connect() as conn:
            row = conn.execute(sql, tuple(params)).fetchone()
        return dict(row) if row is not None else None

    def get(self, dispatch_id: str, *, owner: str = "", session_id: str | None = None, strict_owner: bool = False) -> dict[str, Any]:
        dispatch_id = _require_dispatch_id(dispatch_id)
        with self.state.db.connect() as conn:
            row = self._fetch_row(conn, dispatch_id)
            if row is None:
                raise DispatchNotFound()
            if session_id is not None and row["session_id"] != session_id:
                raise DispatchNotFound()
            self._check_owner(row, owner, strict_owner)
            items = self._item_rows(conn, dispatch_id)
        return _view(row, items)

    def list_for_session(self, session_id: str, owner: str = "", *, strict_owner: bool = False) -> dict[str, Any]:
        session_id = _require_session(session_id)
        if strict_owner and not _owner_hash(owner):
            raise DispatchForbidden("workspace owner is required")
        with self.state.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM ops_dispatches WHERE session_id = %s ORDER BY preview_version DESC, id DESC",
                (session_id,),
            ).fetchall()
            views: list[dict[str, Any]] = []
            for raw in rows:
                row = dict(raw)
                stored = str(row.get("owner_hash") or "")
                given = _owner_hash(owner)
                if stored and stored != given:
                    if strict_owner:
                        raise DispatchForbidden()
                    continue
                if not stored and owner and strict_owner:
                    raise DispatchForbidden()
                items = self._item_rows(conn, row["id"])
                views.append(_view(row, items))
        return {"ok": True, "dispatches": views, "count": len(views)}

    def propose(
        self,
        session_id: str,
        owner: str,
        items: Any,
        *,
        mode: str = DEFAULT_MODE,
        refresh: bool = False,
        actor: str = "ops-agent",
    ) -> dict[str, Any]:
        session_id = _require_session(session_id)
        mode = _normalize_mode(mode)
        if not isinstance(refresh, bool):
            raise DispatchError("refresh must be a boolean")
        normalized = validate_items(items, session_id=session_id, resolve_skill=self._skill_resolver(owner or ""))
        preview, digest = build_preview(normalized, mode=mode)
        owner_hash = _owner_hash(owner)
        key = "ops-dispatch:" + session_id
        now_id = "dsp_" + uuid.uuid4().hex[:16]
        reused = False
        superseded = False
        previous_id: str | None = None
        with self.state.db.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
            exists = conn.execute("SELECT id FROM sessions WHERE id = %s", (session_id,)).fetchone()
            if exists is None:
                raise DispatchNotFound("ops session not found")
            pending_row = conn.execute(
                "SELECT * FROM ops_dispatches WHERE session_id = %s AND status = 'pending' ORDER BY preview_version DESC LIMIT 1 FOR UPDATE",
                (session_id,),
            ).fetchone()
            pending = dict(pending_row) if pending_row is not None else None
            if pending is not None:
                self._check_owner(pending, owner, False)
                if not refresh and pending.get("preview_digest") == digest:
                    reused = True
                    dispatch_id = pending["id"]
                    rows = self._item_rows(conn, dispatch_id)
                    view = _view(pending, rows)
                else:
                    conn.execute(
                        "UPDATE ops_dispatches SET status = 'superseded', updated_at = now() WHERE id = %s AND status = 'pending'",
                        (pending["id"],),
                    )
                    superseded = True
                    previous_id = pending["id"]
            if not reused:
                version_row = conn.execute(
                    "SELECT COALESCE(MAX(preview_version), 0) + 1 AS version FROM ops_dispatches WHERE session_id = %s",
                    (session_id,),
                ).fetchone()
                version = int(version_row["version"])
                conn.execute(
                    "INSERT INTO ops_dispatches (id, session_id, owner_hash, preview_version, preview_digest, preview_json, items_json, status) "
                    "VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, 'pending')",
                    (
                        now_id, session_id, owner_hash, version, digest,
                        json.dumps(preview, ensure_ascii=False, allow_nan=False),
                        json.dumps(normalized, ensure_ascii=False, allow_nan=False),
                    ),
                )
                for position, item in enumerate(normalized):
                    conn.execute(
                        "INSERT INTO ops_dispatch_items (dispatch_id, item_key, position, title) VALUES (%s, %s, %s, %s)",
                        (now_id, item["item_key"], position, item["title"]),
                    )
                dispatch_id = now_id
                row = conn.execute("SELECT * FROM ops_dispatches WHERE id = %s", (dispatch_id,)).fetchone()
                rows = self._item_rows(conn, dispatch_id)
                view = _view(dict(row), rows)
        if not reused:
            management.audit(
                self.state, "dispatch_proposed", actor=actor, session_id=session_id, target_type="dispatch",
                target_id=dispatch_id,
                detail={
                    "preview_version": view["preview_version"], "digest": digest, "mode": mode,
                    "item_count": len(normalized), "refresh": bool(refresh), "superseded": superseded,
                    "previous_dispatch_id": previous_id,
                },
            )
        view["ok"] = True
        view["reused"] = reused
        view["superseded"] = superseded
        view["confirmation_required"] = True
        if reused:
            view["message"] = "This preview is already pending for confirmation; no new dispatch was created."
        else:
            view["message"] = (
                "Preview only: no project has been created or queued. Show this preview, its dispatch_id and "
                "preview_digest to the operator; they must confirm in a natural-language reply. Any change or "
                "refresh=true creates a new version that needs fresh confirmation."
            )
        return view

    def bind_latest_preview(self, session_id: str, assistant_message_id: Any, reply_text: str = "") -> dict[str, Any] | None:
        if not isinstance(session_id, str) or not SESSION_RE.fullmatch(session_id):
            return None
        message_id = _as_message_id(assistant_message_id)
        if message_id is None or not isinstance(reply_text, str):
            return None
        text = reply_text.strip()
        if not text:
            return None
        key = "ops-dispatch:" + session_id
        lower = text.lower()
        changed = False
        previous: int | None = None
        with self.state.db.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
            pending_row = conn.execute(
                "SELECT * FROM ops_dispatches WHERE session_id = %s AND status = 'pending' ORDER BY preview_version DESC LIMIT 1 FOR UPDATE",
                (session_id,),
            ).fetchone()
            if pending_row is None:
                return None
            pending = dict(pending_row)
            existing = pending.get("preview_message_id")
            if existing is not None and int(existing) != message_id:
                if not _mentions(text, pending, _WORKSPACE_MARKERS):
                    return None
                previous = int(existing)
            elif existing is None:
                others = re.findall(r"dsp_[a-f0-9]{16}", lower)
                if any(other != pending["id"] for other in others):
                    return None
                if not _mentions(text, pending, _WORKSPACE_MARKERS):
                    return None
            if existing is not None and int(existing) == message_id:
                rows = self._item_rows(conn, pending["id"])
                return _view(pending, rows)
            cursor = conn.execute(
                "UPDATE ops_dispatches SET preview_message_id = %s, updated_at = now() WHERE id = %s AND status = 'pending'",
                (message_id, pending["id"]),
            )
            changed = cursor.rowcount == 1
            if changed:
                row = conn.execute("SELECT * FROM ops_dispatches WHERE id = %s", (pending["id"],)).fetchone()
                pending = dict(row)
            rows = self._item_rows(conn, pending["id"])
            view = _view(pending, rows)
        if changed:
            management.audit(
                self.state, "dispatch_preview_presented", actor="ops-agent", session_id=session_id,
                target_type="dispatch", target_id=pending["id"],
                detail={"preview_message_id": message_id, "previous_preview_message_id": previous},
            )
        return view

    def reject(
        self,
        dispatch_id: str,
        *,
        session_id: str = "",
        owner: str = "",
        message_id: Any = None,
        reason: str = "",
        actor: str = "ops-agent",
        strict_owner: bool = False,
    ) -> dict[str, Any]:
        dispatch_id = _require_dispatch_id(dispatch_id)
        msg_id = _as_message_id(message_id)
        note = reason.strip()[:500] if isinstance(reason, str) else ""
        with self.state.db.connect() as conn:
            row = self._fetch_row(conn, dispatch_id)
            if row is None:
                raise DispatchNotFound()
            if session_id and row["session_id"] != session_id:
                raise DispatchNotFound()
            key = "ops-dispatch:" + row["session_id"]
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
            row = self._fetch_row(conn, dispatch_id)
            if row is None:
                raise DispatchNotFound()
            self._check_owner(row, owner, strict_owner)
            changed = False
            if row["status"] == "pending":
                cursor = conn.execute(
                    "UPDATE ops_dispatches SET status = 'rejected', updated_at = now() WHERE id = %s AND status = 'pending'",
                    (dispatch_id,),
                )
                changed = cursor.rowcount == 1
                row = self._fetch_row(conn, dispatch_id)
            elif row["status"] == "rejected":
                pass
            elif row["status"] == "confirmed":
                raise DispatchConflict("confirmed dispatch cannot be rejected")
            else:
                raise DispatchConflict("dispatch is not pending")
            items = self._item_rows(conn, dispatch_id)
            view = _view(row, items)
        if changed:
            management.audit(
                self.state, "dispatch_rejected", actor=actor, session_id=row["session_id"],
                target_type="dispatch", target_id=dispatch_id,
                detail={"reason": note, "message_id": msg_id},
            )
        return view

    def _queued_projects(self, conn: Any, project_ids: list[str]) -> list[str]:
        if not project_ids:
            return []
        marks = ",".join(["%s"] * len(project_ids))
        rows = conn.execute(
            f"SELECT id FROM projects WHERE id IN ({marks}) AND (queued_at IS NOT NULL OR status <> 'created')",
            tuple(project_ids),
        ).fetchall()
        found = {str(item["id"]) for item in rows}
        return [pid for pid in project_ids if pid in found]

    def _confirmation_result(self, conn: Any, row: dict[str, Any], *, duplicate: bool) -> dict[str, Any]:
        items = self._item_rows(conn, row["id"])
        view = _view(row, items)
        project_ids = [str(item["project_id"]) for item in items if item.get("project_id")]
        return {
            "ok": row.get("error") is None,
            "dispatch": view,
            "duplicate": duplicate,
            "projects": project_ids,
            "queued": self._queued_projects(conn, project_ids),
            "error": row.get("error"),
        }

    def confirm_message(
        self,
        session_id: str,
        dispatch_id: str,
        *,
        owner: str = "",
        message_id: Any = None,
        digest: str | None = None,
        preview_version: int | None = None,
        actor: str = "ops-agent",
    ) -> dict[str, Any]:
        session_id = _require_session(session_id)
        dispatch_id = _require_dispatch_id(dispatch_id)
        msg_id = _as_message_id(message_id)
        if digest is not None and not isinstance(digest, str):
            raise DispatchError("digest must be a string")
        if preview_version is not None and (isinstance(preview_version, bool) or not isinstance(preview_version, int)):
            raise DispatchError("preview_version must be an integer")
        key = "ops-dispatch:" + session_id
        try:
            with self.state.db.connect() as conn:
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
                row = conn.execute(
                    "SELECT * FROM ops_dispatches WHERE id = %s FOR UPDATE", (dispatch_id,)
                ).fetchone()
                if row is None:
                    raise DispatchNotFound()
                row = dict(row)
                if row["session_id"] != session_id:
                    raise DispatchNotFound()
                self._check_owner(row, owner, False)
                if row["status"] == "confirmed":
                    return self._confirmation_result(conn, row, duplicate=True)
                if row["status"] != "pending":
                    raise DispatchConflict("dispatch is not pending")
                if digest is not None and digest != row["preview_digest"]:
                    raise DispatchStale()
                if preview_version is not None and int(preview_version) != int(row["preview_version"]):
                    raise DispatchStale()
                if msg_id is not None:
                    other = conn.execute(
                        "SELECT id FROM ops_dispatches WHERE confirmation_message_id = %s", (msg_id,)
                    ).fetchone()
                    if other is not None and other["id"] != dispatch_id:
                        raise DispatchConflict("confirmation message was already used")
                updated = conn.execute(
                    "UPDATE ops_dispatches SET status = 'confirmed', confirmation_message_id = %s, "
                    "confirmed_at = now(), updated_at = now(), error = NULL "
                    "WHERE id = %s AND session_id = %s AND status = 'pending' "
                    "AND preview_digest = %s AND preview_version = %s "
                    "RETURNING *",
                    (msg_id, dispatch_id, session_id, row["preview_digest"], row["preview_version"]),
                ).fetchone()
                if updated is None:
                    current = self._fetch_row(conn, dispatch_id)
                    if current is not None and current["status"] == "confirmed":
                        return self._confirmation_result(conn, current, duplicate=True)
                    raise DispatchStale()
        except DispatchError:
            raise
        except Exception as exc:
            if exc.__class__.__name__ in {"UniqueViolation", "IntegrityError"}:
                with self.state.db.connect() as conn:
                    existing = None
                    if msg_id is not None:
                        existing = conn.execute(
                            "SELECT * FROM ops_dispatches WHERE confirmation_message_id = %s", (msg_id,)
                        ).fetchone()
                    if existing is not None and existing["status"] == "confirmed":
                        return self._confirmation_result(conn, dict(existing), duplicate=True)
                raise DispatchConflict("confirmation message was already used") from exc
            raise
        materialized = self._materialize(dispatch_id, actor=actor)
        materialized["duplicate"] = False
        return materialized

    def _ensure_item_project(self, dispatch_row: dict[str, Any], item: dict[str, Any], *, actor: str) -> str:
        dispatch_id = dispatch_row["id"]
        session_id = dispatch_row["session_id"]
        key = item["item_key"]
        with self.state.db.connect() as conn:
            item_row = conn.execute(
                "SELECT item_key, project_id FROM ops_dispatch_items WHERE dispatch_id = %s AND item_key = %s FOR UPDATE",
                (dispatch_id, key),
            ).fetchone()
            if item_row is None:
                conn.execute(
                    "INSERT INTO ops_dispatch_items (dispatch_id, item_key, position, title) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (dispatch_id, item_key) DO NOTHING",
                    (dispatch_id, key, int(item.get("position") or 0), item["title"]),
                )
                item_row = conn.execute(
                    "SELECT item_key, project_id FROM ops_dispatch_items WHERE dispatch_id = %s AND item_key = %s FOR UPDATE",
                    (dispatch_id, key),
                ).fetchone()
            current_pid = item_row.get("project_id") if item_row is not None else None
            if current_pid:
                existing = project_store.get_project_row(conn, current_pid)
                if existing is not None:
                    return current_pid
            project_id = project_store.create_project(
                conn,
                item["title"],
                item["origin"],
                item["goal"],
                item["category"],
                external_id=item.get("external_id") or None,
                platform=item.get("platform") or None,
                priority=int(item.get("priority") or 0),
            )
            tags = item.get("tags") or []
            if tags:
                conn.execute(
                    "UPDATE projects SET tags = %s::jsonb WHERE id = %s",
                    (json.dumps(tags, ensure_ascii=False), project_id),
                )
            conn.execute(
                "UPDATE ops_dispatch_items SET project_id = %s WHERE dispatch_id = %s AND item_key = %s",
                (project_id, dispatch_id, key),
            )
            conn.execute(
                "INSERT INTO session_projects (session_id, project_id, created_at) VALUES (%s, %s, now()) "
                "ON CONFLICT (session_id, project_id) DO NOTHING",
                (session_id, project_id),
            )
        return project_id

    def _enqueue_project(self, project_id: str) -> str | None:
        with self.state.db.connect() as conn:
            row = project_store.get_project_row(conn, project_id)
            if row is None:
                return f"project {project_id} is missing"
            should_start = row.get("status") in ("created", "stopped")
            if should_start:
                project_store.enqueue(conn, project_id)
        if not should_start:
            return None
        orchestrator = getattr(self.state, "orchestrator", None)
        if orchestrator is None:
            return f"orchestrator is not running; project {project_id} is queued only in the database"
        try:
            orchestrator.start_project_async(project_id)
        except Exception as exc:
            logger.exception("dispatch enqueue failed for %s", project_id)
            return f"project {project_id} is queued but could not start: {exc}"
        return None

    def _materialize(self, dispatch_id: str, *, actor: str) -> dict[str, Any]:
        with self.state.db.connect() as conn:
            row = self._fetch_row(conn, dispatch_id)
            if row is None:
                raise DispatchNotFound()
            preview = _loads(row.get("preview_json"), {}) or {}
            items = preview.get("items") if isinstance(preview, dict) else []
            if not isinstance(items, list):
                items = []
            if not items:
                fallback = _loads(row.get("items_json"), [])
                items = fallback if isinstance(fallback, list) else []
        mode = str(preview.get("mode") or DEFAULT_MODE)
        ordered_items = [item for item in items if isinstance(item, dict) and item.get("item_key")]
        projects: list[str] = []
        errors: list[str] = []
        seen: set[str] = set()
        for item in ordered_items:
            key = item["item_key"]
            try:
                project_id = self._ensure_item_project(row, item, actor=actor)
            except Exception as exc:
                logger.exception("dispatch item creation failed for %s/%s", dispatch_id, key)
                errors.append(f"{key}: {exc}")
                continue
            if project_id not in seen:
                seen.add(project_id)
                projects.append(project_id)
            if mode == "queue":
                problem = self._enqueue_project(project_id)
                if problem:
                    errors.append(f"{key}: {problem}")
        with self.state.db.connect() as conn:
            queued = self._queued_projects(conn, projects)
            error_text = "; ".join(errors) or None
            conn.execute(
                "UPDATE ops_dispatches SET error = %s, updated_at = now() WHERE id = %s",
                (error_text, dispatch_id),
            )
            row = self._fetch_row(conn, dispatch_id)
            if row is None:
                raise DispatchNotFound()
            item_rows = self._item_rows(conn, dispatch_id)
        view = _view(row, item_rows)
        management.audit(
            self.state, "dispatch_confirmed", actor=actor, session_id=row["session_id"],
            target_type="dispatch", target_id=dispatch_id,
            detail={"projects": projects, "queued": queued, "error": error_text, "mode": mode},
        )
        return {
            "ok": error_text is None,
            "dispatch": view,
            "duplicate": False,
            "projects": projects,
            "queued": queued,
            "error": error_text,
        }

    def recover(self) -> dict[str, Any]:
        with self.state.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM ops_dispatches WHERE status = 'confirmed' ORDER BY confirmed_at ASC NULLS FIRST, id ASC"
            ).fetchall()
        checked = 0
        created: list[str] = []
        enqueued: list[str] = []
        errors: list[str] = []
        for raw in rows:
            checked += 1
            row = dict(raw)
            dispatch_id = row["id"]
            preview = _loads(row.get("preview_json"), {}) or {}
            items = preview.get("items") if isinstance(preview, dict) else []
            if not isinstance(items, list) or not items:
                fallback = _loads(row.get("items_json"), [])
                items = fallback if isinstance(fallback, list) else []
            mode = str(preview.get("mode") or DEFAULT_MODE)
            with self.state.db.connect() as conn:
                known = {item["item_key"]: item for item in self._item_rows(conn, dispatch_id)}
            row_errors: list[str] = []
            row_enqueued: list[str] = []
            row_created: list[str] = []
            for position, item in enumerate(items):
                if not isinstance(item, dict) or not item.get("item_key"):
                    continue
                key = item["item_key"]
                existing_pid = (known.get(key) or {}).get("project_id")
                try:
                    project = None
                    if existing_pid:
                        with self.state.db.connect() as conn:
                            project = project_store.get_project_row(conn, existing_pid)
                    if project is None:
                        item_with_pos = dict(item)
                        item_with_pos["position"] = position
                        project_id = self._ensure_item_project(row, item_with_pos, actor="ops-recovery")
                        if project_id not in created and project_id not in row_created:
                            row_created.append(project_id)
                        with self.state.db.connect() as conn:
                            project = project_store.get_project_row(conn, project_id)
                    else:
                        project_id = existing_pid
                    if mode == "queue" and project is not None and project.get("status") == "created":
                        problem = self._enqueue_project(project_id)
                        if problem:
                            row_errors.append(f"{key}: {problem}")
                        elif project_id not in enqueued and project_id not in row_enqueued:
                            row_enqueued.append(project_id)
                except Exception as exc:
                    logger.exception("dispatch recovery failed for %s/%s", dispatch_id, key)
                    row_errors.append(f"{key}: {exc}")
            error_text = "; ".join(row_errors) or None
            previous_error = row.get("error")
            if row_created or row_enqueued or error_text != previous_error:
                with self.state.db.connect() as conn:
                    conn.execute(
                        "UPDATE ops_dispatches SET error = %s, updated_at = now() WHERE id = %s",
                        (error_text, dispatch_id),
                    )
                management.audit(
                    self.state, "dispatch_recovered", actor="ops-recovery", session_id=row["session_id"],
                    target_type="dispatch", target_id=dispatch_id,
                    detail={"projects_created": row_created, "enqueued": row_enqueued, "error": error_text},
                )
            created.extend(row_created)
            enqueued.extend(row_enqueued)
            errors.extend(row_errors)
        return {"ok": not errors, "checked": checked, "projects_created": created, "enqueued": enqueued, "errors": errors}


def _view(row: dict[str, Any], item_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    preview = _loads(row.get("preview_json"), {}) or {}
    if not isinstance(preview, dict):
        preview = {}
    source_items = preview.get("items")
    if not isinstance(source_items, list) or not source_items:
        source_items = _loads(row.get("items_json"), []) or []
    if not isinstance(source_items, list):
        source_items = []
    by_key: dict[str, dict[str, Any]] = {}
    for item in item_rows or []:
        if isinstance(item, dict) and item.get("item_key"):
            by_key[item["item_key"]] = item
    items: list[dict[str, Any]] = []
    labels: dict[str, str] = {}
    priority_by_key: dict[str, int] = {}
    fallback_position = 0
    for item in source_items:
        if not isinstance(item, dict):
            continue
        key = str(item.get("item_key") or "")
        if not key:
            continue
        stored = by_key.get(key) or {}
        position = stored.get("position")
        if position is None:
            position = fallback_position
        fallback_position += 1
        label = item_label(item)
        labels[key] = label
        priority_by_key[key] = int(item.get("priority") or 0)
        entry = dict(item)
        entry["position"] = int(position)
        entry["label"] = label
        entry["project_id"] = stored.get("project_id")
        items.append(entry)
    stored_keys = {str(item.get("item_key")) for item in items}
    for key, stored in by_key.items():
        if key not in stored_keys:
            entry = {"item_key": key, "title": stored.get("title") or key, "position": int(stored.get("position") or 0)}
            entry["label"] = item_label(entry)
            entry["project_id"] = stored.get("project_id")
            items.append(entry)
            labels.setdefault(key, entry["label"])
            priority_by_key.setdefault(key, 0)
    items.sort(key=lambda entry: (int(entry.get("position") or 0), str(entry.get("item_key") or "")))
    queue_order = preview.get("queue_order")
    if not isinstance(queue_order, list):
        queue_order = [item["item_key"] for item in items]
    queue: list[dict[str, Any]] = []
    for index, key in enumerate(queue_order):
        queue.append({
            "position": index + 1,
            "item_key": key,
            "label": labels.get(key, str(key)),
            "priority": priority_by_key.get(key, 0),
        })
    project_ids = [item["project_id"] for item in items if item.get("project_id")]
    mode = str(preview.get("mode") or DEFAULT_MODE)
    return {
        "id": row["id"],
        "dispatch_id": row["id"],
        "status": row["status"],
        "session_id": row["session_id"],
        "preview_version": int(row.get("preview_version") or 0),
        "preview_digest": row.get("preview_digest"),
        "digest": row.get("preview_digest"),
        "mode": mode,
        "items": items,
        "queue_order": list(queue_order),
        "queue": queue,
        "labels": labels,
        "project_ids": project_ids,
        "preview_message_id": row.get("preview_message_id"),
        "confirmation_message_id": row.get("confirmation_message_id"),
        "error": row.get("error"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "confirmed_at": row.get("confirmed_at"),
    }


def _not_confirmation() -> dict[str, Any]:
    return {"decision": "not_confirmation", "dispatch": None, "duplicate": False, "projects": [], "queued": []}


def prepare_confirmation(
    state,
    chat_text: Any,
    session_id: Any,
    owner: str = "",
    message_id: Any = None,
    last_assistant_message_id: Any = None,
) -> dict[str, Any]:
    if not isinstance(session_id, str) or not SESSION_RE.fullmatch(session_id):
        return _not_confirmation()
    decision = classify_confirmation(chat_text)
    if decision not in ("confirmed", "rejected"):
        return _not_confirmation()
    last_id = _as_message_id(last_assistant_message_id)
    msg_id = _as_message_id(message_id)
    service = DispatchService(state)
    pending = service._latest(session_id, status="pending")
    if pending is None:
        if decision != "confirmed":
            return _not_confirmation()
        latest = service._latest(session_id)
        if latest is None or latest.get("status") != "confirmed":
            return _not_confirmation()
        try:
            service._check_owner(latest, owner, False)
            view = service._load_view(latest["id"])
            with state.db.connect() as conn:
                project_ids = [str(item["project_id"]) for item in service._item_rows(conn, latest["id"]) if item.get("project_id")]
                queued = service._queued_projects(conn, project_ids)
        except DispatchError:
            return _not_confirmation()
        return {
            "decision": "confirmed",
            "duplicate": True,
            "dispatch": view,
            "projects": project_ids,
            "queued": queued,
            "error": latest.get("error"),
            "reply": "该分发已确认过，未重复创建项目。",
        }
    try:
        service._check_owner(pending, owner, False)
    except DispatchForbidden:
        return _not_confirmation()
    preview_message_id = pending.get("preview_message_id")
    if preview_message_id is not None:
        if last_id is None or int(preview_message_id) != last_id:
            return _not_confirmation()
    else:
        if last_id is None:
            return _not_confirmation()
        with state.db.connect() as conn:
            note = conn.execute(
                "SELECT role, content FROM messages WHERE id = %s AND session_id = %s",
                (last_id, session_id),
            ).fetchone()
        if note is None or note.get("role") != "assistant":
            return _not_confirmation()
        content = str(note.get("content") or "")
        if not _quotes_exact_preview(content, pending):
            return _not_confirmation()
    if decision == "rejected":
        try:
            view = service.reject(
                pending["id"], session_id=session_id, owner=owner, message_id=msg_id,
                reason=str(chat_text)[:500], actor="ops-agent",
            )
        except (DispatchConflict, DispatchNotFound):
            return _not_confirmation()
        return {
            "decision": "rejected",
            "dispatch": view,
            "duplicate": False,
            "projects": [],
            "queued": [],
            "error": None,
            "reply": "已取消本次分发预览，不会创建项目。",
        }
    try:
        result = service.confirm_message(
            session_id, pending["id"], owner=owner, message_id=msg_id,
            digest=pending.get("preview_digest"), preview_version=int(pending.get("preview_version") or 0),
            actor="ops-agent",
        )
    except (DispatchError, ManagementError):
        return _not_confirmation()
    projects = list(result.get("projects") or [])
    queued = list(result.get("queued") or [])
    error = result.get("error")
    if result.get("duplicate"):
        reply = "该分发已确认过，未重复创建项目。"
    elif error:
        reply = f"已确认分发：创建 {len(projects)} 个项目（{', '.join(projects) or '无'}），入队 {len(queued)} 个。部分步骤未完成。"
    else:
        reply = f"已确认分发：创建 {len(projects)} 个项目（{', '.join(projects) or '无'}），入队 {len(queued)} 个。"
    result["decision"] = "confirmed"
    result["reply"] = reply
    return result


def execute_dispatch_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    state,
    session_id: str = "",
    owner: str = "",
    last_assistant_message_id: int | None = None,
) -> dict[str, Any] | None:
    del last_assistant_message_id
    if name != "propose_project_dispatch":
        return None
    args = arguments if arguments is not None else {}
    if not isinstance(args, dict):
        raise DispatchError("arguments must be an object")
    unknown = sorted(set(args) - {"items", "mode", "refresh"})
    if unknown:
        raise DispatchError("unexpected argument(s): " + ", ".join(unknown))
    if "items" not in args:
        raise DispatchError("items is required")
    mode = args.get("mode", DEFAULT_MODE)
    refresh = args.get("refresh", False)
    if not isinstance(refresh, bool):
        raise DispatchError("refresh must be a boolean")
    try:
        return DispatchService(state).propose(session_id, owner, args["items"], mode=mode, refresh=refresh)
    except ManagementError as exc:
        raise DispatchError(str(exc), getattr(exc, "status_code", 400)) from exc


def dispatch_tool_definitions() -> list[dict[str, Any]]:
    item_properties: dict[str, Any] = {
        "item_key": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"},
        "temp_id": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"},
        "title": {"type": "string", "minLength": 1, "maxLength": 200},
        "goal": {"type": "string", "minLength": 1, "maxLength": 8000},
        "category": {"type": "string", "enum": list(CATEGORIES)},
        "platform": {"type": "string", "pattern": r"^[a-z0-9][a-z0-9_-]{0,31}$"},
        "external_id": {"type": "string", "maxLength": 240},
        "origin": {"type": "string", "maxLength": 2000},
        "priority": {"type": "integer", "minimum": management.PRIORITY_MIN, "maximum": management.PRIORITY_MAX},
        "tags": {"type": "array", "items": {"type": "string", "maxLength": management.MAX_TAG_LENGTH}, "maxItems": management.MAX_TAG_COUNT},
        "skill_id": {"type": "string", "pattern": r"^[a-z0-9][a-z0-9_-]{1,47}$"},
        "config": {"type": "object"},
    }
    return [{
        "name": "propose_project_dispatch",
        "description": (
            "Propose a preview of normal projects to be created from the operator's explicit request. "
            "This only stores a pending preview: it never creates projects or queue entries by itself, and "
            "the assistant cannot confirm it. Show the returned items, dispatch_id and preview_digest to the "
            "operator and ask them to confirm or cancel in their next natural-language reply. The operator's "
            "confirmation is handled by the application; if items, order, skills or mode change, call again "
            "(use refresh=true when the content is unchanged) to create a new preview version that needs a "
            "fresh confirmation."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_ITEMS,
                    "items": {
                        "type": "object",
                        "properties": item_properties,
                        "required": ["title", "goal"],
                        "additionalProperties": False,
                    },
                },
                "mode": {"type": "string", "enum": ["queue", "draft"], "description": "queue creates and enqueues after confirmation; draft only creates projects."},
                "refresh": {"type": "boolean", "description": "Force a new preview version even if the content is unchanged."},
            },
            "required": ["items"],
            "additionalProperties": False,
        },
    }]


__all__ = [
    "DispatchConflict", "DispatchError", "DispatchForbidden", "DispatchNotFound", "DispatchStale",
    "DispatchService", "build_preview", "canonical_digest", "classify_confirmation",
    "dispatch_tool_definitions", "execute_dispatch_tool", "item_label", "prepare_confirmation",
    "validate_items", "WORKSPACE_COOKIE",
]
