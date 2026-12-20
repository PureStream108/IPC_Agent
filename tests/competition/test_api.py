"""HTTP API surface and competition platform adapters.

The API section drives the FastAPI app through TestClient, with the platform
list/submit calls stubbed at the network boundary. The adapter section pins
the competition-side platform contract (bridge, fixture and local platforms)
with stubs, so no section needs credentials or a live platform.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient

from backend.competition.fixture import FixturePlatform
from backend.competition.local import LocalPlatform
from backend.competition.platform import CompetitionPlatform
from backend.competition.service import (
    CompetitionService,
    _safe_member_config,
    _select_discovered,
    _selected_external_ids,
)
from backend.ops.presets import GZCTFWorkflowInput, workflow_templates
from backend.platform.adapter import PlatformAdapter
from backend.platform.mapping import PlatformChallenge
from backend.server.app import create_app
from tests.support.auth import setup_test_auth
from tests.support.competition import fixture_spec
from tests.support.config import write_mock_config


@pytest.fixture
def client(tmp_path, monkeypatch):
    config_dir = write_mock_config(tmp_path / "config")
    monkeypatch.setenv("IPC_ROOT", str(tmp_path))
    app = create_app(root=tmp_path)
    with TestClient(app) as test_client:
        setup_test_auth(test_client)
        state = test_client.app.state.ipc
        state.config_dir = config_dir
        state.reload_config()
        state.competition.shutdown()
        yield test_client


def workflow():
    return {
        "name": "Fixture CTF",
        "competition_id": "game-1",
        "team_id": "team-1",
        "remote_instance_limit": 0,
        "challenges": {
            "list_url": "http://127.0.0.1:9000/challenges",
            "list_path": "data",
            "id_field": "id",
            "title_field": "name",
            "category_field": "category",
            "description_field": "description",
            "attachments_field": "files",
        },
        "submit": {
            "url": "http://127.0.0.1:9000/challenges/{{external_id}}/submit",
            "json_template": {"flag": "{{flag}}"},
            "success_statuses": [200],
            "success_path": "correct",
            "success_values": [True],
            "wrong_values": [False],
        },
        "allow_private_networks": True,
    }


@pytest.mark.postgres
def test_competition_lifecycle_is_revisioned_and_idempotent(client, monkeypatch):
    class Response:
        status_code = 200
        headers: ClassVar[dict] = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "data": [{
                    "id": "web-1", "name": "Fixture Web", "category": "web",
                    "description": "controlled", "files": [],
                }]
            }

        def close(self):
            return None

    monkeypatch.setattr(
        "backend.ops.network._pinned_request",
        lambda method, url, **kwargs: Response(),
    )
    created = client.post("/api/ops/workflows", json={"workflow": workflow()})
    assert created.status_code == 201
    workflow_id = created.json()["id"]
    confirmed = client.post(
        f"/api/ops/workflows/{workflow_id}/confirm",
        json={"confirmation_phrase": f"CONFIRM WORKFLOW {workflow_id}"},
    )
    assert confirmed.status_code == 200

    preflight = client.post(f"/api/workflows/{workflow_id}/preflight")
    assert preflight.status_code == 200
    assert preflight.json()["challenge_count"] == 1

    started = client.post(
        f"/api/workflows/{workflow_id}/start",
        json={"idempotency_key": "api-lifecycle-start"},
    )
    assert started.status_code == 201
    snapshot = started.json()
    run_id = snapshot["run"]["id"]
    assert snapshot["run"]["status"] == "running"
    assert snapshot["capacity"]["total"] == 10
    assert len(client.get(f"/api/runs/{run_id}/members").json()["members"]) == 10
    observations = client.get(f"/api/runs/{run_id}/observations")
    assert observations.status_code == 200
    assert "observations" in observations.json()

    repeated = client.post(
        f"/api/workflows/{workflow_id}/start",
        json={"idempotency_key": "api-lifecycle-start"},
    )
    assert repeated.status_code == 201
    assert repeated.json()["run"]["id"] == run_id

    revision = snapshot["run"]["revision"]
    assert client.post(f"/api/runs/{run_id}/pause", json={"revision": revision - 1}).status_code == 409
    paused = client.post(f"/api/runs/{run_id}/pause", json={"revision": revision})
    assert paused.status_code == 200
    resumed = client.post(
        f"/api/runs/{run_id}/resume",
        json={"revision": paused.json()["run"]["revision"]},
    )
    assert resumed.status_code == 200
    stopped = client.post(
        f"/api/runs/{run_id}/stop",
        json={"revision": resumed.json()["run"]["revision"]},
    )
    assert stopped.status_code == 200
    assert stopped.json()["run"]["status"] == "stopped"

    events = client.app.state.ipc.competition.store.run_events(run_id)
    assert {event["kind"] for event in events} >= {
        "run.created", "run.started", "run.paused", "run.running", "run.stopped"
    }


def _two_challenge_platform(monkeypatch):
    """Serve two challenges so a selection can be a strict subset."""

    class Response:
        status_code = 200
        headers: ClassVar[dict] = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "data": [
                    {"id": "web-1", "name": "Fixture Web", "category": "web",
                     "description": "controlled", "files": []},
                    {"id": "pwn-2", "name": "Fixture Pwn", "category": "pwn",
                     "description": "controlled", "files": []},
                ]
            }

        def close(self):
            return None

    monkeypatch.setattr(
        "backend.ops.network._pinned_request",
        lambda method, url, **kwargs: Response(),
    )


def _confirmed_workflow(client):
    created = client.post("/api/ops/workflows", json={"workflow": workflow()})
    assert created.status_code == 201
    workflow_id = created.json()["id"]
    confirmed = client.post(
        f"/api/ops/workflows/{workflow_id}/confirm",
        json={"confirmation_phrase": f"CONFIRM WORKFLOW {workflow_id}"},
    )
    assert confirmed.status_code == 200
    return workflow_id


@pytest.mark.postgres
def test_draft_workflow_preflights_and_starts_without_a_confirmation_phrase(client, monkeypatch):
    """Start is the operator's own click, so a CONFIRM phrase must not gate it."""
    _two_challenge_platform(monkeypatch)
    created = client.post("/api/ops/workflows", json={"workflow": workflow()})
    assert created.status_code == 201
    assert created.json()["status"] == "draft"
    workflow_id = created.json()["id"]

    preflight = client.post(f"/api/workflows/{workflow_id}/preflight")
    assert preflight.status_code == 200
    assert preflight.json()["challenge_count"] == 2

    started = client.post(
        f"/api/workflows/{workflow_id}/start",
        json={"idempotency_key": "api-draft-start"},
    )
    assert started.status_code == 201
    assert started.json()["run"]["status"] == "running"

