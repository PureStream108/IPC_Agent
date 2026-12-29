from __future__ import annotations

import io
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock

import psycopg
import pytest
import uvicorn
from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from backend.api import config, logs, project, wp
from backend.core import state as state_module
from backend.core.config import load_config
from backend.core.logging_util import IPCLogger
from backend.core.project_cache import reset_caches
from backend.core.state import AppState
from backend.persistence.database import Database
from backend.projects import store
from tests.support.config import write_mock_config

pytestmark = pytest.mark.postgres


@pytest.fixture
def admin_app(tmp_path):
    app = FastAPI()
    state = object.__new__(AppState)
    state.db = Database().configure(skip_if_migrated=True)
    state.projects_dir = tmp_path / "projects"
    state.logger = IPCLogger(
        tmp_path / "logs",
        enabled=True,
        project_filename_resolver=state.project_log_filename,
    )
    state.config_lock = threading.RLock()
    state.config_dir = write_mock_config(tmp_path / "config")
    state.config = load_config(state.config_dir)
    state.export_lock = threading.RLock()
    state.orchestrator = None
    state.pool, state.network, state.limiter = MagicMock(), MagicMock(), MagicMock()
    app.state.ipc = state
    app.include_router(project.router)
    reset_caches()
    try:
        yield app
    finally:
        state.db.close()
        reset_caches()


@pytest.fixture
def admin(admin_app):
    with TestClient(admin_app) as client:
        yield client


def _create(client, title="Example", category="misc"):
    result = client.post(
        "/projects",
        json={
            "title": title,
            "category": category,
            "origin": "local",
            "goal": "Example",
        },
    )
    assert result.status_code == 201, result.text
    return result.json()["project"]["id"]


def test_duplicate_and_failed_attachments(admin, monkeypatch):
    pid = _create(admin)
    route = f"/projects/{pid}/attachments"
    state = admin.app.state.ipc
    uploaded = admin.post(route, files={"file": ("sample.txt", b"original")}).json()
    path = Path(uploaded["path"])
    assert (
        admin.post(route, files={"file": ("sample.txt", b"changed")}).status_code == 409
    )
    assert path.read_bytes() == b"original"

    def fail(*args):
        raise RuntimeError("insert failed")

    with monkeypatch.context() as m:
        m.setattr(store, "create_attachment", fail)
        with pytest.raises(RuntimeError, match="insert failed"):
            admin.post(route, files={"file": ("uncommitted.txt", b"partial")})

    class BrokenStream(io.BytesIO):
        def read(self, size):
            if self.tell():
                raise OSError("stream interrupted")
            return super().read(size)

    with pytest.raises(OSError, match="stream interrupted"):
        project.upload_attachment(
            pid, Request({"type": "http", "headers": []}),
            UploadFile(BrokenStream(b"abc"), filename="broken"), state,
        )
    monkeypatch.setattr(project, "MAX_PROJECT_ATTACHMENT_BYTES", 2)
    with pytest.raises(HTTPException) as error:
        project.upload_attachment(
            pid, Request({"type": "http", "headers": []}),
            UploadFile(io.BytesIO(b"abc"), filename="large"), state,
        )
    assert error.value.status_code == 413
    assert list(path.parent.iterdir()) == [path]
    assert admin.get(f"/projects/{pid}").json()["attachments"] == [uploaded]


def test_concurrent_duplicate_upload(admin):
    pid = _create(admin)
    barrier = threading.Barrier(2, timeout=10)

    def upload(content):
        barrier.wait()
        return admin.post(
            f"/projects/{pid}/attachments", files={"file": ("same", content)}
        )

    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(upload, [b"first", b"second"]))
    assert sorted(r.status_code for r in results) == [200, 409]
    files = admin.get(f"/projects/{pid}").json()["attachments"]
    assert len(files) == 1
    assert (
        Path(files[0]["path"]).read_bytes()
        == [b"first", b"second"][results[0].status_code != 200]
    )


