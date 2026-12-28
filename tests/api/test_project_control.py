from __future__ import annotations

import time

import pytest

pytestmark = pytest.mark.postgres


def _create_project(client, title="Control"):
    response = client.post(
        "/projects",
        json={"title": title, "origin": "o", "goal": "g", "category": "web"},
    )
    assert response.status_code == 201
    return response.json()["project"]["id"]


def _stub_startup(client, monkeypatch):
    orchestrator = client.app.state.ipc.orchestrator
    monkeypatch.setattr(orchestrator.projects, "start_challenge_env", lambda _pid: None)
    monkeypatch.setattr(orchestrator.resources, "preflight_project", lambda _pid: None)
    monkeypatch.setattr(orchestrator, "_ensure_curator", lambda _pid: None)
    monkeypatch.setattr(orchestrator, "_dispatch_project", lambda _pid: 0)
    return orchestrator


def _wait_ready(orchestrator, project_id, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        runtime = orchestrator.runtime_status(project_id)
        if runtime["status"] == "running" and runtime["phase"] == "ready":
            return runtime
        time.sleep(0.05)
    raise AssertionError(
        f"project {project_id} did not reach ready: {orchestrator.runtime_status(project_id)}"
    )


def test_project_control_http_lifecycle(client, monkeypatch):
    orchestrator = _stub_startup(client, monkeypatch)
    pid = _create_project(client)
    other = _create_project(client, "Other")

    started = client.post(f"/projects/{pid}/start")
    assert started.status_code == 200
    assert started.json()["project_id"] == pid
    _wait_ready(orchestrator, pid)
    detail = client.get(f"/projects/{pid}").json()
    assert detail["project"]["status"] == "running"
    assert detail["ownership"]["ownership"] == "standalone"
    assert detail["ownership"]["run_id"] == ""

    paused = client.post(f"/projects/{pid}/pause")
    assert paused.status_code == 200
    assert paused.json()["status"] == "stopped"
    assert paused.json()["phase"] == "paused"
    assert client.get(f"/projects/{pid}").json()["project"]["runtime_phase"] == "paused"

    resumed = client.post(f"/projects/{pid}/resume")
    assert resumed.status_code == 200
    _wait_ready(orchestrator, pid)

    conflict = client.post(f"/projects/{pid}/reopen")
    assert conflict.status_code == 409
    assert "already running" in conflict.json()["detail"]

    stopped = client.post(f"/projects/{pid}/stop")
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "stopped"
    assert stopped.json()["phase"] == "stopped"

    reopened = client.post(f"/projects/{pid}/reopen")
    assert reopened.status_code == 200
    assert reopened.json()["project_id"] == pid
    _wait_ready(orchestrator, pid)

    assert client.post(f"/projects/{other}/stop").status_code == 200
    stopped_all = client.post("/projects/stop-all")
    assert stopped_all.status_code == 200
    assert stopped_all.json() == {"stopped": [pid], "stopped_runs": []}
    assert orchestrator.runtime_status(pid)["status"] == "stopped"
    assert orchestrator.runtime_status(other)["status"] == "stopped"


def test_ops_project_control_http_lifecycle(client, monkeypatch):
    orchestrator = _stub_startup(client, monkeypatch)
    pid = _create_project(client, "Ops control")

    unauthorized = client.post(f"/api/ops/projects/{pid}/enqueue")
    assert unauthorized.status_code == 403
    client.cookies.set("ipc_workspace", "ops-console-test")

    enqueued = client.post(f"/api/ops/projects/{pid}/enqueue")
    assert enqueued.status_code == 200
    assert enqueued.json()["ok"] is True
    assert enqueued.json()["queued"] is True
    _wait_ready(orchestrator, pid)

    paused = client.post(f"/api/ops/projects/{pid}/pause")
    assert paused.status_code == 200
    assert paused.json()["runtime"]["status"] == "stopped"
    assert paused.json()["runtime"]["phase"] == "paused"

    resumed = client.post(f"/api/ops/projects/{pid}/resume")
    assert resumed.status_code == 200
    _wait_ready(orchestrator, pid)

    stopped = client.post(f"/api/ops/projects/{pid}/stop")
    assert stopped.status_code == 200
    assert stopped.json()["runtime"]["status"] == "stopped"

    requeued = client.post(f"/api/ops/projects/{pid}/requeue")
    assert requeued.status_code == 200
    _wait_ready(orchestrator, pid)

    assert client.post(f"/api/ops/projects/{pid}/pause").status_code == 200