@pytest.mark.postgres
def test_start_passes_the_challenge_selection_through(client, monkeypatch):
    """Starting by challenge needed service support the API never exposed."""
    _two_challenge_platform(monkeypatch)
    workflow_id = _confirmed_workflow(client)

    started = client.post(
        f"/api/workflows/{workflow_id}/start",
        json={"idempotency_key": "api-select-start", "select": ["pwn-2", "pwn-2"]},
    )
    assert started.status_code == 201
    snapshot = started.json()
    assert [item["external_id"] for item in snapshot["challenges"]] == ["pwn-2"]
    run = client.app.state.ipc.competition.store.get_run(snapshot["run"]["id"])
    assert run["config_snapshot"]["selected_external_ids"] == ["pwn-2"]


@pytest.mark.postgres
def test_start_rejects_a_selection_that_is_not_available(client, monkeypatch):
    _two_challenge_platform(monkeypatch)
    workflow_id = _confirmed_workflow(client)

    rejected = client.post(
        f"/api/workflows/{workflow_id}/start",
        json={"idempotency_key": "api-select-missing", "select": ["does-not-exist"]},
    )
    assert rejected.status_code == 400
    assert "does-not-exist" in rejected.json()["detail"]

    empty = client.post(
        f"/api/workflows/{workflow_id}/start",
        json={"idempotency_key": "api-select-empty", "select": []},
    )
    assert empty.status_code == 422


