"""Browser smoke test with real static assets, synthetic project and no executor."""

import json
import mimetypes
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1] / "frontend"


def test_review_rollout_and_navigation():
    playwright = pytest.importorskip("playwright.sync_api")
    enabled = False
    event_queries = []
    review = dict(
        run_status="solved",
        result="insufficient",
        checks=[],
        events=[],
        unknown_time=[dict(kind="terminal_status_recorded", ref="project", ts=None)],
    )

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == "/":
            return route.fulfill(
                path=ROOT / "index.html", content_type="text/html; charset=utf-8"
            )
        if path == "/static/js/review-feature.js" and enabled:
            return route.fulfill(
                body="window.IPC_PROJECT_REVIEW_UI=true;",
                content_type="text/javascript",
            )
        if path.startswith("/static/"):
            resource = (ROOT / path.removeprefix("/static/")).resolve()
            if resource.is_relative_to(ROOT) and resource.is_file():
                return route.fulfill(
                    path=resource,
                    content_type=mimetypes.guess_type(resource)[0]
                    or "application/octet-stream",
                )
        if path.endswith("/review/events"):
            event_queries.append(urlsplit(route.request.url).query)
            payload = {"items": review["unknown_time"], "next_cursor": None}
        elif path.endswith("/review"):
            assert urlsplit(route.request.url).query == "view=summary"
            payload = {
                k: v for k, v in review.items() if k not in ("events", "unknown_time")
            }
        else:
            payload = []
        return route.fulfill(body=json.dumps(payload), content_type="application/json")

    with playwright.sync_playwright() as pw:
        opts = (
            {"executable_path": os.environ["IPC_TEST_CHROMIUM"]}
            if os.environ.get("IPC_TEST_CHROMIUM")
            else {}
        )
        if not opts and not Path(pw.chromium.executable_path).exists():
            pytest.skip("install Chromium or set IPC_TEST_CHROMIUM")
        with pw.chromium.launch(**opts) as browser:
            page = browser.new_page()
            page.route("**/*", respond)
            for enabled in (False, True):
                page.goto("http://review.test/")
                page.wait_for_function("typeof window._ipc?.stopApp === 'function'")
                page.evaluate("""() => {let a=Alpine.$data(document.body); a.stopApp(); a.selectedId='p';
                    a.current={project:{id:'p',title:'fixture',status:'solved',category:'misc'},facts:[],intents:[],agents:[],agent_links:[],attachments:[],hints:[]};}""")
                entry = page.get_by_role("button", name="复盘", exact=True)
                if not enabled:
                    playwright.expect(entry).to_have_count(0)
                    continue
                entry.click()
                panel = page.get_by_role("dialog", name="项目复盘")
                playwright.expect(panel).to_contain_text("证据不足")
                assert event_queries == []
                panel.get_by_text("时间未知", exact=False).click()
                playwright.expect(
                    panel.get_by_text("terminal_status_recorded · project")
                ).to_be_visible()
                assert event_queries == ["bucket=unknown_time"]
                panel.get_by_role("button", name="关闭复盘").click()
                playwright.expect(panel).to_have_count(0)
                entry.click()
                page.evaluate("Alpine.$data(document.body).selectedId='other'")
                playwright.expect(panel).to_have_count(0)
                page.evaluate(
                    "Alpine.$data(document.body).current.project.status='running'"
                )
                playwright.expect(entry).to_have_count(0)
