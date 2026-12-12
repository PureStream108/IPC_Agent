from types import SimpleNamespace
from contextlib import nullcontext

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import graph
from backend.blackboard.models import ProjectDetail


@pytest.mark.parametrize(
    "status,verified",
    [("running", None), ("failed", None), ("solved", "t2"), ("solved", None)],
)
def test_legacy_exports(monkeypatch, status, verified):
    app = FastAPI()
    app.include_router(graph.router)
    app.state.ipc = SimpleNamespace(db=SimpleNamespace(connect=nullcontext))
    detail = ProjectDetail.model_validate(
        dict(
            project=dict(
                id="p",
                title="A",
                category="misc",
                status=status,
                created_at="t1",
                updated_at="t3",
                flag_verified_at=verified,
            ),
            facts=[],
            intents=[],
            hints=[],
            agents=[],
            agent_links=[],
            attachments=[],
        )
    )
    monkeypatch.setattr(graph.graph_store, "project_detail", lambda *_: detail)
    with TestClient(app) as client:
        start = "/projects/p/"
        events = [
            dict(
                ts="t1",
                kind="project_created",
                label="A",
                detail="category=misc",
                order=0,
            )
        ]
        text = "[t1] PROJECT_CREATED A\n  category=misc\n"
        if status == "solved":
            events.append(
                dict(ts=verified or "t3", kind="solved", label="A", detail="", order=5)
            )
            text += f"[{verified or 't3'}] SOLVED A\n"
        for path, expected in [
            ("replay", {"events": events}),
            ("export?format=timeline", text),
            (
                "export",
                "project:\n  title: A\n  category: misc\n  origin: ''\n  goal: ''\nfacts: []\n",
            ),
        ]:
            response = client.get(start + path)
            assert response.status_code == 200
            assert (response.json() if path == "replay" else response.text) == expected
