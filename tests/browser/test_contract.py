from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from backend.browser import policy
from backend.browser.service import (
    BrowserService,
    _hash_token,
    _meta_sensitive,
    _normalize_pair_code,
    normalize_origin,
    normalize_owner,
)
from backend.ops.browser_tools import browser_tool_definitions, execute_browser_tool

ROOT = Path(__file__).resolve().parents[2]
EXTENSION = ROOT / "extension" / "edge"


def _manifest() -> dict:
    return json.loads((EXTENSION / "manifest.json").read_text(encoding="utf-8"))


def _sources() -> dict[str, str]:
    return {
        name: (EXTENSION / name).read_text(encoding="utf-8")
        for name in ("background.js", "popup.js", "content/reader.js", "popup.html")
    }


# --- Extension manifest and static security boundary ------------------------


def test_manifest_requests_only_the_allowed_browser_bridge_permissions():
    manifest = _manifest()
    assert manifest["manifest_version"] == 3
    assert manifest["background"] == {"service_worker": "background.js"}
    assert manifest["action"]["default_popup"] == "popup.html"
    assert set(manifest["permissions"]) == {"activeTab", "tabs", "scripting", "storage", "alarms"}
    assert "content_scripts" not in manifest
    assert "web_accessible_resources" not in manifest
    assert manifest["content_security_policy"]["extension_pages"] == "script-src 'self'; object-src 'self'"


def test_manifest_host_permissions_are_loopback_ips_only():
    manifest = _manifest()
    assert set(manifest["host_permissions"]) == {
        "http://127.0.0.1:8000/*",
        "http://localhost:8000/*",
        "http://127.0.0.1:32733/*",
        "http://localhost:32733/*",
    }
    assert set(manifest["optional_host_permissions"]) == {"http://*/*", "https://*/*"}
    for origin in manifest["host_permissions"]:
        assert origin.startswith(("http://127.0.0.1:", "http://localhost:"))


def test_extension_files_exist_and_icons_are_png():
    manifest = _manifest()
    expected = {
        "manifest.json", "background.js", "popup.html", "popup.css", "popup.js",
        "content/reader.js", "icons/icon16.png", "icons/icon32.png", "icons/icon48.png",
        "icons/icon128.png",
    }
    assert expected <= {str(path.relative_to(EXTENSION)).replace("\\", "/") for path in EXTENSION.rglob("*") if path.is_file()}
    for size in (16, 32, 48, 128):
        data = (EXTENSION / "icons" / f"icon{size}.png").read_bytes()
        assert data.startswith(b"\x89PNG\r\n\x1a\n")
        assert manifest["icons"][str(size)] == f"icons/icon{size}.png"


def test_popup_has_no_inline_script_or_remote_assets():
    page = (EXTENSION / "popup.html").read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)", page, re.IGNORECASE)
    assert re.findall(r"<script[^>]*\bsrc=\"([^\"]+)\"", page) == ["popup.js"]
    assert not re.search(r"(?:src|href)=\"https?://", page, re.IGNORECASE)
    assert not re.search(r"\son[a-z]+\s*=", page, re.IGNORECASE)


def test_extension_uses_no_forbidden_apis_or_dynamic_code():
    forbidden = [
        r"\beval\s*\(", r"new\s+Function\s*\(", r"document\.cookie", r"localStorage",
        r"sessionStorage", r"indexedDB", r"\.innerHTML\b", r"\.outerHTML\b",
        r"insertAdjacentHTML", r"document\.write\s*\(", r"run_at", r"__import__",
        r"chrome\.(?:cookies|webRequest|webRequestBlocking|debugger|history|bookmarks|downloads|management|identity)",
        r"fetch\s*\(\s*['\"]https?://",
    ]
    for name, source in _sources().items():
        for pattern in forbidden:
            assert re.search(pattern, source) is None, f"{pattern} found in {name}"
        assert "clipboard" not in source.lower(), f"clipboard API referenced in {name}"


def test_extension_only_injects_its_packaged_reader_file():
    background = _sources()["background.js"]
    calls = re.findall(r"chrome\.scripting\.executeScript\(([^;]*?)\)\)?;", background)
    assert calls, "reader injection is missing"
    for call in calls:
        assert "files: ['content/reader.js']" in call
        assert "func:" not in call and "code:" not in call
    assert background.count("chrome.scripting.executeScript") == 1
    reader = _sources()["content/reader.js"]
    assert "if (window.top !== window) return;" in reader
    assert "if (!sender || sender.id !== chrome.runtime.id) return;" in reader


def test_extension_contains_no_token_persistence_outside_chrome_storage():
    background = _sources()["background.js"]
    assert "chrome.storage.local" in background
    assert "Authorization" not in background
    assert "X-IPC-Browser-Token" in background
    assert "chrome.runtime.onMessage.addListener" in background
    # Background requests only use the paired origin, never a page supplied URL.
    assert "const origin = opts.origin || (connection && connection.origin) || '';" in background
    assert "response = await fetch(origin + path, {" in background
    assert "credentials: 'omit'" in background


