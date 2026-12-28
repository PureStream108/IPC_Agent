from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.deps import get_state
from backend.api.platform_skills import router
from backend.ops import platform_docs
from backend.platform_skills.errors import (
    PlatformSkillConflict,
    PlatformSkillForbidden,
    PlatformSkillNotFound,
    PlatformSkillUnavailable,
    PlatformSkillValidationError,
)
from backend.platform_skills.service import (
    MemoryPlatformSkillRepository,
    PlatformSkillService,
    service_for_state,
)
from backend.platform_skills.tools import (
    execute_platform_skill_tool,
    platform_skill_tool_definitions,
)

SESSION_A = "ops_" + "a" * 16
SESSION_B = "ops_" + "b" * 16
OWNER_A = "a" * 32
OWNER_B = "b" * 32
ROOT = "/api/ops/platform-skills"


@pytest.fixture
def docs_root(tmp_path, monkeypatch):
    root = tmp_path / "platform"
    (root / "alpha").mkdir(parents=True)
    (root / "alpha" / "SKILL.md").write_text(
        "---\nname: Alpha\ndescription: Alpha guide\n---\n# Alpha\n\nSteps",
        encoding="utf-8",
    )
    (root / "alpha" / "adapter.py").write_text("raise RuntimeError('unused')", encoding="utf-8")
    monkeypatch.setattr(platform_docs, "_ROOT", root.resolve())
    return root


@pytest.fixture
def sessions():
    known = {SESSION_A, SESSION_B}

    def check(session_id):
        return {"id": session_id} if session_id in known else None

    return check


@pytest.fixture
def service(tmp_path, docs_root, sessions):
    return PlatformSkillService(
        repository=MemoryPlatformSkillRepository(),
        ops_root=tmp_path / "ops",
        session_checker=sessions,
    )


def test_builtin_docs_are_runtime_discovered_and_never_executed(service, docs_root):
    assert service.list_skills() == [
        {"id": "alpha", "name": "Alpha", "description": "Alpha guide"}
    ]
    assert service.get_skill("alpha")["content"] == "# Alpha\n\nSteps"

    (docs_root / "beta").mkdir()
    (docs_root / "beta" / "SKILL.md").write_text(
        "---\nname: Beta\ndescription: Beta guide\n---\nBody", encoding="utf-8"
    )
    assert [item["id"] for item in service.list_skills()] == ["alpha", "beta"]
    assert service.refresh() == {"refreshed": 2}

    with pytest.raises(PlatformSkillNotFound):
        service.get_skill("../alpha")


def test_repository_platform_docs_have_frontmatter_and_content():
    ids = {item["id"] for item in platform_docs.platform_documents()}
    expected = {"gzctf", "ichunqiu", "nestctf", "ret2shell", "tsecbench", "xctf"}
    assert expected <= ids
    for key in expected:
        doc = platform_docs.platform_document(key)
        assert doc["name"] and doc["description"]
        assert not doc["content"].lstrip().startswith("---")
        assert "##" in doc["content"]


def test_draft_is_workspace_scoped_and_publish_is_owner_scoped(service, tmp_path):
    draft = service.write_draft(
        OWNER_A,
        SESSION_A,
        "acme",
        "---\nname: Acme\ndescription: Acme guide\n---\n# Acme\n\nUse it.",
    )
    draft_path = (
        tmp_path / "ops" / "workspace" / "sessions" / SESSION_A
        / "platform-skills" / "acme" / "SKILL.md"
    )
    assert draft_path.read_text(encoding="utf-8").startswith("---\nname: Acme")
    assert draft["name"] == "Acme"
    assert draft["content"] == "# Acme\n\nUse it."

    with pytest.raises(PlatformSkillForbidden):
        service.read_draft(OWNER_B, SESSION_A, "acme")
    with pytest.raises(PlatformSkillForbidden):
        service.write_draft(OWNER_B, SESSION_A, "acme", "intrusion")
    assert service.list_skills(owner=OWNER_A) == [
        {"id": "alpha", "name": "Alpha", "description": "Alpha guide"}
    ]

    published = service.publish_draft(OWNER_A, SESSION_A, "acme")
    assert published["published"] is True
    assert [item["id"] for item in service.list_skills(owner=OWNER_A)] == ["acme", "alpha"]
    assert [item["id"] for item in service.list_skills(owner=OWNER_B)] == ["alpha"]

    reused = service.get_skill("acme", owner=OWNER_A)
    assert reused["content"] == "# Acme\n\nUse it."
    assert reused["description"] == "Acme guide"
    with pytest.raises(PlatformSkillNotFound):
        service.get_skill("acme", owner=OWNER_B)
    assert not (tmp_path / "ops" / "workspace" / "sessions" / SESSION_B).exists()