def test_delete_rolls_back_without_file_loss_and_retries(admin, monkeypatch):
    state = admin.app.state.ipc
    pid = _create(admin)
    route = f"/projects/{pid}"
    path = Path(
        admin.post(route + "/attachments", files={"file": ("data", b"abc")}).json()[
            "path"
        ]
    )
    delete = store.delete_project

    def rollback(*args):
        delete(*args)
        raise RuntimeError("rollback")

    with monkeypatch.context() as m:
        m.setattr(store, "delete_project", rollback)
        with pytest.raises(RuntimeError, match="rollback"):
            admin.delete(route)
    assert path.read_bytes() == b"abc"
    assert len(admin.get(route).json()["attachments"]) == 1
    with monkeypatch.context() as m:
        m.setattr(
            state, "delete_project_files", MagicMock(side_effect=OSError("file busy"))
        )
        response = admin.delete(route)
        assert response.status_code == 202 and response.json()["cleanup_pending"]
    assert admin.get(route).status_code == 404
    next_pid = _create(admin)
    assert next_pid != pid
    new_log = admin.get("/projects/" + next_pid).json()["project"]["log_filename"]
    assert new_log != "Example.jsonl"
    state.retry_project_cleanup()
    state.retry_project_cleanup()
    assert not path.exists()
    assert (state.logger.root / "project_logs" / new_log).exists()
    assert admin.delete("/projects/" + next_pid).status_code == 204
    assert _create(admin) == "proj_001"


def test_reset_waits_for_pending_create(admin):
    state = admin.app.state.ipc
    pid = _create(admin)
    ready = threading.Event()

    def remove_last():
        with state.db.connect() as conn:
            store.delete_project(conn, pid)
        ready.set()
        return state.finish_project_cleanup(pid)

    with ThreadPoolExecutor(1) as workers:
        with state.db.connect() as conn:
            new_id = store.create_project(conn, "New", "local", "draft", "misc")
            result = workers.submit(remove_last)
            assert ready.wait(10)
            assert not result.done()
        assert result.result(timeout=10)
    assert new_id == "proj_002"
    assert _create(admin, "Third") == "proj_003"
    assert _create(admin, "Fourth") == "proj_004"


def test_snapshot_counts_and_cache(admin, monkeypatch):
    state = admin.app.state.ipc
    pid = _create(admin)
    route = f"/projects/{pid}"
    a = admin.get(route)
    assert a.json()["project"]["verdict"] == a.json()["foundation"]["verdict"]
    assert (
        admin.get(route, headers={"If-None-Match": a.headers["etag"]}).status_code
        == 304
    )
    with state.db.connect() as conn:
        assert not conn.execute(
            "SELECT 1 FROM foundation_judgments WHERE project_id=%s", (pid,)
        ).fetchone()
        conn.execute(
            """INSERT INTO foundation_contracts
            SELECT project_id, 2, objective, scope, policy, permissions, budget,
                   stop_conditions, created_by, change_reason, created_at
            FROM foundation_contracts WHERE project_id=%s""",
            (pid,),
        )
        conn.execute(
            """INSERT INTO foundation_items
            (project_id,contract_version,item_key,kind,required,target,criteria,created_at)
            SELECT project_id,2,item_key,kind,required,target,criteria,created_at
            FROM foundation_items WHERE project_id=%s""",
            (pid,),
        )
    _create(admin, "Other", "web")
    original = admin.get("/projects?category=misc").json()
    assert len(original) == 1 and original[0]["ownership"]["ownership"] == "standalone"
    assert original[0]["item_count"] == original[0]["open_item_count"] == 1
    monkeypatch.setattr(
        project, "project_ownership", MagicMock(side_effect=psycopg.OperationalError())
    )
    assert admin.get("/projects?category=misc").json() == original
    assert len(admin.get("/projects").json()) == 2


