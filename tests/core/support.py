"""Helpers shared by the orchestration tests in the core domain."""

from __future__ import annotations

from uuid import uuid4

from backend.core.orchestrator import Orchestrator
from backend.projects import store as project_store


def make_orchestrator(state):
    """A facade with one worker: the orchestration tests assert, not schedule."""

    orchestrator = Orchestrator(state, max_workers=1, scripts={})
    state.orchestrator = orchestrator
    return orchestrator


def create_project(state, *, category="web", status="running", platform=None, external_id=None):
    with state.db.connect() as connection:
        project_id = project_store.create_project(
            connection,
            f"{category} fixture",
            "http://target.invalid",
            "capture the flag",
            category,
            platform=platform,
            external_id=external_id,
        )
        if status:
            project_store.set_status(connection, project_id, status)
    return project_id


def add_submission(state, project_id, flag, status):
    with state.db.connect() as connection:
        row = connection.execute(
            """
            INSERT INTO flag_submissions (
                project_id, candidate, normalized_flag, status, source,
                evidence_artifact, idempotency_key, created_at, verified_at
            ) VALUES (%s, %s, %s, %s, 'test', NULL, %s, now(), NULL)
            RETURNING id
            """,
            (project_id, flag, flag, status, f"key:{uuid4().hex}"),
        ).fetchone()
    return int(row["id"])


def project_row(state, project_id):
    with state.db.connect() as connection:
        return project_store.get_project_row(connection, project_id)


def submission_row(state, project_id, submission_id):
    with state.db.connect() as connection:
        return connection.execute(
            "SELECT * FROM flag_submissions WHERE id = %s AND project_id = %s",
            (submission_id, project_id),
        ).fetchone()


def project_events(state, project_id):
    return state.logger.read_log("project", project_id, None)


def project_event(state, project_id, name):
    return [entry for entry in project_events(state, project_id) if entry["event"] == name]


def capture_close_out(orchestrator, monkeypatch):
    """Replace the project teardown so close-out assertions stay on the mixin."""

    stopped, dispatched = [], []
    monkeypatch.setattr(orchestrator, "stop_project", stopped.append)
    monkeypatch.setattr(orchestrator, "_dispatch_postprocess", lambda: dispatched.append(True))
    return stopped, dispatched

