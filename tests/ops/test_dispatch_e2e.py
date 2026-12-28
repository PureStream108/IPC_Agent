from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from backend.api.ops_agent import get_ops_service
from backend.competition.conversation import ToolCall, Turn
from backend.ops.dispatch import (
    DispatchConflict,
    DispatchService,
    DispatchStale,
    prepare_confirmation,
)
from backend.projects import store as project_store

pytestmark = pytest.mark.postgres


def _items(*titles: str, priority: int = 0) -> list[dict]:
    return [
        {
            "item_key": f"item-{index}",
            "title": title,
            "goal": f"Goal for {title}",
            "category": "misc",
            "priority": priority,
        }
        for index, title in enumerate(titles, 1)
    ]


def _configure_mock(client) -> None:
    response = client.put(
        "/api/ops/config",
        json={
            "api_format": "mock",
            "api_key": "ops-secret-key",
            "base_url": "https://llm.invalid/v1",
            "model": "ops-model",
        },
    )
    assert response.status_code == 200, response.text


def _stub_orchestrator(state, monkeypatch):
    orchestrator = state.orchestrator
    assert orchestrator is not None
    started: list[str] = []
    monkeypatch.setattr(orchestrator, "_tick", lambda: None)
    monkeypatch.setattr(orchestrator, "_drain_pending_projects", lambda: None)
    monkeypatch.setattr(orchestrator, "wake", lambda: None)
    monkeypatch.setattr(
        orchestrator,
        "start_project_async",
        lambda project_id: started.append(project_id),
    )
    return orchestrator, started


def _project_count(state) -> int:
    with state.db.connect() as connection:
        return int(connection.execute("SELECT COUNT(*) AS n FROM projects").fetchone()["n"])


def _new_session(state, title: str) -> str:
    return get_ops_service(state).store.create_session(title)["id"]