def test_republish_updates_and_delete_only_removes_personal_skill(service):
    service.write_draft(OWNER_A, SESSION_A, "acme", "first body")
    first = service.publish_draft(OWNER_A, SESSION_A, "acme")
    service.write_draft(OWNER_A, SESSION_A, "acme", "second body")
    second = service.publish_draft(OWNER_A, SESSION_A, "acme")
    assert first["digest"] != second["digest"]
    assert service.get_skill("acme", owner=OWNER_A)["content"] == "second body"

    assert service.delete_personal(OWNER_A, "acme") == {"deleted": True, "skill_id": "acme"}
    with pytest.raises(PlatformSkillNotFound):
        service.get_skill("acme", owner=OWNER_A)
    with pytest.raises(PlatformSkillNotFound):
        service.delete_personal(OWNER_A, "acme")
    with pytest.raises(PlatformSkillNotFound):
        service.delete_personal(OWNER_A, "alpha")
    assert service.get_skill("alpha")["name"] == "Alpha"


def test_validation_and_permission_errors(tmp_path, docs_root, sessions):
    service = PlatformSkillService(
        repository=MemoryPlatformSkillRepository(),
        ops_root=tmp_path / "ops",
        session_checker=sessions,
    )
    with pytest.raises(PlatformSkillForbidden):
        service.write_draft("", SESSION_A, "acme", "body")
    with pytest.raises(PlatformSkillValidationError):
        service.write_draft(OWNER_A, "bad-session", "acme", "body")
    with pytest.raises(PlatformSkillNotFound):
        service.write_draft(OWNER_A, "ops_" + "c" * 16, "acme", "body")
    with pytest.raises(PlatformSkillValidationError):
        service.write_draft(OWNER_A, SESSION_A, "Bad Id", "body")
    with pytest.raises(PlatformSkillValidationError):
        service.write_draft(OWNER_A, SESSION_A, "acme", "   ")
    with pytest.raises(PlatformSkillValidationError):
        service.write_draft(OWNER_A, SESSION_A, "acme", "x" * (256 * 1024 + 1))
    with pytest.raises(PlatformSkillConflict):
        service.write_draft(OWNER_A, SESSION_A, "alpha", "body")

    service.write_draft(OWNER_A, SESSION_A, "heading", "# Only heading")
    with pytest.raises(PlatformSkillValidationError):
        service.publish_draft(OWNER_A, SESSION_A, "heading")

    def broken(session_id):
        raise RuntimeError("store offline")

    offline = PlatformSkillService(
        repository=MemoryPlatformSkillRepository(),
        ops_root=tmp_path / "ops",
        session_checker=broken,
    )
    with pytest.raises(PlatformSkillUnavailable):
        offline.write_draft(OWNER_A, SESSION_A, "acme", "body")
    with pytest.raises(PlatformSkillUnavailable):
        PlatformSkillService().write_draft(OWNER_A, SESSION_A, "acme", "body")


def test_tools_expose_documents_only(service):
    state = SimpleNamespace(platform_skill_service=service)
    names = {item["name"] for item in platform_skill_tool_definitions()}
    assert names == {
        "platform_skill_list",
        "platform_skill_read",
        "platform_skill_refresh",
        "platform_skill_draft_write",
        "platform_skill_draft_read",
        "platform_skill_draft_publish",
        "platform_skill_delete",
    }
    written = execute_platform_skill_tool(
        "platform_skill_draft_write",
        {"skill_id": "acme", "content": "Acme reference"},
        state=state,
        session_id=SESSION_A,
        owner=OWNER_A,
    )
    assert written["ok"] is True
    assert written["draft"]["content"] == "Acme reference"
    published = execute_platform_skill_tool(
        "platform_skill_draft_publish",
        {"skill_id": "acme"},
        state=state,
        session_id=SESSION_A,
        owner=OWNER_A,
    )
    assert published["ok"] is True and published["published"]["published"] is True
    read = execute_platform_skill_tool(
        "platform_skill_read",
        {"skill_id": "acme"},
        state=state,
        owner=OWNER_A,
    )
    assert read["ok"] is True and read["skill"]["content"] == "Acme reference"
    missing = execute_platform_skill_tool(
        "platform_skill_read", {}, state=state, owner=OWNER_A
    )
    assert missing["ok"] is False and missing["status"] == 422
    assert execute_platform_skill_tool(
        "platform_skill_execute", {}, state=state, owner=OWNER_A
    ) is None


