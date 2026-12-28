"""Real Edge MV3 extension E2E against the local IPC mock."""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sys
import time
import traceback
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
EXTENSION = ROOT / "extension" / "edge"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
IPC = "http://127.0.0.1:8000"
CROSS = "http://127.0.0.1:8001"
EVIDENCE = HERE / "evidence"
TMP = HERE / ".tmp"

sys.path.insert(0, str(HERE))
from mock_ipc import start_servers  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(url: str, method: str = "GET", body: dict | None = None, timeout: float = 15.0):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    with OPENER.open(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def mock_summary() -> dict:
    return http_json(IPC + "/__mock/state")


def mock_control(action: str, **extra) -> dict:
    return http_json(IPC + "/__mock/control", "POST", {"action": action, **extra})


def wait_summary(predicate, description: str, timeout: float = 12.0) -> dict:
    deadline = time.monotonic() + timeout
    summary = None
    while time.monotonic() < deadline:
        summary = mock_summary()
        if predicate(summary):
            return summary
        time.sleep(0.08)
    raise AssertionError("Timed out waiting for %s; status=%s tabs=%s pending=%s" % (
        description, (summary or {}).get("status"), (summary or {}).get("tabs"), (summary or {}).get("pending")))


def make_evaluator(context, page):
    session = context.new_cdp_session(page)

    def evaluate(expression: str, await_promise: bool = False):
        response = session.send("Runtime.evaluate", {
            "expression": expression, "returnByValue": True, "awaitPromise": await_promise, "userGesture": True,
        })
        if response.get("exceptionDetails"):
            raise AssertionError("page evaluation failed: %s" % response["exceptionDetails"].get("text"))
        return (response.get("result") or {}).get("value")

    return evaluate


def wait_true(evaluate, expression: str, description: str, timeout: float = 8.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = evaluate(expression)
            if last:
                return last
        except Exception as error:
            last = error
        time.sleep(0.12)
    raise AssertionError("Timed out waiting for %s (last=%r)" % (description, last))


class Recorder:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def check(self, name: str, fn):
        started = time.perf_counter()
        try:
            detail = fn()
        except Exception as error:
            self.rows.append({"name": name, "ok": False, "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                              "detail": "%s: %s" % (type(error).__name__, error)})
            raise
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        self.rows.append({"name": name, "ok": True, "duration_ms": elapsed, "detail": detail})
        print("PASS %-42s %7.1f ms %s" % (name, elapsed, detail if isinstance(detail, str) else ""))
        return detail


def find_control(page_view: dict, token: str) -> dict:
    for control in page_view["controls"]:
        if token in (control.get("ident") or "").lower().split():
            return control
    raise AssertionError("Control %r missing: %r" % (token, [(c.get("name"), c.get("ident")) for c in page_view["controls"]]))


def read_page(state, tab_id: int) -> dict:
    queued = http_json(IPC + "/__mock/queue", "POST", {"kind": "read", "tab_id": tab_id,
                                                        "payload": {"max_chars": 6000, "include_tables": True}})
    outcome = state.wait_result(queued["id"], 12.0)
    if outcome is None:
        raise AssertionError("read command timed out")
    if not outcome["ok"]:
        raise AssertionError("read failed: %s" % outcome)
    return outcome["result"]


def command(state, tab_id: int, kind: str, payload: dict, timeout: float = 12.0) -> dict:
    queued = http_json(IPC + "/__mock/queue", "POST", {"kind": kind, "tab_id": tab_id, "payload": payload})
    outcome = state.wait_result(queued["id"], timeout)
    if outcome is None:
        raise AssertionError("%s command timed out" % kind)
    return outcome


def action_payload(ref: str, snapshot_id: str, value: str | None = None) -> dict:
    payload = {"ref": ref, "snapshot_id": snapshot_id}
    if value is not None:
        payload["value"] = value
    return payload


def write_report(ok: bool, recorder: Recorder, started: float, extra: dict) -> None:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    report = {
        "ok": ok,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "duration_ms": round((time.monotonic() - started) * 1000, 1),
        "edge_executable": str(EDGE),
        **extra,
        "checks": recorder.rows,
    }
    (EVIDENCE / "edge-e2e-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    started = time.monotonic()
    recorder = Recorder()
    extra: dict = {}
    shutil.rmtree(TMP, ignore_errors=True)
    TMP.mkdir(parents=True, exist_ok=True)
    edge_tmp = TMP / "tmp"
    profile = TMP / "profile"
    edge_tmp.mkdir(parents=True, exist_ok=True)
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    state, ipc, cross = start_servers(8000, 8001)
    ok = False
    context = None
    try:
        with sync_playwright() as playwright:
            environment = dict(os.environ)
            environment["TEMP"] = str(edge_tmp)
            environment["TMP"] = str(edge_tmp)
            context = playwright.chromium.launch_persistent_context(
                str(profile), headless=False, executable_path=str(EDGE),
                args=[
                    "--disable-extensions-except=" + str(EXTENSION),
                    "--load-extension=" + str(EXTENSION),
                    "--no-first-run", "--no-default-browser-check", "--disable-sync",
                    "--disable-features=msEdgeFirstRunExperience,msEdgeSidebarV2", "--enable-unsafe-extension-debugging",
                    "--window-size=1280,900",
                ],
                env=environment,
            )
            service_worker = None
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and service_worker is None:
                workers = context.service_workers
                if workers:
                    service_worker = workers[0]
                    break
                time.sleep(0.2)
            if service_worker is None:
                service_worker = context.wait_for_event("serviceworker", timeout=8000)
            extension_id = urlsplit(service_worker.url).netloc
            extra["extension_id"] = extension_id
            extra["service_worker"] = service_worker.url
            page = context.new_page()
            page.goto(IPC + "/testpage", wait_until="load")
            user_agent = page.evaluate("navigator.userAgent")
            version_match = re.search(r"Edg/([0-9.]+)", user_agent or "")
            browser_version = ""
            try:
                browser_version = context.browser.version if context.browser else ""
            except Exception:
                browser_version = ""
            extra["user_agent"] = user_agent
            extra["ua_version"] = version_match.group(1) if version_match else ""
            extra["edge_version"] = browser_version or extra["ua_version"]

            def extension_loaded():
                if not extension_id:
                    raise AssertionError("extension service worker has no id")
                if not service_worker.url.endswith("/background.js"):
                    raise AssertionError("unexpected service worker " + service_worker.url)
                return "extension_id=%s edge=%s" % (extension_id, extra["edge_version"])
            recorder.check("extension_loaded_in_edge", extension_loaded)

            popup = context.new_page()
            popup.goto("chrome-extension://%s/popup.html" % extension_id, wait_until="load")
            popup_eval = make_evaluator(context, popup)
            wait_true(popup_eval, "!!document.getElementById('pairForm') && !document.getElementById('pairForm').hidden", "pair form visible")

            def pair_via_popup():
                wait_true(popup_eval, "document.getElementById('originInput').value.length > 0", "default origin")
                default_origin = popup_eval("document.getElementById('originInput').value")
                if default_origin != IPC:
                    raise AssertionError("default origin was %r" % default_origin)
                popup.fill("#codeInput", "ABCD234567")
                popup.locator("#pairButton").click()
                summary = wait_summary(lambda s: s["paired"] and s["status"] == "active", "pairing", 10.0)
                if summary["token_length"] < 40:
                    raise AssertionError("token too short: %s" % summary["token_length"])
                wait_true(popup_eval, "document.getElementById('statusPill').textContent === 'Active'", "popup Active")
                wait_true(popup_eval, "!document.getElementById('connectedSection').hidden", "connected section visible")
                return "token_length=%s prefix=%s" % (summary["token_length"], summary["token_prefix"])
            recorder.check("popup_pair_with_code", pair_via_popup)

            def prepare_authorize():
                page.bring_to_front()
                page.wait_for_timeout(300)
                popup_eval("refresh()", await_promise=True)
                wait_true(popup_eval,
                          "document.getElementById('authorizeButton').textContent === 'Authorize current tab' && !document.getElementById('authorizeButton').disabled",
                          "authorize button ready")

            def authorize_current_tab():
                prepare_authorize()
                popup_eval("document.getElementById('authorizeButton').click()")
                summary = wait_summary(lambda s: s["status"] == "active" and len(s["tabs"]) == 1, "tab authorization", 10.0)
                extra["tab_id"] = summary["tabs"][0]
                events = [e for e in summary["events"] if e["event"] == "tab_authorized"]
                if not events or events[-1]["origin"] != IPC:
                    raise AssertionError("tab authorization not recorded")
                return "tab_id=%s origin=%s" % (summary["tabs"][0], IPC)
            recorder.check("popup_authorize_active_tab", authorize_current_tab)
            tab_id = int(extra["tab_id"])

            browser_cdp = context.browser.new_browser_cdp_session()

            def trigger_extension_action():
                infos = browser_cdp.send("Target.getTargets", {"filter": [{"type": "tab"}]}).get("targetInfos", [])
                extra["tab_targets"] = [(i.get("targetId"), i.get("title"), i.get("url")) for i in infos]
                targets = [info for info in infos if info.get("url", "").startswith(IPC + "/testpage") or info.get("title") == "IPC Edge Test Page"]
                if not targets:
                    raise AssertionError("test page tab target not found: %r" % extra["tab_targets"])
                browser_cdp.send("Extensions.triggerAction", {"id": extension_id, "targetId": targets[0]["targetId"]})
                time.sleep(1.0)
                return "real action invoked on test page tab target %s" % targets[0]["targetId"]
            recorder.check("invoke_extension_action", trigger_extension_action)

            def popup_active_ui():
                popup.bring_to_front()
                popup_eval("refresh()", await_promise=True)
                wait_true(popup_eval, "document.getElementById('statusPill').textContent === 'Active'", "popup Active")
                wait_true(popup_eval, "document.querySelectorAll('#tabList li').length === 1", "popup tab list")
                popup.screenshot(path=str(EVIDENCE / "edge-popup-active.png"))
                page.bring_to_front()
                return "popup lists 1 authorized tab; status Active"
            recorder.check("popup_shows_connection_and_tab", popup_active_ui)

            def first_read():
                view = read_page(state, tab_id)
                text = view["text"]
                if "Visible evidence for the Edge bridge." not in text:
                    raise AssertionError("visible text missing: %r" % text[:200])
                if "Bottom marker" not in text:
                    raise AssertionError("lower page text missing")
                table_rows = [[str(cell) for cell in row] for table in view["tables"] for row in table["rows"]]
                if ["Plan", "Bridge"] not in table_rows or ["State", "Active"] not in table_rows:
                    raise AssertionError("table rows missing: %r" % table_rows)
                if not view["snapshot_id"] or len(view["controls"]) < 8:
                    raise AssertionError("snapshot/refs incomplete")
                return "snapshot=%s controls=%d tables=%d" % (view["snapshot_id"], len(view["controls"]), len(view["tables"]))
            recorder.check("read_visible_text_tables_controls", first_read)

            def fill_name():
                view = read_page(state, tab_id)
                control = find_control(view, "fullname")
                outcome = command(state, tab_id, "fill", action_payload(control["ref"], view["snapshot_id"], "Ada Lovelace"))
                if not outcome["ok"]:
                    raise AssertionError("fill name failed: %s" % outcome)
                value = page.input_value("#name")
                if value != "Ada Lovelace":
                    raise AssertionError("input value was %r" % value)
                return "ref=%s value=%r" % (control["ref"], value)
            recorder.check("fill_text_input", fill_name)

            def fill_select():
                view = read_page(state, tab_id)
                control = find_control(view, "color")
                outcome = command(state, tab_id, "fill", action_payload(control["ref"], view["snapshot_id"], "Blue"))
                if not outcome["ok"]:
                    raise AssertionError("fill select failed: %s" % outcome)
                value = page.input_value("#color")
                if value != "blue":
                    raise AssertionError("select value was %r" % value)
                return "ref=%s value=%r" % (control["ref"], value)
            recorder.check("fill_select_option", fill_select)

            def fill_textarea():
                view = read_page(state, tab_id)
                control = find_control(view, "notes")
                outcome = command(state, tab_id, "fill", action_payload(control["ref"], view["snapshot_id"], "Edge bridge note"))
                if not outcome["ok"]:
                    raise AssertionError("fill textarea failed: %s" % outcome)
                value = page.input_value("#notes")
                if value != "Edge bridge note":
                    raise AssertionError("textarea value was %r" % value)
                return "ref=%s value=%r" % (control["ref"], value)
            recorder.check("fill_textarea", fill_textarea)

            def click_increment():
                view = read_page(state, tab_id)
                control = find_control(view, "increment")
                payload = action_payload(control["ref"], view["snapshot_id"])
                outcome = command(state, tab_id, "click", payload)
                if not outcome["ok"]:
                    raise AssertionError("click failed: %s" % outcome)
                if page.text_content("#count").strip() != "1":
                    raise AssertionError("click did not fire page handler")
                extra["stale_payload"] = payload
                return "ref=%s count=1" % control["ref"]
            recorder.check("click_button_runs_page_handler", click_increment)

            def stale_ref_rejected():
                outcome = command(state, tab_id, "click", extra["stale_payload"])
                if outcome["ok"] or outcome.get("error_code") != "stale_ref":
                    raise AssertionError("expected stale_ref, got %s" % outcome)
                if page.text_content("#count").strip() != "1":
                    raise AssertionError("stale click changed the page")
                return "error_code=stale_ref"
            recorder.check("stale_ref_rejected", stale_ref_rejected)

            def password_field_rejected():
                view = read_page(state, tab_id)
                control = find_control(view, "password")
                outcome = command(state, tab_id, "fill", action_payload(control["ref"], view["snapshot_id"], "hunter2"))
                if outcome["ok"] or outcome.get("error_code") != "sensitive_field":
                    raise AssertionError("expected sensitive_field, got %s" % outcome)
                if page.input_value("#password") != "":
                    raise AssertionError("password field was modified")
                return "error_code=sensitive_field name=%r" % control.get("name")
            recorder.check("sensitive_password_rejected", password_field_rejected)

            def card_field_rejected():
                view = read_page(state, tab_id)
                control = find_control(view, "card")
                outcome = command(state, tab_id, "fill", action_payload(control["ref"], view["snapshot_id"], "4111111111111111"))
                if outcome["ok"] or outcome.get("error_code") != "sensitive_field":
                    raise AssertionError("expected sensitive_field, got %s" % outcome)
                if page.input_value("#card") != "":
                    raise AssertionError("card field was modified")
                return "error_code=sensitive_field autocomplete=%r" % control.get("autocomplete")
            recorder.check("sensitive_card_field_rejected", card_field_rejected)

            def payment_button_rejected():
                view = read_page(state, tab_id)
                control = find_control(view, "pay")
                outcome = command(state, tab_id, "click", action_payload(control["ref"], view["snapshot_id"]))
                if outcome["ok"] or outcome.get("error_code") != "blocked_action":
                    raise AssertionError("expected blocked_action, got %s" % outcome)
                if "pay" in page.evaluate("window.__events"):
                    raise AssertionError("payment click reached the page")
                return "error_code=blocked_action name=%r" % control.get("name")
            recorder.check("payment_button_blocked", payment_button_rejected)

            def scroll_page():
                outcome = command(state, tab_id, "scroll", {"direction": "down", "amount": 800})
                if not outcome["ok"] or outcome["result"]["scroll_y"] <= 0:
                    raise AssertionError("scroll failed: %s" % outcome)
                actual = page.evaluate("window.scrollY")
                if actual <= 0:
                    raise AssertionError("window.scrollY stayed 0")
                page.screenshot(path=str(EVIDENCE / "edge-testpage.png"))
                return "scroll_y=%s window.scrollY=%s" % (outcome["result"]["scroll_y"], actual)
            recorder.check("scroll_down", scroll_page)

            def screenshot_visible_tab():
                page.bring_to_front()
                page.wait_for_timeout(200)
                outcome = command(state, tab_id, "screenshot", {})
                if not outcome["ok"] or not isinstance(outcome.get("result"), dict):
                    raise AssertionError("screenshot failed: %s" % outcome)
                extra["screenshot_outcome"] = {k: (v if k != "result" else {kk: (vv if kk != "data" else "<base64:%d>" % len(vv)) for kk, vv in v.items()}) for k, v in outcome.items()}
                view = outcome["result"]
                data = base64.b64decode(view["data"])
                if view["media_type"] != "image/jpeg" or data[:2] != b"\xff\xd8":
                    raise AssertionError("not a JPEG capture")
                if len(data) < 2000:
                    raise AssertionError("capture too small: %d" % len(data))
                (EVIDENCE / "edge-capture.jpg").write_bytes(data)
                return "jpeg_bytes=%d origin=%s" % (len(data), view.get("origin"))
            recorder.check("screenshot_visible_tab", screenshot_visible_tab)

            def paused_blocks_dispatch():
                mock_control("pause")
                popup.bring_to_front()
                popup_eval("refresh()", await_promise=True)
                wait_true(popup_eval, "document.getElementById('statusPill').textContent === 'Paused'", "popup Paused")
                queued = http_json(IPC + "/__mock/queue", "POST", {"kind": "read", "tab_id": tab_id, "payload": {"max_chars": 1000, "include_tables": False}})
                extra["paused_command"] = queued["id"]
                time.sleep(2.2)
                summary = mock_summary()
                if any(item["id"] == queued["id"] for item in summary["results"]):
                    raise AssertionError("paused connection executed a command")
                if not any(e["event"] == "command_queued" and e["command_id"] == queued["id"] for e in summary["events"]):
                    raise AssertionError("queued command was not recorded")
                return "pending=%d after 2.2s, no lease during pause" % summary["pending"]
            recorder.check("pause_blocks_command_dispatch", paused_blocks_dispatch)

            def resume_dispatches():
                mock_control("resume")
                outcome = state.wait_result(extra["paused_command"], 10.0)
                if outcome is None or not outcome["ok"]:
                    raise AssertionError("queued read did not run after resume: %s" % outcome)
                popup_eval("refresh()", await_promise=True)
                wait_true(popup_eval, "document.getElementById('statusPill').textContent === 'Active'", "popup Active")
                return "queued read completed after resume"
            recorder.check("resume_dispatches_pending_command", resume_dispatches)

            def disconnect_via_popup():
                popup.bring_to_front()
                popup_eval("refresh()", await_promise=True)
                wait_true(popup_eval, "!document.getElementById('disconnectButton').disabled", "disconnect button ready")
                popup_eval("document.getElementById('disconnectButton').click()")
                wait_summary(lambda s: s["status"] == "disconnected" and len(s["tabs"]) == 0, "disconnect", 10.0)
                wait_true(popup_eval, "document.getElementById('statusPill').textContent === 'Disconnected'", "popup Disconnected")
                return "status=disconnected tabs=0"
            recorder.check("popup_disconnect_clears_tabs", disconnect_via_popup)

            def reauthorize_after_disconnect():
                prepare_authorize()
                popup_eval("document.getElementById('authorizeButton').click()")
                wait_summary(lambda s: s["status"] == "active" and s["tabs"] == [tab_id], "re-authorize after disconnect", 10.0)
                return "tab re-authorized, status active"
            recorder.check("reauthorize_after_disconnect", reauthorize_after_disconnect)

            def cross_origin_revokes_tab():
                page.bring_to_front()
                page.goto(CROSS + "/other", wait_until="load")
                summary = wait_summary(lambda s: len(s["tabs"]) == 0, "cross-origin tab revocation", 10.0)
                revoked = [e for e in summary["events"] if e["event"] == "tab_revoked" and e.get("reason") == "cross_origin_navigation"]
                if not revoked:
                    raise AssertionError("no cross_origin_navigation revoke event: %s" % summary["events"][-5:])
                page.goto(IPC + "/testpage", wait_until="load")
                page.wait_for_timeout(300)
                outcome = command(state, tab_id, "read", {"max_chars": 1000, "include_tables": False})
                if outcome["ok"] or outcome.get("error_code") != "tab_not_authorized":
                    raise AssertionError("expected tab_not_authorized, got %s" % outcome)
                return "tab revoked on cross-origin navigation; command rejected: %s" % outcome.get("error_code")
            recorder.check("cross_origin_navigation_revokes_tab", cross_origin_revokes_tab)

            def reauthorize_after_cross_origin():
                prepare_authorize()
                popup_eval("document.getElementById('authorizeButton').click()")
                wait_summary(lambda s: s["status"] == "active" and s["tabs"] == [tab_id], "re-authorize after navigation", 10.0)
                view = read_page(state, tab_id)
                if "Visible evidence for the Edge bridge." not in view["text"]:
                    raise AssertionError("read after re-authorization failed")
                return "tab re-authorized and readable"
            recorder.check("reauthorize_after_cross_origin", reauthorize_after_cross_origin)

            def heartbeat_observed():
                summary = wait_summary(lambda s: s.get("heartbeats", 0) >= 1, "heartbeat", 9.0)
                return "heartbeats=%d" % summary["heartbeats"]
            recorder.check("heartbeat_posted", heartbeat_observed)

            def revoke_clears_extension_token():
                popup.bring_to_front()
                popup_eval("refresh()", await_promise=True)
                mock_control("revoke")
                wait_true(popup_eval, "document.getElementById('statusPill').textContent === 'Revoked'", "popup Revoked", 10.0)
                storage = popup_eval("chrome.storage.local.get(['ipcBridgeConnection', 'ipcBridgeRevoked'])", await_promise=True)
                extra["storage_after_revoke"] = {
                    "has_connection": "ipcBridgeConnection" in storage,
                    "has_revoked": "ipcBridgeRevoked" in storage,
                    "revoked_origin": (storage.get("ipcBridgeRevoked") or {}).get("origin"),
                }
                if "ipcBridgeConnection" in storage:
                    raise AssertionError("connection token remained in storage after revoke")
                if not storage.get("ipcBridgeRevoked"):
                    raise AssertionError("revoked marker missing")
                wait_true(popup_eval, "!document.getElementById('pairForm').hidden", "pair form visible after revoke")
                popup.screenshot(path=str(EVIDENCE / "edge-popup-revoked.png"))
                return "token removed; revoked marker stored; pair form shown"
            recorder.check("revoke_clears_extension_token", revoke_clears_extension_token)

            summary = mock_summary()
            extra["mock"] = {
                "events": summary["events"],
                "heartbeats": summary["heartbeats"],
                "results_count": len(summary["results"]),
            }
            ok = True
    except Exception as error:
        traceback.print_exc()
        extra["failure"] = "%s: %s" % (type(error).__name__, error)
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        ipc.shutdown()
        cross.shutdown()
        ipc.server_close()
        cross.server_close()
        write_report(ok and all(row["ok"] for row in recorder.rows), recorder, started, extra)
        shutil.rmtree(TMP, ignore_errors=True)
    print(json.dumps({"ok": ok, "checks": len(recorder.rows), "duration_ms": round((time.monotonic() - started) * 1000, 1)}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