@pytest.mark.postgres
def test_start_without_a_selection_still_takes_every_challenge(client, monkeypatch):
    _two_challenge_platform(monkeypatch)
    workflow_id = _confirmed_workflow(client)

    started = client.post(
        f"/api/workflows/{workflow_id}/start",
        json={"idempotency_key": "api-select-absent"},
    )
    assert started.status_code == 201
    snapshot = started.json()
    assert len(snapshot["challenges"]) == 2
    run = client.app.state.ipc.competition.store.get_run(snapshot["run"]["id"])
    assert "selected_external_ids" not in run["config_snapshot"]


@pytest.mark.postgres
def test_reused_idempotency_key_returns_the_first_run_regardless_of_selection(
    client, monkeypatch
):
    """The key identifies the request, so the stored run wins over a new select."""
    _two_challenge_platform(monkeypatch)
    workflow_id = _confirmed_workflow(client)

    first = client.post(
        f"/api/workflows/{workflow_id}/start",
        json={"idempotency_key": "api-select-idem", "select": ["web-1"]},
    )
    assert first.status_code == 201
    again = client.post(
        f"/api/workflows/{workflow_id}/start",
        json={"idempotency_key": "api-select-idem", "select": ["pwn-2"]},
    )
    assert again.status_code == 201
    assert again.json()["run"]["id"] == first.json()["run"]["id"]
    assert [item["external_id"] for item in again.json()["challenges"]] == ["web-1"]


@pytest.mark.postgres
def test_a_workflow_a_run_was_started_from_cannot_be_deleted(client, monkeypatch):
    """Deleting it would break the run's provenance, and the FK refuses it.

    Without this the console's delete button turned a foreign key violation
    into an opaque 500.
    """
    _two_challenge_platform(monkeypatch)
    workflow_id = _confirmed_workflow(client)
    started = client.post(
        f"/api/workflows/{workflow_id}/start",
        json={"idempotency_key": "api-delete-guard"},
    )
    assert started.status_code == 201

    refused = client.delete(f"/api/ops/workflows/{workflow_id}")
    assert refused.status_code == 409
    assert "competition run" in refused.json()["detail"]
    assert client.get(f"/api/ops/workflows/{workflow_id}").status_code == 200


@pytest.mark.postgres
def test_an_unused_workflow_can_be_deleted(client):
    workflow_id = _confirmed_workflow(client)
    assert client.delete(f"/api/ops/workflows/{workflow_id}").status_code == 204
    assert client.get(f"/api/ops/workflows/{workflow_id}").status_code == 404
    assert client.delete(f"/api/ops/workflows/{workflow_id}").status_code == 404


@pytest.mark.postgres
def test_confirmation_preview_reports_missing_secrets(client):
    """The console needs to explain why authorizing would fail, up front."""
    spec = workflow()
    spec["challenges"]["headers"] = [
        {"name": "Authorization", "secret_name": "api_token", "prefix": "Bearer "}
    ]
    created = client.post("/api/ops/workflows", json={"workflow": spec})
    assert created.status_code == 201
    workflow_id = created.json()["id"]

    preview = client.get(f"/api/ops/workflows/{workflow_id}/confirmation").json()
    assert preview["missing_secrets"] == ["api_token"]
    assert preview["ready"] is False
    assert preview["confirmation_phrase"] == f"CONFIRM WORKFLOW {workflow_id}"

    assert client.put(
        f"/api/ops/workflows/{workflow_id}/secrets",
        json={"secrets": {"api_token": "t0ken"}},
    ).status_code == 200
    ready = client.get(f"/api/ops/workflows/{workflow_id}/confirmation").json()
    assert ready["missing_secrets"] == []
    assert ready["ready"] is True

# --- Competition platform adapters (bridge, fixture and local). ---


WORKFLOW_ID = "fixture-lifecycle-bridge"