def test_service_for_state_contract(tmp_path, docs_root):
    cached = SimpleNamespace()
    assert service_for_state(SimpleNamespace(platform_skill_service=cached)) is cached

    store = SimpleNamespace(root=tmp_path / "ops", get_session=lambda sid: {"id": sid})
    state = SimpleNamespace(
        db=object(), ops_agent_service=SimpleNamespace(store=store)
    )
    service = service_for_state(state)
    assert state.platform_skill_service is service
    assert service_for_state(state) is service
    assert service.write_draft(OWNER_A, SESSION_A, "acme", "body")["content"] == "body"


@pytest.fixture
def api(service):
    state = SimpleNamespace(platform_skill_service=service)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_state] = lambda: state
    return TestClient(app)


def test_http_api_lifecycle_and_owner_cookie(api, tmp_path):
    content = "---\nname: Acme\ndescription: Acme guide\n---\n# Acme\n\nUse it."
    assert api.get(ROOT).json()["skills"] == [
        {"id": "alpha", "name": "Alpha", "description": "Alpha guide"}
    ]

    response = api.post(
        ROOT + "/drafts",
        json={"session_id": SESSION_A, "skill_id": "acme", "content": content},
    )
    assert response.status_code == 200
    assert response.json()["content"] == "# Acme\n\nUse it."
    assert api.cookies.get("ipc_workspace")

    assert api.get(ROOT, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert api.post(
        ROOT + "/drafts",
        json={"session_id": "ops_" + "c" * 16, "skill_id": "acme", "content": content},
    ).status_code == 404
    assert api.post(
        ROOT + "/drafts",
        json={
            "session_id": SESSION_A,
            "skill_id": "acme",
            "content": content,
            "adapter": "print('no')",
        },
    ).status_code == 422
    assert api.post(
        ROOT + "/drafts",
        json={"session_id": SESSION_A, "skill_id": "../escape", "content": "x"},
    ).status_code == 422
    assert api.post(
        ROOT + "/drafts",
        json={"session_id": SESSION_A, "skill_id": "alpha", "content": "x"},
    ).status_code == 409

    response = api.put(
        ROOT + "/drafts/acme",
        json={"session_id": SESSION_A, "content": content + "\nMore."},
    )
    assert response.status_code == 200
    assert response.json()["content"].endswith("More.")
    assert api.get(
        ROOT + "/drafts/acme", params={"session_id": SESSION_A}
    ).json()["skill_id"] == "acme"

    published = api.post(ROOT + "/drafts/acme/publish", json={"session_id": SESSION_A})
    assert published.status_code == 200 and published.json()["published"] is True
    assert [item["id"] for item in api.get(ROOT).json()["skills"]] == ["acme", "alpha"]
    assert api.get(ROOT + "/acme").json()["content"] == "# Acme\n\nUse it.\nMore."

    other = TestClient(api.app)
    assert [item["id"] for item in other.get(ROOT).json()["skills"]] == ["alpha"]
    assert other.get(ROOT + "/acme").status_code == 404
    assert other.get(
        ROOT + "/drafts/acme", params={"session_id": SESSION_A}
    ).status_code == 403

    deleted = api.delete(ROOT + "/acme")
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    assert api.delete(ROOT + "/acme").status_code == 404
    assert [item["id"] for item in api.get(ROOT).json()["skills"]] == ["alpha"]
    assert api.post(ROOT + "/acme/validate", json={}).status_code == 404
    assert api.post(ROOT + "/acme/preview", json={}).status_code == 404
