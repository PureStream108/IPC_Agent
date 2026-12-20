from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from psycopg.types.json import Jsonb

from backend.projects import store as project_store
from backend.competition.fixture import FixturePlatform
from backend.competition.service import CompetitionService
from backend.ops.models import PlatformWorkflowSpec


def fixture_spec() -> PlatformWorkflowSpec:
    return PlatformWorkflowSpec.model_validate(
        {
            "name": "Fixture service acceptance",
            "competition_id": "fixture-game",
            "team_id": "fixture-team",
            "remote_instance_limit": 1,
            "challenges": {
                "list_url": "https://fixture.invalid/challenges",
            },
            "submit": {
                "url": "https://fixture.invalid/submit/{{external_id}}",
                "json_template": {"flag": "{{flag}}"},
                "success_statuses": [200],
                "success_path": "correct",
                "success_values": [True],
                "wrong_values": [False],
                "pending_values": ["pending"],
                "query_url": "https://fixture.invalid/query/{{submission_id}}",
            },
        }
    )


class WorkflowStore:
    def __init__(self, workflow: dict):
        self.workflow = workflow

    def get_workflow(self, workflow_id: str) -> dict:
        assert workflow_id == self.workflow["id"]
        return self.workflow


class FixtureOps:
    def __init__(self, db, workflow: dict):
        self.db = db
        self.store = WorkflowStore(workflow)
        self.projects: dict[str, str] = {}

    def _import(self, workflow_id: str, spec: PlatformWorkflowSpec, select: list[str],
                *, run_id: str | None = None, category_override: str | None = None):
        del spec, run_id
        imported = []
        with self.db.connect() as connection:
            for external_id in select:
                project_id = self.projects.get(external_id)
                if project_id is None:
                    project_id = project_store.create_project(
                        connection,
                        f"Fixture {external_id}",
                        "fixture://challenge",
                        "capture the flag",
                        category_override or ("web" if external_id == "remote" else "misc"),
                        external_id=external_id,
                        platform="fixture",
                        policy_override="goals" if category_override == "pentest" else None,
                    )
                    connection.execute(
                        """INSERT INTO workflow_challenges (workflow_id,external_id,project_id)
                           VALUES (%s,%s,%s)""",
                        (workflow_id, external_id, project_id),
                    )
                    self.projects[external_id] = project_id
                imported.append({
                    "external_id": external_id,
                    "project_id": project_id,
                    "created": True,
                })
        return {"operation": "import", "imported": imported}


class FixtureConfig:
    member = None
    limits = SimpleNamespace(max_concurrent_tasks=10)
    runtime = SimpleNamespace(
        stop_retry_limit=3,
        run_drain_budget_seconds=5,
        run_drain_concurrency=4,
    )

    @staticmethod
    def startup_errors() -> list[str]:
        return []

    @staticmethod
    def available_members() -> list[SimpleNamespace]:
        return [SimpleNamespace(name=name) for name in ("amber", "agate", "topaz", "pearl")]


class FixtureLogger:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def read_log(self, _kind: str, _project_id: str, *, limit: int = 160):
        del limit
        return []

    def project(self, event: str, _project_id: str, **fields):
        self.events.append((event, fields))


class FixtureOrchestrator:
    def __init__(self, service: CompetitionService):
        self.service = service
        self.owners: dict[str, set[str]] = {}
        self.started: list[str] = []
        self.stopped: list[str] = []

    def _refresh_owners(self) -> None:
        self.owners.clear()
        for assignment in self.service.store.assignments(
            self.service.store.active_run()["id"], active_only=True
        ):
            challenge = next(
                item for item in self.service.store.challenges(assignment["run_id"])
                if item["id"] == assignment["challenge_id"]
            )
            if challenge.get("project_id"):
                self.owners.setdefault(assignment["member"], set()).add(challenge["project_id"])

    def active_member_owners(self) -> dict[str, set[str]]:
        return {name: set(projects) for name, projects in self.owners.items()}

    def startup_in_progress(self, _project_id: str) -> bool:
        return False

    def start_project_async(self, project_id: str) -> dict[str, str]:
        self.started.append(project_id)
        self._refresh_owners()
        return {"project_id": project_id, "status": "queued"}

    def stop_project(self, project_id: str) -> None:
        self.stopped.append(project_id)
        for member, projects in list(self.owners.items()):
            projects.discard(project_id)
            if not projects:
                self.owners.pop(member, None)

    def _resume_after_verdict(self, *_args, **_kwargs) -> None:
        return None


def new_fixture_service(tmp_path: Path, platform: FixturePlatform, suffix: str):
    """Build the production coordinator around a deterministic platform."""
    from backend.persistence.database import Database

    db = Database().configure()
    spec = fixture_spec()
    workflow_id = f"fixture-lifecycle-{suffix}"
    digest = hashlib.sha256(
        json.dumps(spec.model_dump(mode="json"), sort_keys=True).encode()
    ).hexdigest()
    with db.connect() as connection:
        connection.execute(
            """INSERT INTO workflows
               (id,source,name,spec_json,spec_digest,status,confirmed_digest,created_at,updated_at)
               VALUES (%s,'fixture',%s,%s,%s,'confirmed',%s,now(),now())""",
            (workflow_id, spec.name, Jsonb(spec.model_dump(mode="json")), digest, digest),
        )
    state = SimpleNamespace(
        db=db,
        instance_id=f"lifecycle-{suffix}",
        artifact_root=tmp_path / suffix / "artifacts",
        wp_dir=tmp_path / suffix / "artifacts" / "writeups",
        config=FixtureConfig(),
        logger=FixtureLogger(),
        orchestrator=None,
    )
    state.artifact_root.mkdir(parents=True, exist_ok=True)
    state.wp_dir.mkdir(parents=True, exist_ok=True)
    ops = FixtureOps(db, {
        "id": workflow_id,
        "status": "confirmed",
        "confirmed_digest": digest,
        "spec_digest": digest,
        "spec": spec,
    })
    service = CompetitionService(
        state,
        tick_interval=0.01,
        platform_factory=lambda _workflow_id, _spec: platform,
        ops_service=ops,
    )
    state.orchestrator = FixtureOrchestrator(service)
    return db, service, state, ops, workflow_id