def test_chat_confirmation_creates_and_queues_one_project_once(client, monkeypatch):
    _configure_mock(client)
    state = client.app.state.ipc
    _orchestrator, started = _stub_orchestrator(state, monkeypatch)
    item = {
        "item_key": "web-1",
        "title": "Chat task",
        "goal": "Solve the chat task",
        "category": "web",
        "priority": 3,
    }

    class ChatAdapter:
        instances = []

        def __init__(self, *args, **kwargs):
            self.calls = 0
            self.seen = []
            self.tool_names = []
            ChatAdapter.instances.append(self)

        def turn(self, messages, system, tools, emit, cancel):
            self.seen.append(list(messages))
            self.tool_names = [tool["name"] for tool in tools]
            self.calls += 1
            if self.calls == 1:
                turn = Turn(
                    [{"role": "assistant", "tool_calls": [{"id": "dispatch-1"}]}],
                    [
                        ToolCall(
                            "dispatch-1",
                            "propose_project_dispatch",
                            {"items": [item], "mode": "queue"},
                        )
                    ],
                    "",
                )
            else:
                payloads = [
                    json.loads(message["content"])
                    for message in messages
                    if message.get("role") == "tool"
                ]
                payload = payloads[-1]
                dispatch = payload.get("dispatch", payload)
                text = (
                    f"分发预览已生成，请确认：{dispatch['id']}，"
                    f"digest {dispatch['preview_digest']}。"
                )
                turn = Turn([{"role": "assistant", "content": text}], [], text)
            emit(turn.text)
            return turn

        def tool_result(self, call, output):
            return {
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(output, ensure_ascii=False),
            }

    monkeypatch.setattr("backend.ops.agent_bridge.ConversationAdapter", ChatAdapter)
    first = client.post("/api/ops/chat", json={"message": "请拆分任务并预览"})
    assert first.status_code == 200, first.text
    body = first.json()
    session_id = body["session_id"]
    dispatch = body["dispatch"]
    assert dispatch["status"] == "pending"
    assert dispatch["preview_version"] == 1
    assert dispatch["preview_message_id"] is not None
    assert len(ChatAdapter.instances) == 1
    assert ChatAdapter.instances[0].calls == 2
    names = ChatAdapter.instances[0].tool_names
    assert "propose_project_dispatch" in names
    assert "project_create" in names
    assert client.cookies.get("ipc_workspace")
    assert _project_count(state) == 0
    with state.db.connect() as connection:
        row = connection.execute(
            "SELECT status, preview_message_id FROM ops_dispatches WHERE id = %s",
            (dispatch["id"],),
        ).fetchone()
        assert row["status"] == "pending"
        assistant_id = connection.execute(
            "SELECT id FROM messages WHERE session_id = %s AND role = 'assistant' "
            "ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()["id"]
        assert int(row["preview_message_id"]) == int(assistant_id)

    second = client.post("/api/ops/chat", json={"session_id": session_id, "message": "确认"})
    assert second.status_code == 200, second.text
    confirmed = second.json()
    assert confirmed["confirmed"] is True
    assert confirmed["duplicate"] is False
    assert len(confirmed["projects"]) == 1
    assert confirmed["queued"] == confirmed["projects"]
    project_id = confirmed["projects"][0]
    assert started == [project_id]
    assert len(ChatAdapter.instances) == 1
    assert ChatAdapter.instances[0].calls == 2
    with state.db.connect() as connection:
        row = connection.execute(
            "SELECT title, status, queued_at, priority FROM projects WHERE id = %s",
            (project_id,),
        ).fetchone()
        assert row["title"] == "Chat task"
        assert row["status"] == "created"
        assert row["queued_at"] is not None
        assert int(row["priority"]) == 3
        linked = connection.execute(
            "SELECT project_id FROM ops_dispatch_items "
            "WHERE dispatch_id = %s AND item_key = 'web-1'",
            (dispatch["id"],),
        ).fetchone()
        assert linked["project_id"] == project_id
        session_link = connection.execute(
            "SELECT COUNT(*) AS n FROM session_projects "
            "WHERE session_id = %s AND project_id = %s",
            (session_id, project_id),
        ).fetchone()["n"]
        assert int(session_link) == 1

    third = client.post("/api/ops/chat", json={"session_id": session_id, "message": "确认"})
    assert third.status_code == 200, third.text
    duplicate = third.json()
    assert duplicate["confirmed"] is True
    assert duplicate["duplicate"] is True
    assert _project_count(state) == 1
    assert len(ChatAdapter.instances) == 1
    assert ChatAdapter.instances[0].calls == 2


def test_preview_changes_and_stale_references_need_fresh_exact_confirmation(
    client, monkeypatch
):
    state = client.app.state.ipc
    _orchestrator, started = _stub_orchestrator(state, monkeypatch)
    owner = "owner-a"
    session_id = _new_session(state, "Preview versions")
    dispatch = DispatchService(state)
    store = get_ops_service(state).store

    v1 = dispatch.propose(session_id, owner, _items("Old task"))
    assert v1["preview_version"] == 1
    msg1 = store.append_message(
        session_id, "assistant", f"分发预览 {v1['id']} {v1['preview_digest']}"
    )
    bound = dispatch.bind_latest_preview(session_id, msg1["id"], msg1["content"])
    assert bound is not None
    assert int(bound["preview_message_id"]) == int(msg1["id"])

    question = prepare_confirmation(
        state, "确认吗？", session_id, owner=owner, last_assistant_message_id=msg1["id"]
    )
    assert question["decision"] == "not_confirmation"
    assert _project_count(state) == 0

    v2 = dispatch.propose(session_id, owner, _items("New task A", "New task B"))
    assert v2["preview_version"] == 2
    assert v2["superseded"] is True
    assert v2["preview_message_id"] is None
    assert dispatch.get(v1["id"], owner=owner)["status"] == "superseded"

    stale = prepare_confirmation(
        state, "确认", session_id, owner=owner, last_assistant_message_id=msg1["id"]
    )
    assert stale["decision"] == "not_confirmation"
    msg2 = store.append_message(session_id, "assistant", "分发预览已生成，请确认。")
    generic = prepare_confirmation(
        state, "确认", session_id, owner=owner, last_assistant_message_id=msg2["id"]
    )
    assert generic["decision"] == "not_confirmation"
    assert _project_count(state) == 0

    with pytest.raises(DispatchStale):
        dispatch.confirm_message(session_id, v2["id"], owner=owner, digest="0" * 64)
    with pytest.raises(DispatchStale):
        dispatch.confirm_message(session_id, v2["id"], owner=owner, preview_version=1)
    with pytest.raises(DispatchConflict):
        dispatch.confirm_message(session_id, v1["id"], owner=owner)
    assert _project_count(state) == 0

    msg3 = store.append_message(
        session_id,
        "assistant",
        f"分发预览 {v2['id']} digest {v2['preview_digest'][:12]}，请确认。",
    )
    user_msg = store.append_message(session_id, "user", "确认")
    confirmed = prepare_confirmation(
        state,
        "确认",
        session_id,
        owner=owner,
        message_id=user_msg["id"],
        last_assistant_message_id=msg3["id"],
    )
    assert confirmed["decision"] == "confirmed"
    assert confirmed["duplicate"] is False
    assert confirmed["dispatch"]["id"] == v2["id"]
    assert len(confirmed["projects"]) == 2
    assert confirmed["queued"] == confirmed["projects"]
    assert started == confirmed["projects"]
    with state.db.connect() as connection:
        titles = {
            row["title"]
            for row in connection.execute("SELECT title FROM projects").fetchall()
        }
    assert titles == {"New task A", "New task B"}

    duplicate = dispatch.confirm_message(session_id, v2["id"], owner=owner)
    assert duplicate["duplicate"] is True
    assert duplicate["projects"] == confirmed["projects"]
    assert _project_count(state) == 2


def test_concurrent_confirmation_materializes_once(client, monkeypatch):
    state = client.app.state.ipc
    _orchestrator, started = _stub_orchestrator(state, monkeypatch)
    owner = "owner-race"
    session_id = _new_session(state, "Race")
    dispatch = DispatchService(state).propose(session_id, owner, _items("Race task"))

    def worker() -> dict:
        try:
            result = DispatchService(state).confirm_message(
                session_id, dispatch["id"], owner=owner
            )
            return {
                "ok": True,
                "duplicate": bool(result.get("duplicate")),
                "projects": list(result.get("projects") or []),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "duplicate": False,
                "projects": [],
                "error": f"{type(exc).__name__}: {exc}",
            }

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(worker) for _ in range(4)]
        results = [future.result() for future in futures]
    assert all(result["ok"] for result in results), results
    assert sum(1 for result in results if not result["duplicate"]) == 1, results
    assert _project_count(state) == 1
    with state.db.connect() as connection:
        row = connection.execute(
            "SELECT status FROM ops_dispatches WHERE id = %s", (dispatch["id"],)
        ).fetchone()
        assert row["status"] == "confirmed"
        items = connection.execute(
            "SELECT project_id FROM ops_dispatch_items WHERE dispatch_id = %s",
            (dispatch["id"],),
        ).fetchall()
        assert len(items) == 1 and items[0]["project_id"]
        project_id = items[0]["project_id"]
        links = connection.execute(
            "SELECT COUNT(*) AS n FROM session_projects WHERE session_id = %s",
            (session_id,),
        ).fetchone()["n"]
        assert int(links) == 1
    assert started == [project_id]