# --- Service policy helpers (no database) ----------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Password", "passwd", "pass_code", "pwd", "one-time-code", "verification code",
        "token", "cvv", "credit card", "card number", "cc-number", "iban", "SSN", "pin",
        "密码", "验证码", "令牌", "卡号", "信用卡", "银行卡", "安全码", "支付密码",
    ],
)
def test_sensitive_hints_cover_secret_like_fields(text):
    assert policy.sensitive_hint(text) is True


@pytest.mark.parametrize(
    "text",
    ["", "Name", "Email", "Search", "City", "Notes", "Challenge title", "Flag format", "company", "shipping address"],
)
def test_sensitive_hints_do_not_block_ordinary_fields(text):
    assert policy.sensitive_hint(text) is False


@pytest.mark.parametrize(
    "text",
    ["Pay now", "Confirm payment", "Submit payment", "Complete order", "Place order", "Buy now",
     "Checkout", "Transfer money", "Withdraw", "立即支付", "提交订单", "确认订单", "转账", "提现"],
)
def test_sensitive_click_names_cover_money_moving_controls(text):
    assert policy.sensitive_click_name(text) is True


@pytest.mark.parametrize(
    "text",
    ["", "Login", "Search", "Next", "Open challenge", "Refresh", "Copy flag", "Submit flag",
     "Order history", "Payment methods", "Transfer notes", "Add to cart"],
)
def test_sensitive_click_names_allow_regular_controls(text):
    assert policy.sensitive_click_name(text) is False


@pytest.mark.parametrize(
    "meta",
    [
        {"type": "password", "name": "name"},
        {"type": "text", "autocomplete": "cc-number", "name": "field"},
        {"type": "email", "autocomplete": "one-time-code", "name": "field"},
        {"type": "text", "name": "API token"},
        {"type": "text", "ident": "user_password"},
        {"type": "text", "name": "安全码"},
    ],
)
def test_meta_sensitive_rejects_password_payment_and_secret_metadata(meta):
    assert _meta_sensitive(meta) is True


