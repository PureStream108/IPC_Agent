"""The Sugilite output curator: adapter reuse, digest refinement and persistence.

The deterministic digest must always exist; the model refinement is optional and
degrades to it on any provider failure.  The database section proves the same
digest survives AgentJobStore's claim/save fencing for standalone and
competition projects.
"""

from __future__ import annotations

import json
import threading
import uuid
from types import SimpleNamespace

import pytest

from backend.agent.job_digest import build_deterministic_digest
from backend.agent.jobs import AgentJobStore
from backend.agent.session import AgentSessionStore
from backend.core.config import AppConfig, LLMConfig
from backend.core.curator import (
    SugiliteCurator,
    curator_member_config,
    curator_scope,
    is_curator_project,
)
from backend.core.diamond import Diamond
from backend.core.orchestrator import Orchestrator
from backend.foundation import store as foundation_store
from backend.persistence.database import Database
from backend.projects import store as project_store


# -- unit: adapter reuse and digest refinement ------------------------------


class FakeStore:
    def __init__(self, job):
        self.job = job
        self.saved = None
        self.failed = None

    def running_for_project(self, *args, **kwargs):
        return []

    def requeue_curating(self, *args, **kwargs):
        return 0

    def pending_digests(self, *args, **kwargs):
        return [self.job]

    def claim_digest(self, job_id):
        return self.job

    def save_digest(self, job_id, digest):
        self.saved = digest
        self.job["digest_json"] = digest
        return self.job

    def fail_digest(self, job_id, error):
        self.failed = error


class FakeSandbox:
    def __init__(self, stdout="flag{demo}\npassword=hunter2\n"):
        self.stdout = stdout

    def job_output(self, job_id, stream="stdout", *, offset=0, limit=8192):
        text = self.stdout if stream == "stdout" else ""
        return text[offset : offset + limit], min(len(text), offset + limit)

    def job_state(self, job_id):
        return {"state": "exited", "exit_code": 0}


class FakeAdapter:
    def __init__(self, reply):
        self.reply = reply

    def chat(self, *args, **kwargs):
        return self.reply


class FakeLogger:
    def __init__(self):
        self.events = []

    def project(self, event, project_id, **fields):
        self.events.append((event, project_id, fields))


def _config():
    return AppConfig(member=LLMConfig(api_format="mock"))


def _job():
    return {
        "id": "job-1",
        "project_id": "proj_001",
        "member": "amber",
        "command": "curl http://target/",
        "state": "exited",
        "exit_code": 0,
    }


def test_curator_reuses_sugilite_member_config():
    config = _config()
    member = curator_member_config(config)
    assert member is not None
    assert member.name == "sugilite"
    assert member.api_format == "mock"


def test_curator_stores_a_refined_digest_and_keeps_flag():
    job = _job()
    store = FakeStore(job)
    logger = FakeLogger()
    adapter = FakeAdapter(json.dumps({
        "summary_zh": "接口返回了响应",
        "verdict": "success",
        "key_findings": [{"type": "endpoint", "value": "http://target/", "confidence": 0.9}],
        "suggested_next": ["继续验证"],
    }))
    curator = SugiliteCurator(
        None, logger, _config(), "proj_001",
        sandbox_provider=lambda pid, member: FakeSandbox(),
        adapter_factory=lambda config, name: adapter,
    )
    curator.store = store
    curator._curate(job)
    curator.close()

    assert store.saved is not None
    assert store.saved["source"] == "sugilite"
    assert store.saved["summary_zh"] == "接口返回了响应"
    assert any(item["type"] == "flag" for item in store.saved["key_findings"])
    assert any(item["value"] == "http://target/" for item in store.saved["key_findings"])
    assert "hunter2" not in store.saved["excerpt"]


def test_curator_falls_back_when_provider_fails():
    job = _job()
    store = FakeStore(job)

    class BrokenAdapter:
        def chat(self, *args, **kwargs):
            raise RuntimeError("provider down")

    curator = SugiliteCurator(
        None, FakeLogger(), _config(), "proj_001",
        sandbox_provider=lambda pid, member: FakeSandbox(),
        adapter_factory=lambda config, name: BrokenAdapter(),
    )
    curator.store = store
    curator._curate(job)
    curator.close()

    assert store.saved is not None
    assert store.saved["source"] == "deterministic"
    assert any(item["type"] == "flag" for item in store.saved["key_findings"])


def test_deterministic_digest_extracts_the_flag_without_a_model():
    digest = build_deterministic_digest(_job(), "flag{demo}\n", "")
    assert digest["verdict"] == "success"
    assert digest["key_findings"][0]["type"] == "flag"


# -- postgres persistence ---------------------------------------------------


class Logger:
    def project(self, *args, **kwargs):
        return None


class Sandbox:
    def job_output(self, job_id, stream="stdout", *, offset=0, limit=8192):
        text = "flag{demo-flag}\n22/tcp open ssh\n" if stream == "stdout" else ""
        return text[offset : offset + limit], min(len(text), offset + limit)

    def job_state(self, job_id):
        return {"state": "exited", "exit_code": 0}