def test_dispatch_api_is_owner_scoped_and_rejection_blocks_creation(client, monkeypatch):
    state = client.app.state.ipc
    _orchestrator, started = _stub_orchestrator(state, monkeypatch)
    owner_a = "owner-a"
    session_id = _new_session(state, "Scoped dispatch")
    dispatch = DispatchService(state).propose(session_id, owner_a, _items("Scoped task"))
    listing = f"/api/ops/sessions/{session_id}/dispatches"
    detail = f"/api/ops/dispatches/{dispatch['id']}"
    reject = f"/api/ops/dispatches/{dispatch['id']}/reject"

    client.cookies.delete("ipc_workspace")
    assert client.get(listing).status_code == 403
    assert client.get(detail).status_code == 403
    assert client.post(reject, json={"reason": "no"}).status_code == 403

    client.cookies.set("ipc_workspace", "owner-b")
    assert client.get(listing).status_code == 403
    assert client.get(detail).status_code == 403
    assert client.post(reject, json={"reason": "no"}).status_code == 403

    client.cookies.set("ipc_workspace", owner_a)
    listed = client.get(listing)
    assert listed.status_code == 200, listed.text
    assert listed.json()["count"] == 1
    assert listed.json()["dispatches"][0]["id"] == dispatch["id"]
    fetched = client.get(detail)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["dispatch"]["status"] == "pending"

    rejected = client.post(reject, json={"reason": "not needed"})
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["dispatch"]["status"] == "rejected"
    again = client.post(reject, json={"reason": "not needed"})
    assert again.status_code == 200, again.text
    assert again.json()["dispatch"]["status"] == "rejected"

    store = get_ops_service(state).store
    message = store.append_message(session_id, "assistant", f"分发预览 {dispatch['id']}")
    result = prepare_confirmation(
        state,
        "确认",
        session_id,
        owner=owner_a,
        message_id=None,
        last_assistant_message_id=message["id"],
    )
    assert result["decision"] == "not_confirmation"
    assert _project_count(state) == 0
    assert started == []


