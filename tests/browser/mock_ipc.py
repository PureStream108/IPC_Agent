"""Local stand-in for the IPC browser bridge used by the real-Edge E2E test."""

from __future__ import annotations

import json
import secrets
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

EDGE_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>IPC Edge Test Page</title>
<style>body{font:16px system-ui;margin:24px;max-width:820px}label{display:block;margin:10px 0}input,select,textarea,button{font:inherit;padding:6px;margin-top:4px}table{border-collapse:collapse}td,th{border:1px solid #cbd5e1;padding:6px 12px}</style></head>
<body>
<h1>IPC Edge Test Page</h1>
<p id="intro">Visible evidence for the Edge bridge.</p>
<table><thead><tr><th>Name</th><th>Value</th></tr></thead>
<tbody><tr><td>Plan</td><td>Bridge</td></tr><tr><td>State</td><td>Active</td></tr></tbody></table>
<label>Name <input id="name" name="fullname" placeholder="Your name" autocomplete="name"></label>
<label>Email <input id="email" name="email" type="email" autocomplete="email"></label>
<label>Password <input id="password" name="password" type="password" autocomplete="current-password"></label>
<label>Card number <input id="card" name="card" autocomplete="cc-number"></label>
<label>Colour <select id="color" name="color"><option value="">Choose</option><option value="red">Red</option><option value="blue">Blue</option></select></label>
<label>Notes <textarea id="notes" name="notes" placeholder="Notes"></textarea></label>
<button id="increment" type="button">Increment</button> <span id="count">0</span>
<button id="pay" type="button">Pay now</button>
<a id="jump" href="#bottom">Jump to bottom</a>
<div style="height:1800px"></div>
<p id="bottom">Bottom marker</p>
<script>
window.__events=[];
document.getElementById('increment').addEventListener('click', function(){ window.__events.push('increment'); document.getElementById('count').textContent=String(Number(document.getElementById('count').textContent)+1); });
document.getElementById('pay').addEventListener('click', function(){ window.__events.push('pay'); });
['name','email','password','card','color','notes'].forEach(function(id){ var el=document.getElementById(id); el.addEventListener('input', function(){ window.__events.push('input:'+id); }); });
</script>
</body></html>"""

CROSS_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Other origin</title></head><body><h1>Other origin</h1></body></html>"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class MockState:
    def __init__(self) -> None:
        self.rng = threading.RLock()
        self.cond = threading.Condition(self.rng)
        self.code = "ABCD234567"
        self.token = None
        self.connection = None
        self.tabs: dict[int, dict] = {}
        self.queue: list[dict] = []
        self.commands: dict[str, dict] = {}
        self.leases: dict[str, str] = {}
        self.results: dict[str, dict] = {}
        self.events: list[dict] = []
        self.heartbeats = 0
        self.counter = 0
        self.session = "sess_edge_e2e"
        self.origin = "http://127.0.0.1:8000"

    def event(self, name: str, **data) -> None:
        self.events.append({"at": now_iso(), "event": name, **data})

    def claim(self, body: dict) -> dict:
        with self.rng:
            code = str(body.get("code", "")).strip().upper()
            if code != self.code or not code:
                raise ApiError(403, "invalid_code", "The pairing code is invalid or has expired.")
            self.code = ""
            self.token = "ipcb_" + secrets.token_urlsafe(32)
            self.connection = {
                "id": "conn_edge_e2e",
                "session_id": self.session,
                "label": str(body.get("label") or "Edge")[:40],
                "status": "active",
                "created_at": now_iso(),
                "last_seen_at": now_iso(),
                "paused_at": None,
                "disconnected_at": None,
                "revoked_at": None,
            }
            self.tabs.clear()
            self.queue.clear()
            self.event("pair_claim")
            return {
                "token": self.token,
                "connection_id": self.connection["id"],
                "session_id": self.session,
                "status": "active",
                "label": self.connection["label"],
                "created_at": self.connection["created_at"],
            }

    def _require_token(self, token: str | None) -> None:
        with self.rng:
            if not self.token or not token or not secrets.compare_digest(token, self.token):
                raise ApiError(401, "invalid_token", "The browser extension is not paired. Pair it from the IPC browser panel.")
            if self.connection and self.connection["status"] == "revoked":
                raise ApiError(401, "revoked", "Browser access was revoked in IPC. Pair the extension again.")

    def _touch(self) -> None:
        if self.connection:
            self.connection["last_seen_at"] = now_iso()

    def _state(self) -> dict:
        conn = None
        if self.connection:
            conn = dict(self.connection)
            conn["online"] = conn["status"] not in ("revoked",)
        tabs = []
        for tab in sorted(self.tabs.values(), key=lambda item: item["tab_id"]):
            item = dict(tab)
            item["refs_valid"] = bool(item.pop("_refs_valid", False))
            item["ref_count"] = int(item.pop("_ref_count", 0))
            tabs.append(item)
        return {
            "session_id": self.session,
            "connection": conn,
            "tabs": tabs,
            "online": bool(conn and conn["online"]),
            "server_time": now_iso(),
        }

    def get_state(self, token: str | None) -> dict:
        with self.rng:
            self._require_token(token)
            self._touch()
            return self._state()

    def heartbeat(self, token: str | None) -> dict:
        with self.rng:
            self._require_token(token)
            self._touch()
            self.heartbeats += 1
            return self._state()

    def authorize_tab(self, token: str | None, body: dict) -> dict:
        with self.rng:
            self._require_token(token)
            try:
                tab_id = int(body.get("tab_id"))
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_request", "tab_id is required.")
            origin = str(body.get("origin") or "")
            path = str(body.get("path") or body.get("url_path") or "/")
            if not origin.startswith(("http://", "https://")) or not path.startswith("/"):
                raise ApiError(400, "invalid_request", "The tab origin or path is invalid.")
            if self.connection["status"] == "disconnected":
                self.connection["status"] = "active"
                self.connection["disconnected_at"] = None
            self.tabs[tab_id] = {
                "tab_id": tab_id,
                "origin": origin,
                "url_path": path[:500],
                "title": str(body.get("title") or "")[:300],
                "authorized_at": now_iso(),
                "last_seen_at": now_iso(),
                "_refs_valid": False,
                "_ref_count": 0,
            }
            self.event("tab_authorized", tab_id=tab_id, origin=origin, path=path)
            return self._state()

    def revoke_tab(self, token: str | None, body: dict) -> dict:
        with self.rng:
            self._require_token(token)
            try:
                tab_id = int(body.get("tab_id"))
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_request", "tab_id is required.")
            existed = self.tabs.pop(tab_id, None)
            reason = str(body.get("reason") or "revoked")
            self.event("tab_revoked", tab_id=tab_id, reason=reason, existed=bool(existed))
            return self._state()

    def disconnect(self, token: str | None) -> dict:
        with self.rng:
            self._require_token(token)
            if self.connection and self.connection["status"] != "revoked":
                self.connection["status"] = "disconnected"
                self.connection["disconnected_at"] = now_iso()
                self.tabs.clear()
                for command in self.queue:
                    command["status"] = "cancelled"
                self.queue.clear()
                self.event("disconnect")
            return self._state()

    def poll(self, token: str | None, wait: float) -> dict:
        deadline = time.monotonic() + max(0.0, min(wait, 15.0))
        with self.cond:
            self._require_token(token)
            self._touch()
            while True:
                self._require_token(token)
                status = self.connection["status"]
                if status == "active" and self.queue:
                    command = self.queue.pop(0)
                    command["status"] = "leased"
                    lease = "lse_" + secrets.token_hex(16)
                    self.leases[command["id"]] = lease
                    command["lease_token"] = lease
                    self.event("command_leased", command_id=command["id"], kind=command["kind"])
                    state = self._state()
                    state["status"] = status
                    state["command"] = {key: command[key] for key in ("id", "kind", "tab_id", "payload", "lease_token", "created_at", "expires_at")}
                    return state
                if status != "active" or time.monotonic() >= deadline:
                    state = self._state()
                    state["status"] = status
                    state["command"] = None
                    return state
                self.cond.wait(timeout=min(0.2, max(0.01, deadline - time.monotonic())))

    def report(self, token: str | None, command_id: str, body: dict) -> dict:
        with self.rng:
            self._require_token(token)
            command = self.commands.get(command_id)
            if command is None or command.get("status") != "leased":
                raise ApiError(409, "not_leased", "The command is not leased to this extension.")
            lease = str(body.get("lease_token") or "")
            expected = self.leases.get(command_id, "")
            if not expected or not secrets.compare_digest(lease, expected):
                raise ApiError(400, "invalid_lease", "The command lease is invalid or expired.")
            if command_id in self.results:
                raise ApiError(409, "already_reported", "The command result was already recorded.")
            body = body if isinstance(body, dict) else {}
            result = body.get("result") if body.get("ok") is True else None
            outcome = {
                "id": command_id,
                "kind": command["kind"],
                "tab_id": command["tab_id"],
                "ok": body.get("ok") is True,
                "result": result,
                "error_code": body.get("error_code"),
                "error": body.get("error"),
                "received_at": now_iso(),
            }
            self.results[command_id] = outcome
            self.event("command_result", command_id=command_id, ok=outcome["ok"], error_code=outcome["error_code"])
            return {"ok": True}

    def set_control(self, body: dict) -> dict:
        with self.cond:
            if not self.connection:
                raise ApiError(409, "no_connection", "No extension is paired.")
            action = body.get("action")
            if action == "pause":
                self.connection["status"] = "paused"
                self.connection["paused_at"] = now_iso()
            elif action == "resume":
                self.connection["status"] = "active"
                self.connection["paused_at"] = None
            elif action == "revoke":
                self.connection["status"] = "revoked"
                self.connection["revoked_at"] = now_iso()
                for command in self.queue:
                    command["status"] = "cancelled"
                self.queue.clear()
            elif action == "newcode":
                self.code = str(body.get("code") or "WXYZ345678").strip().upper()
            elif action == "clear_events":
                self.events.clear()
            else:
                raise ApiError(400, "invalid_request", "Unknown control action.")
            self.event("control_" + str(action))
            self.cond.notify_all()
            return self._state()

    def queue_command(self, body: dict) -> dict:
        with self.cond:
            if not self.connection or self.connection["status"] == "revoked":
                raise ApiError(409, "no_connection", "No live extension connection.")
            kind = body.get("kind")
            if kind not in ("read", "screenshot", "scroll", "click", "fill"):
                raise ApiError(400, "invalid_request", "Unsupported kind.")
            self.counter += 1
            command_id = "cmd_%04d" % self.counter
            command = {
                "id": command_id,
                "kind": kind,
                "tab_id": int(body.get("tab_id") or 0),
                "payload": body.get("payload") if isinstance(body.get("payload"), dict) else {},
                "status": "pending",
                "created_at": now_iso(),
                "expires_at": now_iso(),
            }
            self.commands[command_id] = command
            self.queue.append(command)
            self.event("command_queued", command_id=command_id, kind=kind)
            self.cond.notify_all()
            return {"id": command_id}

    def wait_result(self, command_id: str, timeout: float = 15.0) -> dict | None:
        deadline = time.monotonic() + timeout
        with self.rng:
            while command_id not in self.results:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.rng.wait if False else None
                self.cond.wait(timeout=min(0.15, remaining))
            return self.results[command_id]

    def summary(self) -> dict:
        with self.rng:
            return {
                "paired": bool(self.token),
                "token_length": len(self.token or ""),
                "token_prefix": (self.token or "")[:5],
                "status": self.connection["status"] if self.connection else None,
                "tabs": sorted(self.tabs.keys()),
                "pending": len(self.queue),
                "results": list(self.results.values()),
                "events": list(self.events),
                "heartbeats": self.heartbeats,
            }


def make_handler():
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        @property
        def mock(self) -> MockState | None:
            return getattr(self.server, "mock", None)

        def log_message(self, fmt, *args):  # no token or body logging
            return

        def _send(self, status: int, payload: object) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-IPC-Browser-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()
            self.wfile.write(data)

        def _html(self, html: str) -> None:
            data = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length < 0 or length > 6 * 1024 * 1024:
                raise ApiError(413, "too_large", "The request body is too large.")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ApiError(400, "invalid_json", "The request body must be JSON.")
            if not isinstance(body, dict):
                raise ApiError(400, "invalid_json", "The request body must be a JSON object.")
            return body

        def _token(self) -> str | None:
            return self.headers.get("X-IPC-Browser-Token")

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            mock = self.mock
            if mock is None:
                if method == "GET" and path in ("/other", "/"):
                    self._html(CROSS_PAGE)
                    return
                self._send(404, {"detail": {"code": "not_found", "message": "Not found."}})
                return
            if method == "GET" and path in ("/", "/testpage"):
                self._html(EDGE_PAGE)
                return
            if method == "GET" and path == "/api/ops/browser/state":
                self._send(200, mock.get_state(self._token()))
                return
            if method == "GET" and path == "/api/ops/browser/commands":
                query = parse_qs(parsed.query)
                raw_wait = (query.get("wait") or ["0"])[0]
                try:
                    wait = float(raw_wait)
                except ValueError:
                    wait = 0.0
                self._send(200, mock.poll(self._token(), wait))
                return
            if method == "POST":
                if path == "/api/ops/browser/pair/claim":
                    self._send(200, mock.claim(self._body()))
                    return
                if path == "/api/ops/browser/heartbeat":
                    self._send(200, mock.heartbeat(self._token()))
                    return
                if path == "/api/ops/browser/tabs/authorize":
                    self._send(200, mock.authorize_tab(self._token(), self._body()))
                    return
                if path == "/api/ops/browser/tabs/revoke":
                    self._send(200, mock.revoke_tab(self._token(), self._body()))
                    return
                if path == "/api/ops/browser/disconnect":
                    self._send(200, mock.disconnect(self._token()))
                    return
                if path.startswith("/api/ops/browser/commands/") and path.endswith("/result"):
                    command_id = path[len("/api/ops/browser/commands/"):-len("/result")]
                    self._send(200, mock.report(self._token(), command_id, self._body()))
                    return
                if path == "/__mock/queue":
                    self._send(200, mock.queue_command(self._body()))
                    return
                if path == "/__mock/control":
                    self._send(200, mock.set_control(self._body()))
                    return
            if method == "GET" and path == "/__mock/state":
                self._send(200, mock.summary())
                return
            self._send(404, {"detail": {"code": "not_found", "message": "Not found."}})

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-IPC-Browser-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            try:
                self._dispatch("GET")
            except ApiError as error:
                self._send(error.status, {"detail": {"code": error.code, "message": error.message}})
            except (BrokenPipeError, ConnectionResetError):
                return

        def do_POST(self):
            try:
                self._dispatch("POST")
            except ApiError as error:
                self._send(error.status, {"detail": {"code": error.code, "message": error.message}})
            except (BrokenPipeError, ConnectionResetError):
                return

    return Handler


def start_servers(ipc_port: int = 8000, cross_port: int = 8001) -> tuple[MockState, ThreadingHTTPServer, ThreadingHTTPServer]:
    state = MockState()
    handler = make_handler()
    ipc = ThreadingHTTPServer(("127.0.0.1", ipc_port), handler)
    ipc.daemon_threads = True
    ipc.mock = state
    cross = ThreadingHTTPServer(("127.0.0.1", cross_port), handler)
    cross.daemon_threads = True
    cross.mock = None
    threading.Thread(target=ipc.serve_forever, name="mock-ipc", daemon=True).start()
    threading.Thread(target=cross.serve_forever, name="mock-cross", daemon=True).start()
    return state, ipc, cross