def test_config_failure_does_not_publish(admin, monkeypatch):
    state = admin.app.state.ipc
    previous = state.config
    monkeypatch.setattr(
        state_module, "save_config", MagicMock(side_effect=OSError("disk full"))
    )
    for fn, body in [
        (config.update_config, config.ConfigUpdate(log_enabled=False)),
        (logs.set_log_status, logs.LogToggle(enabled=False)),
        (wp.set_wp_status, wp.WPToggle(enabled=not previous.wp_enabled)),
    ]:
        with pytest.raises(OSError, match="disk full"):
            fn(body, state)
        assert state.config is previous and state.logger.enabled == previous.log_enabled
        assert state.config == load_config(state.config_dir)
    state.limiter.update_limits.assert_not_called()


def test_completed_project_cannot_be_reclaimed(admin):
    pid = _create(admin)
    with admin.app.state.ipc.db.connect() as conn:
        store.set_status(conn, pid, "completed")
    res = admin.post(
        f"/projects/{pid}/reason/claim", json={"worker": "test", "trigger": "test"}
    )
    assert res.status_code == 403
    assert admin.get(f"/projects/{pid}").json()["project"]["reason"] is None


def test_concurrent_reason_claims_have_one_winner(admin):
    pid = _create(admin)
    state = admin.app.state.ipc
    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def attempt(worker: str) -> None:
        with state.db.connect() as conn:
            barrier.wait(timeout=20)
            outcomes[worker] = store.claim_reason(conn, pid, worker, "test")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt, "alpha"), pool.submit(attempt, "beta")]
        for future in futures:
            future.result(timeout=60)

    winners = [worker for worker, reason in outcomes.items() if reason is not None]
    assert len(winners) == 1, outcomes
    loser = "beta" if winners[0] == "alpha" else "alpha"
    assert outcomes[loser] is None
    with state.db.connect() as conn:
        holder = store.reason_holder(conn, pid)
    assert holder is not None and holder.worker == winners[0]


def test_reason_lease_rejects_stale_owner_actions(admin):
    pid = _create(admin)
    claim = f"/projects/{pid}/reason/claim"
    heartbeat = f"/projects/{pid}/reason/heartbeat"
    release = f"/projects/{pid}/reason/release"

    assert admin.post(claim, json={"worker": "alpha", "trigger": "t"}).status_code == 200
    assert admin.post(claim, json={"worker": "beta", "trigger": "t"}).status_code == 409
    assert admin.post(heartbeat, json={"worker": "beta"}).status_code == 409
    assert admin.post(release, json={"worker": "beta"}).status_code == 409

    # Expire alpha's lease, then beta takes over as the only holder.
    with admin.app.state.ipc.db.connect() as conn:
        conn.execute(
            "UPDATE projects SET reason_last_heartbeat_at = now() - interval '2 hours' "
            "WHERE id = %s",
            (pid,),
        )
    assert admin.post(claim, json={"worker": "beta", "trigger": "takeover"}).status_code == 200
    assert admin.post(heartbeat, json={"worker": "alpha"}).status_code == 409
    assert admin.post(release, json={"worker": "alpha"}).status_code == 409
    holder = admin.get(f"/projects/{pid}").json()["project"]["reason"]
    assert holder["worker"] == "beta"

    assert admin.post(release, json={"worker": "beta"}).status_code == 200
    assert admin.get(f"/projects/{pid}").json()["project"]["reason"] is None
    assert admin.post(heartbeat, json={"worker": "beta"}).status_code == 404