def test_recovery_rebuilds_only_missing_projects(client, monkeypatch):
    state = client.app.state.ipc
    _orchestrator, started = _stub_orchestrator(state, monkeypatch)
    store = get_ops_service(state).store
    owner = "owner-recover"
    dispatch = DispatchService(state)

    sid_b = store.create_session("Recover B")["id"]
    b = dispatch.propose(sid_b, owner, _items("B one", "B two"))
    sid_c = store.create_session("Recover C")["id"]
    c = dispatch.propose(sid_c, owner, _items("C one", "C two"))
    sid_p = store.create_session("Recover P")["id"]
    p = dispatch.propose(sid_p, owner, _items("Pending only"))
    sid_r = store.create_session("Recover R")["id"]
    r = dispatch.propose(sid_r, owner, _items("Rejected only"))
    dispatch.reject(r["id"], session_id=sid_r, owner=owner, reason="no")
    sid_s = store.create_session("Recover S")["id"]
    s1 = dispatch.propose(sid_s, owner, _items("Superseded only"))
    s2 = dispatch.propose(sid_s, owner, _items("Superseded current"))
    assert s1["status"] == "pending"
    assert s2["preview_version"] == 2

    with state.db.connect() as connection:
        connection.execute(
            "UPDATE ops_dispatches SET status = 'confirmed', confirmed_at = now() WHERE id = %s",
            (b["id"],),
        )
        connection.execute(
            "UPDATE ops_dispatches SET status = 'confirmed', "
            "confirmed_at = now() + interval '1 second' WHERE id = %s",
            (c["id"],),
        )
        partial_pid = project_store.create_project(
            connection, "Partial existing", "origin", "goal", "misc"
        )
        connection.execute(
            "UPDATE ops_dispatch_items SET project_id = %s "
            "WHERE dispatch_id = %s AND item_key = 'item-1'",
            (partial_pid, c["id"]),
        )

    first = dispatch.recover()
    assert first["ok"] is True, first
    assert first["checked"] == 2
    assert first["errors"] == []
    assert len(first["projects_created"]) == 3
    expected_ids = {partial_pid, *first["projects_created"]}
    assert set(started) == expected_ids
    assert len(started) == 4
    assert len(first["enqueued"]) == 4
    assert set(first["enqueued"]) == expected_ids
    with state.db.connect() as connection:
        rows = connection.execute(
            "SELECT id, title, status, queued_at FROM projects"
        ).fetchall()
        assert len(rows) == 4
        assert {row["title"] for row in rows} == {
            "Partial existing",
            "B one",
            "B two",
            "C two",
        }
        assert all(row["queued_at"] is not None for row in rows)
        for confirmed_dispatch in (b, c):
            item_rows = connection.execute(
                "SELECT item_key, project_id FROM ops_dispatch_items "
                "WHERE dispatch_id = %s ORDER BY item_key",
                (confirmed_dispatch["id"],),
            ).fetchall()
            assert len(item_rows) == 2
            assert all(item["project_id"] for item in item_rows)
        partial_link = connection.execute(
            "SELECT project_id FROM ops_dispatch_items "
            "WHERE dispatch_id = %s AND item_key = 'item-1'",
            (c["id"],),
        ).fetchone()["project_id"]
        assert partial_link == partial_pid
        statuses = {
            row["id"]: row["status"]
            for row in connection.execute(
                "SELECT id, status FROM ops_dispatches WHERE id = ANY(%s)",
                ([p["id"], r["id"], s1["id"], s2["id"]],),
            ).fetchall()
        }
        assert statuses == {
            p["id"]: "pending",
            r["id"]: "rejected",
            s1["id"]: "superseded",
            s2["id"]: "pending",
        }

    second = dispatch.recover()
    assert second["ok"] is True, second
    assert second["checked"] == 2
    assert second["errors"] == []
    assert second["projects_created"] == []
    assert _project_count(state) == 4
    assert set(started) == expected_ids


