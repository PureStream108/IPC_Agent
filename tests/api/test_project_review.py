"""Project review: the read-only payload, its HTTP surface and the browser rollout.

The payload is derived from the acceptance contract, observations and judgments;
the API must stay read-only and never leak the flag; the review panel is mounted
with real static assets against a synthetic project and no executor."""

from __future__ import annotations

import json
import mimetypes
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql

from backend.api.graph import router
from backend.core.review import review, timeline
from backend.foundation import ledger
from backend.persistence.database import Database
from backend.projects.store import create_project

pytestmark = pytest.mark.postgres


def _project(db, *, status="created", platform=None, external_id=None):
    with db.connect() as conn:
        pid = create_project(
            conn,
            "review fixture",
            "origin text",
            "goal text",
            "web",
            platform=platform,
            external_id=external_id,
        )
        if status != "created":
            conn.execute("UPDATE projects SET status=%s WHERE id=%s", (status, pid))
    return pid


def test_review_reports_insufficient_without_evidence():
    db = Database().configure(skip_if_migrated=True)
    try:
        pid = _project(db, status="solved")
        payload = review(db, pid)
        assert payload["result"] == "insufficient"
        assert [check["item"] for check in payload["checks"]] == ["flag"]
        assert payload["checks"][0]["result"] == "insufficient"
        assert payload["checks"][0]["gaps"]
        assert payload["events"] == []
        assert payload["run_status"] == "solved"
    finally:
        db.close()


def test_review_supports_an_accepted_flag():
    db = Database().configure(skip_if_migrated=True)
    try:
        pid = _project(db, status="solved")
        with db.connect() as conn:
            ledger.flag_accepted(conn, pid, candidate="flag{review}", source="test")
            conn.execute("UPDATE projects SET verdict='supported' WHERE id=%s", (pid,))
        payload = review(db, pid)
        assert payload["result"] == "supported"
        assert payload["checks"][0]["result"] == "supported"
        assert payload["checks"][0]["refs"]
        assert [event["kind"] for event in payload["events"]] == ["flag_accepted"]
    finally:
        db.close()


def test_review_refuses_a_running_project():
    db = Database().configure(skip_if_migrated=True)
    try:
        pid = _project(db, status="running")
        with pytest.raises(Exception) as excinfo:
            review(db, pid)
        assert type(excinfo.value).__name__ == "NotTerminal"
        assert review(db, "proj_missing") is None
    finally:
        db.close()


def test_api_readonly_and_privacy():
    db = Database().configure(skip_if_migrated=True)
    role = "review_" + uuid4().hex
    secret = "flag{SENSITIVE}"
    pid = _project(db, status="solved")
    active = _project(db, status="running")
    with db.connect() as conn:
        ledger.flag_accepted(conn, pid, candidate=secret, source="test")
        conn.execute("UPDATE projects SET flag=%s WHERE id=%s", (secret, pid))
        schema = conn.execute("SELECT current_schema() AS s").fetchone()["s"]
        conn.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
        conn.execute(
            sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                sql.Identifier(schema), sql.Identifier(role)
            )
        )
        conn.execute(
            sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(
                sql.Identifier(schema), sql.Identifier(role)
            )
        )

    @contextmanager
    def connect():
        with db.connect() as conn:
            conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
            yield conn
            assert (
                conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"]
                == "on"
            )
            assert (
                conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"]
                == "repeatable read"
            )

    app = FastAPI()
    app.include_router(router)
    app.state.ipc = SimpleNamespace(db=SimpleNamespace(connect=connect))
    try:
        with TestClient(app) as client:
            base = f"/projects/{pid}/review"
            resp = client.get(base)
            assert resp.status_code == 200
            payload = resp.json()
            assert payload["run_status"] == "solved" and payload["result"] == "supported"
            exported = client.get(base + "/export")
            assert yaml.safe_load(exported.text) == payload
            summary = client.get(base, params={"view": "summary"}).json()
            assert summary == {
                key: value
                for key, value in payload.items()
                if key not in ("events", "unknown_time")
            }
            combined = []
            params = dict(bucket="events", limit=1)
            for _ in range(len(payload["events"]) + 1):
                page = client.get(base + "/events", params=params)
                assert page.status_code == 200 and "SENSITIVE" not in page.text
                data = page.json()
                combined.extend(data["items"])
                if not data["next_cursor"]:
                    break
                params["cursor"] = data["next_cursor"]
            assert combined == payload["events"]
            assert client.get(base + "/events?cursor=bad").status_code == 400
            assert client.get(base + "/events?limit=0").status_code == 422
            text = client.get(base + "/export?format=timeline")
            assert text.text == timeline(payload)
            for response in (resp, exported, text):
                assert "SENSITIVE" not in response.text
            assert client.get(f"/projects/{active}/review").status_code == 409
            assert client.get("/projects/missing/review").status_code == 404
            assert client.get(base + "/export?format=raw").status_code == 400
        with db.connect() as conn:
            assert conn.execute(
                "SELECT status,flag FROM projects WHERE id=%s", (pid,)
            ).fetchone() == dict(status="solved", flag=secret)
    finally:
        with db.connect() as conn:
            conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
        db.close()


# --- review panel navigation ----------------------------------

ROOT = Path(__file__).resolve().parents[2] / "frontend"


def test_review_terminal_status_and_navigation():
    playwright = pytest.importorskip("playwright.sync_api")
    event_queries = []
    review_payload = dict(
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
            payload = {"items": review_payload["unknown_time"], "next_cursor": None}
        elif path.endswith("/review"):
            assert urlsplit(route.request.url).query == "view=summary"
            payload = {
                k: v for k, v in review_payload.items() if k not in ("events", "unknown_time")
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
            page.goto("http://review.test/")
            page.wait_for_function("window._ipc?._poll != null")
            page.evaluate("""() => {let a=Alpine.$data(document.body); a.selectedId='p';
            a.current={project:{id:'p',title:'fixture',status:'running',category:'misc'},attachments:[]};}""")
            entry = page.get_by_role("button", name="复盘", exact=True)
            playwright.expect(entry).to_have_count(0)
            page.evaluate("Alpine.$data(document.body).current.project.status='solved'")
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
                "Alpine.$data(document.body).selectedId='p'; Alpine.$data(document.body).current.project.status='running'"
            )
            playwright.expect(entry).to_have_count(0)