class _Response:
    status_code = 200
    headers: dict[str, str] = {}

    def json(self) -> dict[str, object]:
        return {"correct": True, "submission_id": "sub-1"}


class _HttpClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get(self, url: str, headers: dict[str, str] | None = None) -> _Response:
        self.calls.append((url, headers or {}))
        return _Response()


class _Ops:
    def __init__(self, adapter: object) -> None:
        self.adapter = adapter
        self.store = SimpleNamespace(workflow_secrets=lambda _workflow_id: {"token": "secret"})
        self.submitted: list[tuple[str, str, bool]] = []
        self.client = _HttpClient()

    def _adapter(self, _workflow_id: str, _spec: object) -> object:
        return self.adapter

    def _submit(
        self, _workflow_id: str, _spec: object, external_id: str, flag: str, *, include_verdict: bool = False
    ) -> dict[str, str]:
        self.submitted.append((external_id, flag, include_verdict))
        return {"verdict": "correct"}

    def _http_client(self, _spec: object) -> _HttpClient:
        return self.client


class _NativeAdapter(PlatformAdapter):
    """Inherits the base preflight/challenges contract."""

    identity = "https://ctf.example"  # type: ignore[assignment]

    def __init__(self, challenges: list[object] | None = None) -> None:
        self._challenges = challenges or []

    def fetch_challenges(self) -> list[object]:
        return self._challenges

    def download_attachments(self, _challenge: object, _dest_dir: object) -> list[object]:
        return []


def _bridge(adapter: object, spec=None) -> CompetitionPlatform:
    return CompetitionPlatform(_Ops(adapter), WORKFLOW_ID, spec or fixture_spec())


def test_identity_keeps_an_adapter_identity_that_already_names_the_team() -> None:
    bridge = _bridge(SimpleNamespace(identity="https://ctf.example/team/fixture-team"))
    assert bridge.identity == "https://ctf.example/team/fixture-team"

    account = _bridge(SimpleNamespace(identity="https://ctf.example/account/team/fixture-team"))
    assert account.identity == "https://ctf.example/account/team/fixture-team"


def test_identity_appends_competition_and_team_to_a_bare_adapter_origin() -> None:
    bridge = _bridge(SimpleNamespace(identity="https://ctf.example/"))
    assert bridge.identity == "https://ctf.example/fixture-game/fixture-team"


def test_identity_falls_back_to_the_challenge_list_origin() -> None:
    bridge = _bridge(SimpleNamespace())
    assert bridge.identity == "https://fixture.invalid/fixture-game/fixture-team"


def test_supports_submit_combines_the_adapter_flag_and_the_spec() -> None:
    declared = SimpleNamespace(supports_submit=lambda: True)
    assert _bridge(declared).supports_submit is True

    spec_without_submit = fixture_spec().model_copy(update={"submit": None})
    assert _bridge(SimpleNamespace(supports_submit=False), spec_without_submit).supports_submit is False
    assert _bridge(SimpleNamespace(supports_submit=True), spec_without_submit).supports_submit is True


def test_supports_instances_reads_the_adapter_capability() -> None:
    assert _bridge(SimpleNamespace(supports_instances=lambda: True)).supports_instances is True
    assert _bridge(SimpleNamespace(supports_instances=True)).supports_instances is True
    assert _bridge(SimpleNamespace()).supports_instances is False


def test_instance_limit_normalizes_values_and_swallows_adapter_errors(monkeypatch) -> None:
    assert _bridge(SimpleNamespace()).instance_limit() is None
    assert _bridge(SimpleNamespace(instance_limit=lambda: 3)).instance_limit() == 3
    assert _bridge(SimpleNamespace(instance_limit=lambda: "2")).instance_limit() == 2
    assert _bridge(SimpleNamespace(instance_limit=lambda: 0)).instance_limit() is None
    assert _bridge(SimpleNamespace(instance_limit=lambda: "many")).instance_limit() is None

    def explode() -> int:
        raise RuntimeError("platform unavailable")

    assert _bridge(SimpleNamespace(instance_limit=explode)).instance_limit() is None