def test_ops_management_routes_cover_projects_queue_and_settings(client, monkeypatch):
    state = client.app.state.ipc
    orchestrator, started = _stub_orchestrator(state, monkeypatch)
    control_calls: list[tuple[str, str]] = []

    def pause(project_id):
        control_calls.append(("pause", project_id))
        with state.db.connect() as connection:
            project_store.set_status(connection, project_id, "stopped")
            project_store.set_runtime_phase(connection, project_id, "paused")
        return {"project_id": project_id, "status": "stopped", "phase": "paused"}

    def stop(project_id):
        control_calls.append(("stop", project_id))
        with state.db.connect() as connection:
            project_store.set_status(connection, project_id, "stopped")
            project_store.set_runtime_phase(connection, project_id, "stopped")
        return {"project_id": project_id, "status": "stopped", "phase": "stopped"}

    def requeue(project_id):
        control_calls.append(("requeue", project_id))
        with state.db.connect() as connection:
            project_store.set_status(connection, project_id, "stopped")
        return {"project_id": project_id, "status": "stopped"}

    monkeypatch.setattr(orchestrator, "pause_project", pause)
    monkeypatch.setattr(orchestrator, "stop_project", stop)
    monkeypatch.setattr(orchestrator, "requeue_project", requeue)

    payload = {
        "title": "API task",
        "origin": "manual",
        "goal": "solve the task",
        "category": "web",
        "priority": 5,
        "tags": ["alpha"],
    }
    client.cookies.delete("ipc_workspace")
    assert client.get("/api/ops/projects").status_code == 403
    assert client.post("/api/ops/projects", json=payload).status_code == 403
    assert client.get("/api/ops/settings").status_code == 403
    client.cookies.set("ipc_workspace", "api-owner")

    invalid = client.post("/api/ops/projects", json={"title": "missing fields"})
    assert invalid.status_code == 400, invalid.text
    assert invalid.json()["ok"] is False

    created = client.post("/api/ops/projects", json=payload)
    assert created.status_code == 200, created.text
    project = created.json()["project"]
    project_id = project["id"]
    assert project["tags"] == ["alpha"]
    assert project["priority"] == 5
    assert project["status"] == "created"
    assert project["queued"] is False

    listed = client.get("/api/ops/projects?tag=alpha")
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["projects"]] == [project_id]
    assert listed.json()["total"] == 1
    detail = client.get(f"/api/ops/projects/{project_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["project"]["id"] == project_id
    assert client.get("/api/ops/projects/proj_missing").status_code == 404

    tags = client.patch(
        f"/api/ops/projects/{project_id}/tags", json={"tags": ["beta"]}
    )
    assert tags.status_code == 200, tags.text
    assert tags.json()["project"]["tags"] == ["beta"]
    assert [
        item["id"]
        for item in client.get("/api/ops/projects?group=beta").json()["projects"]
    ] == [project_id]
    too_many = client.patch(
        f"/api/ops/projects/{project_id}/tags",
        json={"tags": [f"tag-{index}" for index in range(25)]},
    )
    assert too_many.status_code == 400, too_many.text

    priority = client.patch(
        f"/api/ops/projects/{project_id}/priority", json={"priority": 9}
    )
    assert priority.status_code == 200, priority.text
    assert priority.json()["priority"] == 9
    assert priority.json()["runtime"]["priority"] == 9
    assert (
        client.patch(
            f"/api/ops/projects/{project_id}/priority", json={"priority": 101}
        ).status_code
        == 400
    )
    assert (
        client.patch(
            f"/api/ops/projects/{project_id}/priority", json={"priority": -101}
        ).status_code
        == 400
    )

    enqueued = client.post(f"/api/ops/projects/{project_id}/enqueue")
    assert enqueued.status_code == 200, enqueued.text
    assert enqueued.json()["queued"] is True
    assert started == [project_id]
    with state.db.connect() as connection:
        row = project_store.get_project_row(connection, project_id)
        assert row["queued_at"] is not None
    queue = client.get("/api/ops/queue")
    assert queue.status_code == 200, queue.text
    assert [entry["project_id"] for entry in queue.json()["queue"]] == [project_id]

    members = client.get(f"/api/ops/projects/{project_id}/members")
    assert members.status_code == 200, members.text
    assert members.json()["project_id"] == project_id
    assert "members" in members.json() and "concurrency" in members.json()
    logs = client.get(f"/api/ops/projects/{project_id}/logs?kind=project&limit=20")
    assert logs.status_code == 200, logs.text
    assert logs.json()["ok"] is True
    assert isinstance(logs.json()["entries"], list)
    artifacts = client.get(f"/api/ops/projects/{project_id}/artifacts?limit=20")
    assert artifacts.status_code == 200, artifacts.text
    assert artifacts.json()["ok"] is True
    assert isinstance(artifacts.json()["files"], list)

    paused = client.post(f"/api/ops/projects/{project_id}/pause")
    assert paused.status_code == 200, paused.text
    assert paused.json()["runtime"]["status"] == "stopped"
    resumed = client.post(f"/api/ops/projects/{project_id}/resume")
    assert resumed.status_code == 200, resumed.text
    assert started == [project_id, project_id]
    stopped = client.post(f"/api/ops/projects/{project_id}/stop")
    assert stopped.status_code == 200, stopped.text
    requeued = client.post(f"/api/ops/projects/{project_id}/requeue")
    assert requeued.status_code == 200, requeued.text
    assert control_calls == [
        ("pause", project_id),
        ("stop", project_id),
        ("requeue", project_id),
    ]

    with state.db.connect() as connection:
        project_store.set_status(connection, project_id, "running")
    conflict = client.post(f"/api/ops/projects/{project_id}/enqueue")
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["ok"] is False

    settings = client.get("/api/ops/settings")
    assert settings.status_code == 200, settings.text
    assert "worker_capacity" in settings.json()["settings"]["runtime"]
    updated = client.patch("/api/ops/settings", json={"worker_capacity": 3})
    assert updated.status_code == 200, updated.text
    assert updated.json()["settings"]["runtime"]["worker_capacity"] == 3
    assert "worker_capacity" in updated.json()["changed"]
    assert int(state.config.runtime.worker_capacity) == 3
    bad_settings = client.patch("/api/ops/settings", json={"worker_capacity": 99})
    assert bad_settings.status_code == 400, bad_settings.text
    assert client.patch("/api/ops/settings", json={}).status_code == 400

    workspace_session = get_ops_service(state).store.create_session("Workspace")["id"]
    workspace = client.get(f"/api/ops/workspace?session_id={workspace_session}")
    assert workspace.status_code == 200, workspace.text
    assert workspace.json()["files"] == []
    assert client.get("/api/ops/workspace?session_id=bad").status_code == 400

    audit = client.get(
        f"/api/ops/audit?target_type=project&target_id={project_id}&limit=50"
    )
    assert audit.status_code == 200, audit.text
    actions = {entry["action"] for entry in audit.json()["entries"]}
    assert {
        "project_created",
        "project_tags_updated",
        "project_priority_changed",
        "project_enqueued",
        "project_paused",
        "project_resumed",
        "project_stopped",
        "project_requeued",
    } <= actions