@pytest.mark.postgres
def test_curator_project_and_job_digest_round_trip():
    database = Database().configure()
    try:
        with database.connect() as connection:
            project_id = project_store.create_project(
                connection, "curator test", "origin", "goal", "web"
            )
        session = AgentSessionStore(database).create_session(
            "project", f"projects:{project_id}:amber"
        )
        jobs = AgentJobStore(database)
        job = jobs.start(
            session["id"], "nmap -p- target",
            project_id=project_id, member="amber", intent_id="i001",
        )
        jobs.finish(job["id"], "exited", exit_code=0)

        config = AppConfig(member=LLMConfig(api_format="mock"))
        diamond = Diamond(database, config, Logger())
        assert is_curator_project(database, project_id) is True
        assert "sugilite" not in {member.name for member in diamond._solver_members(project_id)}

        class Adapter:
            def chat(self, *args, **kwargs):
                return json.dumps({
                    "summary_zh": "扫描完成",
                    "verdict": "success",
                    "key_findings": [{"type": "endpoint", "value": "22/tcp", "confidence": 0.8}],
                })

        curator = SugiliteCurator(
            database, Logger(), config, project_id,
            sandbox_provider=lambda pid, member: Sandbox(),
            adapter_factory=lambda member_config, name: Adapter(),
        )
        jobs.claim_digest(job["id"])
        curator._curate(jobs.job(job["id"]))
        curator.close()
        rows = jobs.curated_digests(project_id, "amber")
        assert rows
        digest = rows[0]["digest_json"]
        assert digest["source"] == "sugilite"
        assert digest["summary_zh"] == "扫描完成"
        assert any(item["type"] == "flag" for item in digest["key_findings"])
    finally:
        database.close()


@pytest.mark.postgres
def test_competition_project_uses_curator_scope_without_a_dedicated_seat():
    database = Database().configure()
    try:
        suffix = uuid.uuid4().hex[:10]
        with database.connect() as connection:
            standalone_id = project_store.create_project(
                connection, f"standalone-{suffix}", "origin", "goal", "web"
            )
            competition_id = project_store.create_project(
                connection,
                f"competition-{suffix}",
                "origin",
                "goal",
                "web",
                platform="tsecbench",
            )
            connection.execute(
                """INSERT INTO competition_challenges
                       (id, identity_key, external_id, project_id, state)
                   VALUES (%s, %s, %s, %s, 'discovered')""",
                (
                    f"ch_{suffix}",
                    f"https://example.invalid/{suffix}",
                    f"g-{suffix}",
                    competition_id,
                ),
            )

        assert is_curator_project(database, standalone_id) is True
        assert curator_scope(database, standalone_id) is True
        assert is_curator_project(database, competition_id) is False
        assert curator_scope(database, competition_id) is True

        config = AppConfig(member=LLMConfig(api_format="mock"))
        solver_names = {
            member.name
            for member in Diamond(database, config, Logger())._solver_members(competition_id)
        }
        assert "sugilite" in solver_names
    finally:
        database.close()


@pytest.mark.postgres
def test_competition_curator_start_keeps_sugilite_member_role():
    database = Database().configure()
    try:
        suffix = uuid.uuid4().hex[:10]
        with database.connect() as connection:
            project_id = project_store.create_project(
                connection,
                f"competition-curator-{suffix}",
                "origin",
                "goal",
                "web",
                platform="tsecbench",
            )
            connection.execute(
                """INSERT INTO competition_challenges
                       (id, identity_key, external_id, project_id, state)
                   VALUES (%s, %s, %s, %s, 'discovered')""",
                (
                    f"ch2_{suffix}",
                    f"https://example.invalid/{suffix}/two",
                    f"g2-{suffix}",
                    project_id,
                ),
            )
            work_id = foundation_store.ensure_work(
                connection, project_id, "flag", "capture the flag"
            )
            assert foundation_store.claim_work(
                connection,
                project_id,
                work_id,
                "sugilite",
                lease_owner="instance:test",
                timeout=60,
            )

        orchestrator = Orchestrator.__new__(Orchestrator)
        orchestrator._lock = threading.Lock()
        orchestrator._curators = {}
        orchestrator.state = SimpleNamespace(
            db=database,
            logger=Logger(),
            config=AppConfig(member=LLMConfig(api_format="mock")),
        )
        orchestrator._curator_sandbox = lambda pid, member: None

        curator = orchestrator._ensure_curator(project_id)
        assert curator is not None
        assert project_id in orchestrator._curators

        with database.connect() as connection:
            seats = project_store.list_members(connection, project_id)
            work = foundation_store.work_row(connection, project_id, work_id)
        assert [(seat.member, seat.work_id) for seat in seats] == [("sugilite", work_id)]
        assert work.member == "sugilite"
        assert work.status == "claimed"

        orchestrator._dispose_curator(project_id)
    finally:
        database.close()