def test_preflight_requires_competition_and_team_ids() -> None:
    spec = fixture_spec().model_copy(update={"competition_id": ""})
    with pytest.raises(ValueError, match="competition_id and team_id"):
        _bridge(SimpleNamespace(), spec).preflight()


def test_preflight_prefers_a_native_adapter_method() -> None:
    native = SimpleNamespace(preflight=lambda: ["from-native"])
    assert _bridge(native).preflight() == ["from-native"]


def test_preflight_uses_the_base_contract_for_a_plain_adapter() -> None:
    bridge = _bridge(_NativeAdapter(["base-challenge"]))
    assert bridge.preflight() == ["base-challenge"]


def test_preflight_requires_a_correct_verdict_mapping() -> None:
    submit = fixture_spec().submit
    assert submit is not None
    spec = fixture_spec().model_copy(update={"submit": submit.model_copy(update={"success_values": []})})
    with pytest.raises(ValueError, match="correct verdict mapping"):
        _bridge(SimpleNamespace(), spec).preflight()


def test_preflight_requires_a_query_url_for_asynchronous_judging() -> None:
    submit = fixture_spec().submit
    assert submit is not None
    spec = fixture_spec().model_copy(update={"submit": submit.model_copy(update={"query_url": ""})})
    with pytest.raises(ValueError, match="query_url"):
        _bridge(_NativeAdapter(), spec).preflight()


def test_challenges_and_diagnostics_prefer_native_adapter_methods() -> None:
    adapter = SimpleNamespace(challenges=lambda: ["native"], network_diagnostics=lambda: {"probe": "ok"})
    bridge = _bridge(adapter)
    assert bridge.challenges() == ["native"]
    assert bridge.network_diagnostics() == {"probe": "ok"}

    plain = _bridge(_NativeAdapter(["fallback"]))
    assert plain.challenges() == ["fallback"]
    assert plain.network_diagnostics() == {}


def test_submit_prefers_the_native_adapter_and_falls_back_to_ops() -> None:
    native = SimpleNamespace(submit=lambda external_id, flag: {"verdict": "correct", "external_id": external_id})
    assert _bridge(native).submit("42", "flag{native}") == {"verdict": "correct", "external_id": "42"}

    bridge = _bridge(SimpleNamespace())
    assert bridge.submit("42", "flag{generic}") == {"verdict": "correct"}
    assert bridge.ops.submitted == [("42", "flag{generic}", True)]


def test_query_returns_unknown_without_a_submission_contract() -> None:
    submit = fixture_spec().submit
    assert submit is not None
    spec = fixture_spec().model_copy(update={"submit": submit.model_copy(update={"query_url": ""})})
    assert _bridge(SimpleNamespace(), spec).query("42", "sub-1") == {"verdict": "unknown"}


def test_query_renders_the_generic_submission_url_and_interpret_verdict() -> None:
    bridge = _bridge(SimpleNamespace())
    result = bridge.query("42", "sub-1")
    assert result == {"verdict": "correct", "submission_id": "sub-1", "retry_after": None}
    url, headers = bridge.ops.client.calls[0]
    assert url == "https://fixture.invalid/query/sub-1"
    assert headers == {}


def test_query_prefers_the_native_adapter() -> None:
    native = SimpleNamespace(query=lambda external_id, submission_id: {"verdict": "pending", "id": submission_id})
    assert _bridge(native).query("42", "sub-9") == {"verdict": "pending", "id": "sub-9"}


def test_hint_and_instances_fall_back_to_safe_defaults() -> None:
    bridge = _bridge(SimpleNamespace())
    assert bridge.hint("42") == {"error": "this platform exposes no hint endpoint", "reason": "hint_unsupported"}
    assert bridge.instances() == []
    assert _bridge(SimpleNamespace(hint=lambda external_id: {"hint": external_id})).hint("42") == {"hint": "42"}
    assert _bridge(SimpleNamespace(instances=lambda: [{"id": "i-1"}])).instances() == [{"id": "i-1"}]