def test_project_form_in_chrome(admin_app, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    source = (frontend / "index.html").read_text(encoding="utf-8")
    start = source.rindex("<div ", 0, source.index('x-show="showNewProject"'))
    end = source.index("\n  </div>", source.index('@click="createProject()"'))
    modal = source[start:end] + "</div>"
    monkeypatch.setattr(project, "MAX_PROJECT_ATTACHMENT_BYTES", 8)
    admin_app.mount("/static", StaticFiles(directory=frontend))
    results = []

    @admin_app.middleware("http")
    async def measure(request, call_next):
        before = time.perf_counter()
        response = await call_next(request)
        if request.url.path.startswith("/projects"):
            results.append(
                (
                    request.method,
                    request.url.path,
                    response.status_code,
                    round((time.perf_counter() - before) * 1000, 2),
                )
            )
        return response

    @admin_app.get("/", response_class=HTMLResponse)
    def page_html():
        return (
            """<!doctype html><html><head><meta charset="utf-8">
            <script src="/static/vendor/tailwindcss.js"></script>
            <script src="/static/js/projects.js"></script>
            <script defer src="/static/vendor/alpine.min.js"></script>
            <script>function testForm(){return {...ipcProjects(),
              categories:['misc'], workspaceMode:'ctf', showNewProject:true,
              pentestGoals:'', pentestConstraints:'',
              np:{title:'',category:'misc',origin:'',goal:'',hints:[{content:''}]},
              current:null,selectedId:null,projects:[],flash(m){throw Error(m)},
              async api(method,path,body,headers,meta){
                const response=await fetch(path,{method,headers:{'Content-Type':'application/json',...headers},body:JSON.stringify(body)});
                if(meta)meta.etag=response.headers.get('etag');
                if(response.status===304)return null;
                if(!response.ok)throw Error(response.status);
                return response.json();
              },
              async openProject(id){this.selectedId=id;await this.loadProject(id)}
            }}</script></head><body x-data="testForm()">"""
            + modal
            + """
            <output x-text="current?.attachments?.length"></output>
            <button @click="showNewProject=true">New</button>
            <button @click="loadProject(selectedId)">Refresh</button></body></html>"""
        )

    with socket.socket() as listener, playwright.sync_playwright() as pw:
        chrome = os.environ.get("IPC_TEST_CHROMIUM") or pw.chromium.executable_path
        if not Path(chrome).is_file():
            pytest.skip("install Chromium or set IPC_TEST_CHROMIUM")
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(admin_app, log_level="error", ws="none"))
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [listener]}, daemon=True
        )
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            browser = pw.chromium.launch(executable_path=chrome)
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_default_timeout(6000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto("http://127.0.0.1:" + str(listener.getsockname()[1]))
            for key in ("title", "origin", "goal"):
                page.locator(f'[x-model="np.{key}"]').fill("Example")
            upload = page.locator("input[type=file]")

            def payload(name, data):
                return {"name": name, "mimeType": "text/plain", "buffer": data}

            upload.set_input_files(
                [payload("first.txt", b"ok"), payload("second.txt", b"oversized")]
            )
            page.get_by_role("button", name="Create", exact=True).click()
            alert = page.get_by_role("alert")
            playwright.expect(alert).to_contain_text("second.txt")
            assert "first.txt" not in alert.inner_text()
            page.set_viewport_size({"width": 390, "height": 844})
            playwright.expect(alert).to_be_visible()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert alert.evaluate('(el) => el.scrollWidth <= el.clientWidth')
            assert page.locator('[x-model="np.title"]').is_disabled()
            retry = page.get_by_role("button", name="Retry upload")
            retry.click()
            playwright.expect(alert).to_contain_text("second.txt")
            upload.set_input_files(payload("first.txt", b"changed"))
            retry.click()
            playwright.expect(alert).to_contain_text("already exists")
            page.set_viewport_size({"width": 1280, "height": 900})
            upload.set_input_files(payload("second.txt", b"fixed"))
            retry.click()
            playwright.expect(page.locator("output")).to_have_text("2")
            with page.expect_response(lambda r: r.status == 304):
                page.get_by_role("button", name="Refresh").click()
            page.get_by_role("button", name="New", exact=True).click()
            assert upload.evaluate("(input)=>input.files.length") == 0
            page.get_by_role("button", name="Cancel").click()
            assert not upload.is_visible() and not errors
            browser.close()
            assert [
                status for method, path, status, ms in results if method == "POST"
            ] == [201, 200, 413, 413, 409, 200]
            first = (
                admin_app.state.ipc.projects_dir
                / "proj_001"
                / "attachments"
                / "first.txt"
            )
            assert first.read_bytes() == b"ok"
        finally:
            server.should_exit = True
            thread.join(10)
            print("HTTP timings (ms):", results)
            assert not thread.is_alive()