def test_meta_sensitive_allows_ordinary_text_fields():
    for meta in (
        {"type": "text", "name": "name", "autocomplete": "name", "ident": "name"},
        {"type": "email", "name": "Email", "autocomplete": "email", "ident": "email"},
        {"type": "search", "name": "q", "autocomplete": "", "ident": "search"},
    ):
        assert _meta_sensitive(meta) is False


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://Example.com:443/", "https://example.com"),
        ("http://example.com:80", "http://example.com"),
        ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
        ("https://example.com/path", ""),
        ("https://user:pass@example.com", ""),
        ("javascript:alert(1)", ""),
        ("file:///C:/secret", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_origins_are_normalized_to_http_or_https_origins(raw, expected):
    assert normalize_origin(raw) == expected


def test_pair_code_normalization_accepts_case_spaces_dashes_and_rejects_bad_input():
    assert _normalize_pair_code("abcd-2345 67") == "ABCD234567"
    assert _normalize_pair_code(" ABCD234567 ") == "ABCD234567"
    assert _normalize_pair_code("ABCD") == ""
    assert _normalize_pair_code("ABCD_234567") == ""
    assert _normalize_pair_code(None) == ""


def test_tokens_are_hashed_not_stored_raw_and_owners_are_normalized():
    token = "ipcb_" + "A" * 43
    digest = _hash_token(token)
    assert digest == hashlib.sha256(token.encode()).hexdigest()
    assert re.fullmatch(r"[a-f0-9]{64}", digest)
    assert token not in digest
    assert normalize_owner(token) == hashlib.sha256(token.encode()).hexdigest()
    assert normalize_owner(digest) == digest
    assert normalize_owner("") == ""
    assert normalize_owner(None) == ""
    assert BrowserService._page_owner is not None if hasattr(BrowserService, "_page_owner") else True


# --- Tool registration and closed schemas ----------------------------------


def test_browser_tools_have_strict_closed_schemas():
    definitions = {item["name"]: item for item in browser_tool_definitions()}
    assert set(definitions) == {
        "browser_status", "browser_read", "browser_screenshot",
        "browser_scroll", "browser_click", "browser_fill",
    }
    for name, item in definitions.items():
        assert item["description"]
        schema = item["parameters"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False, name
    assert definitions["browser_status"]["parameters"]["properties"] == {}
    assert definitions["browser_status"]["parameters"].get("required", []) == []
    assert definitions["browser_read"]["parameters"]["required"] == ["tab_id"]
    assert set(definitions["browser_read"]["parameters"]["properties"]) == {"tab_id", "max_chars", "include_tables"}
    assert set(definitions["browser_scroll"]["parameters"]["properties"]) == {"tab_id", "direction", "amount"}
    assert definitions["browser_scroll"]["parameters"]["properties"]["direction"]["enum"] == ["up", "down", "top", "bottom"]
    assert definitions["browser_click"]["parameters"]["properties"]["ref"]["pattern"] == "^e[1-9][0-9]{0,2}$"
    assert definitions["browser_fill"]["parameters"]["required"] == ["tab_id", "ref", "value"]
    assert definitions["browser_screenshot"]["parameters"]["required"] == ["tab_id"]
    assert browser_tool_definitions() is not browser_tool_definitions()


def test_catalogue_composition_exposes_all_six_browser_tools():
    from backend.ops.tools import tool_definitions

    catalogue = {item["name"]: item for item in tool_definitions()}
    for name in ("browser_status", "browser_read", "browser_screenshot", "browser_scroll", "browser_click", "browser_fill"):
        assert name in catalogue
        assert catalogue[name]["parameters"]["additionalProperties"] is False


def test_execute_browser_tool_ignores_non_browser_names_and_reports_bridge_failure():
    assert execute_browser_tool("platform_skill_list", {}, state=object()) is None
    assert execute_browser_tool("question", {}, state=object()) is None
    result = execute_browser_tool("browser_status", {}, state=None, session_id="ops_missing", owner="owner")
    assert result["ok"] is False
    assert result["code"] == "internal_error"
    assert "browser bridge is unavailable" in result["error"].lower()


# --- Router contract --------------------------------------------------------


def test_browser_router_has_page_and_extension_routes():
    from backend.api.ops_browser import router

    routes = {(route.path, tuple(sorted((route.methods or set()) - {"HEAD"}))) for route in router.routes}
    expected = {
        ("/api/ops/sessions/{session_id}/browser/state", ("GET",)),
        ("/api/ops/sessions/{session_id}/browser/pair", ("POST",)),
        ("/api/ops/sessions/{session_id}/browser/pause", ("POST",)),
        ("/api/ops/sessions/{session_id}/browser/resume", ("POST",)),
        ("/api/ops/sessions/{session_id}/browser/takeover", ("POST",)),
        ("/api/ops/sessions/{session_id}/browser/revoke", ("POST",)),
        ("/api/ops/sessions/{session_id}/browser/disconnect", ("POST",)),
        ("/api/ops/browser/pair/claim", ("POST",)),
        ("/api/ops/browser/commands", ("GET",)),
        ("/api/ops/browser/commands/{command_id}/result", ("POST",)),
        ("/api/ops/browser/heartbeat", ("POST",)),
        ("/api/ops/browser/state", ("GET",)),
        ("/api/ops/browser/tabs/authorize", ("POST",)),
        ("/api/ops/browser/tabs/revoke", ("POST",)),
        ("/api/ops/browser/disconnect", ("POST",)),
    }
    assert routes == expected


def test_extension_endpoints_read_token_from_header_not_cookie():
    api = (ROOT / "backend" / "api" / "ops_browser.py").read_text(encoding="utf-8")
    assert "request.headers.get(\"x-ipc-browser-token\", \"\")" in api
    extension_start = api.index("@router.post(\"/api/ops/browser/pair/claim\")")
    extension_source = api[extension_start:]
    assert "request.cookies" not in extension_source
    assert "ipc_workspace" not in extension_source
    assert extension_source.count("_extension_token(request)") == 7
    claim_end = extension_source.index('@router.get("/api/ops/browser/commands")')
    assert "_extension_token" not in extension_source[:claim_end]
    assert "_page_owner(request" in api[:extension_start]
    assert "Path(\"/api/ops\")" in api or "path=\"/api/ops\"" in api
    assert "samesite=\"strict\"" in api
    assert "httponly=True" in api
    assert "Cache-Control" in api and "no-store" in api


def test_edge_e2e_report_is_present_and_all_real_edge_checks_passed():
    evidence = ROOT / "tests" / "browser" / "evidence"
    report = json.loads((evidence / "edge-e2e-report.json").read_text(encoding="utf-8"))
    assert report["ok"] is True
    checks = report["checks"]
    assert len(checks) >= 24
    assert all(item["ok"] for item in checks)
    names = {item["name"] for item in checks}
    for required in (
        "popup_pair_with_code", "popup_authorize_active_tab", "invoke_extension_action",
        "read_visible_text_tables_controls", "fill_text_input", "click_button_runs_page_handler",
        "sensitive_password_rejected", "sensitive_card_field_rejected", "payment_button_blocked",
        "scroll_down", "screenshot_visible_tab", "pause_blocks_command_dispatch",
        "resume_dispatches_pending_command", "popup_disconnect_clears_tabs",
        "reauthorize_after_disconnect", "cross_origin_navigation_revokes_tab",
        "heartbeat_posted", "revoke_clears_extension_token",
    ):
        assert required in names, required
    assert report["edge_version"]
    assert report["extension_id"]
    for name in ("edge-popup-active.png", "edge-popup-revoked.png", "edge-testpage.png", "edge-capture.jpg"):
        assert (evidence / name).stat().st_size > 0