@pytest.mark.parametrize("operation", ["start_instance", "stop_instance", "renew_instance", "rebuild_instance"])
def test_instance_lifecycle_requires_a_verified_adapter(operation: str) -> None:
    with pytest.raises(ValueError, match="no verified instance"):
        getattr(_bridge(SimpleNamespace()), operation)("42")

    adapter = SimpleNamespace(**{operation: lambda external_id: {"id": f"instance-{external_id}"}})
    assert getattr(_bridge(adapter), operation)("42") == {"id": "instance-42"}

def challenge(external_id: str, *, remote: bool = False):
    return PlatformChallenge(
        external_id=external_id,
        title=f"Challenge {external_id}",
        category="web" if remote else "misc",
        description="controlled fixture",
        remote=remote,
    )


def test_fixture_covers_sync_and_all_verdict_states():
    platform = FixturePlatform(
        [challenge("one"), challenge("two", remote=True)],
        flags={"one": "flag{correct}"},
        remote_limit=1,
    )
    assert [item.external_id for item in platform.preflight()] == ["one", "two"]
    assert platform.submit("one", "flag{wrong}")["verdict"] == "wrong"
    assert platform.submit("one", "flag{correct}")["verdict"] == "correct"
    pending = platform.submit("two", "fixture:pending:correct")
    assert pending["verdict"] == "pending"
    assert platform.query("two", pending["submission_id"])["verdict"] == "correct"
    assert platform.submit("two", "fixture:rate-limited") == {
        "verdict": "rate_limited",
        "retry_after": 60,
    }

    platform.replace_challenges([challenge("two", remote=True)])
    assert [item.external_id for item in platform.challenges()] == ["two"]


def test_fixture_instance_quota_renewal_and_release():
    platform = FixturePlatform(
        [challenge("one", remote=True), challenge("two", remote=True)],
        remote_limit=1,
    )
    assert platform.start_instance("one")["state"] == "ready"
    platform.renew_instance("one")
    assert platform.instances()[0]["renewals"] == 1
    with pytest.raises(RuntimeError, match="quota"):
        platform.start_instance("two")
    platform.stop_instance("one")
    assert platform.start_instance("two")["external_id"] == "two"

class FakeDB:
    def connect(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False


def test_local_platform_exposes_existing_project_without_provisioning():
    platform = LocalPlatform(
        {
            "project_id": "proj_local",
            "title": "Local challenge",
            "category": "web",
            "goal": "Capture the local flag",
            "solved": True,
        },
        db=FakeDB(),
    )

    assert platform.external_id == "proj_local"
    assert platform.identity == "local://proj_local"
    assert platform.supports_submit is True
    assert platform.supports_instances is False
    assert platform.instance_limit() is None
    assert platform.network_diagnostics() == {"reachable": True, "source": "local"}
    challenge = platform.preflight()[0]
    assert challenge.external_id == "proj_local"
    assert challenge.title == "Local challenge"
    assert challenge.category == "web"
    assert challenge.description == "Capture the local flag"
    assert challenge.remote is False
    assert challenge.solved is True
    assert platform.instances() == []
    assert platform.query("proj_local", "submission") == {
        "verdict": "unknown",
        "submission_id": "submission",
    }
    assert platform.stop_instance("proj_local") == {
        "external_id": "proj_local",
        "state": "stopped",
    }
    for operation in (
        platform.start_instance,
        platform.renew_instance,
        platform.rebuild_instance,
    ):
        with pytest.raises(RuntimeError, match="do not provision"):
            operation("proj_local")


def test_local_platform_without_project_has_no_challenges():
    platform = LocalPlatform(None, db=FakeDB())

    assert platform.external_id == ""
    assert platform.challenges() == []
    assert platform.preflight() == []


def test_local_submit_uses_durable_flag_path(monkeypatch):
    calls = []

    def accept(connection, project_id, flag, *, source):
        calls.append((connection, project_id, flag, source))
        return {"flag": "flag{verified}"}

    monkeypatch.setattr("backend.core.ipc.submit_flag_candidate", accept)
    database = FakeDB()
    platform = LocalPlatform({"project_id": "proj_local"}, db=database)

    assert platform.submit("proj_local", "flag{verified}") == {
        "verdict": "correct",
        "submission_id": "flag{verified}",
    }
    assert calls == [(database, "proj_local", "flag{verified}", "competition")]


def test_local_submit_distinguishes_unknown_and_wrong_candidates(monkeypatch):
    calls = []

    def reject(connection, project_id, flag, *, source):
        calls.append((project_id, flag, source))
        raise ValueError("candidate did not match")

    monkeypatch.setattr("backend.core.ipc.submit_flag_candidate", reject)
    platform = LocalPlatform({"project_id": "proj_local"}, db=FakeDB())

    assert platform.submit("proj_other", "flag{unknown}") == {
        "verdict": "rejected",
        "message": "unknown local challenge",
    }
    assert platform.submit("proj_local", "flag{wrong}") == {
        "verdict": "wrong",
        "message": "candidate did not match",
    }
    assert calls == [("proj_local", "flag{wrong}", "competition")]

# --- Service helpers behind workflow start and run snapshots. ---

def test_gzctf_preset_contains_only_platform_specific_inputs():
    assert workflow_templates()[0]["default"] is True
    settings = GZCTFWorkflowInput(
        base_url="https://ctf.example", game_id=33, name="Games 33",
        attachment_base_url="https://cdn.example", secrets={"gzctf_token": "secret"},
    )
    spec = settings.workflow_spec()
    assert spec.template_id == "gzctf"
    assert spec.challenges.platform == "gzctf"
    assert spec.challenges.game_id == 33
    assert spec.challenges.list_url == "https://ctf.example"
    assert spec.challenges.attachment_base_url == "https://cdn.example"

def test_select_discovered_keeps_only_requested_challenges():
    discovered = [
        SimpleNamespace(external_id="1129"),
        SimpleNamespace(external_id="1135"),
        SimpleNamespace(external_id="1208"),
    ]

    assert _select_discovered(discovered, None) == discovered

    selected = _select_discovered(discovered, ["1208", "1129"])
    assert [item.external_id for item in selected] == ["1129", "1208"]

    with pytest.raises(ValueError, match="not available: 9999"):
        _select_discovered(discovered, ["1129", "9999"])


def test_selected_external_ids_keeps_platform_sync_bounded():
    assert _selected_external_ids({"config_snapshot": {}}) is None
    assert _selected_external_ids(
        {"config_snapshot": {"selected_external_ids": [1129, "1208"]}}
    ) == {"1129", "1208"}

def test_member_snapshot_redacts_credentials_and_preserves_presence():
    assert _safe_member_config(None) is None
    config = SimpleNamespace(model_dump=lambda mode="json": {
        "api_key": "secret", "model": "m", "nested": {"token": "x"}
    })
    result = _safe_member_config(config)
    assert result["api_key_set"] is True
    assert result["api_key_fingerprint"]
    assert result["nested"]["token"] == "x"


def test_challenge_metadata_normalizes_remote_solve_count_and_container_type():
    from backend.platform.mapping import PlatformChallenge

    item = PlatformChallenge.model_validate({
        "external_id": "42", "title": "Dynamic", "category": "Web",
        "description": "target", "remote": True, "solved": True,
        "solve_count": "7", "platform_data": {"solve_count": "7", "container_type": "DynamicContainer", "score": "100"},
    })
    metadata = CompetitionService._challenge_metadata(item)
    assert metadata["remote"] is True
    assert metadata["solve_count"] == 7
    assert metadata["container_type"] == "DynamicContainer"
    assert metadata["score"] == 100
    malformed = CompetitionService._challenge_metadata(
        SimpleNamespace(external_id="x", title="x", category="misc", description="x",
                        remote=False, solved=False, attachment_urls=[], hints=[],
                        platform_data={"solve_count": "bad"})
    )
    assert "solve_count" not in malformed
