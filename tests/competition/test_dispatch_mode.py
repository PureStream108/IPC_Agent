"""START_MODE drives challenge dispatch, not per-challenge flag guesses."""

from __future__ import annotations

import pytest

from backend.competition.dispatch_mode import dispatch_mode_for_start, run_dispatch_mode
from backend.competition.fixture import FixturePlatform
from backend.platform.mapping import PlatformChallenge
from tests.support.competition import new_fixture_service


def test_dispatch_mode_for_start_maps_start_mode():
    assert dispatch_mode_for_start("pentest") == "pentest"
    assert dispatch_mode_for_start("Pentest") == "pentest"
    assert dispatch_mode_for_start("ctf") == "ctf"
    assert dispatch_mode_for_start("all") == "ctf"


def test_run_dispatch_mode_reads_snapshot_and_defaults_to_ctf():
    assert run_dispatch_mode({"config_snapshot": {"dispatch_mode": "pentest"}}) == "pentest"
    assert run_dispatch_mode({"config_snapshot": {}}) == "ctf"
    assert run_dispatch_mode(None) == "ctf"


@pytest.mark.postgres
def test_pentest_start_mode_dispatches_without_competition_seats(tmp_path, monkeypatch):
    monkeypatch.setenv("START_MODE", "pentest")
    platform = FixturePlatform(
        [PlatformChallenge(external_id="chal-1", title="T1", category="web",
                           description="a web challenge", remote=True,
                           platform_data={"flag_count": 3})],
        flags={"chal-1": "flag{fixture}"}, remote_limit=1,
    )
    db, service, state, ops, workflow_id = new_fixture_service(tmp_path, platform, "pentest-dispatch")
    try:
        started = service.start(workflow_id, "pentest-dispatch-run")
        run_id = started["run"]["id"]
        assert started["run"]["config_snapshot"]["dispatch_mode"] == "pentest"
        challenge = service.store.challenges(run_id)[0]
        # START_MODE=pentest is a dispatch decision: the platform label "web"
        # must not send this run into the competition seat scheduler.
        assert challenge["metadata"]["category"] == "pentest"
        assert service.store.assignments(run_id, active_only=True) == []
        with db.connect() as connection:
            project = connection.execute(
                "SELECT category FROM projects WHERE id=%s", (challenge["project_id"],)
            ).fetchone()
            assert project["category"] == "pentest"
            from backend.foundation import store as foundation_store
            contract, items = foundation_store.current_contract(connection, challenge["project_id"])
            assert contract is not None and contract.policy == "goals"
            assert [item.kind for item in items] == ["goal"]
        assert challenge["metadata"].get("flag_count") == 3

        service.tick()

        assert service.store.assignments(run_id, active_only=True) == []
        current = service.store.challenges(run_id)[0]
        assert current["state"] == "solving"
        assert state.orchestrator.started, "pentest dispatch never handed the challenge to the orchestrator"
        assert current["project_id"] in state.orchestrator.started
        assert not service.store.assignments(run_id, active_only=True)

        # A second tick must still not create primary/helper seats, and it
        # publishes the live instance address into the foundation scope (the
        # Pentest-dispatched Member has no seat recon message).
        service.tick()
        assert service.store.assignments(run_id, active_only=True) == []
        with db.connect() as connection:
            scope = connection.execute(
                "SELECT scope FROM foundation_contracts WHERE project_id=%s ORDER BY version DESC LIMIT 1",
                (current["project_id"],),
            ).fetchone()["scope"]
        assert "[TSecBench instance] target: http://chal-1.fixture.invalid/instance/1" in scope
    finally:
        service.shutdown()
        db.close()


@pytest.mark.postgres
def test_ctf_start_mode_keeps_primary_helper_seats(tmp_path, monkeypatch):
    monkeypatch.setenv("START_MODE", "ctf")
    platform = FixturePlatform(
        [PlatformChallenge(external_id="chal-1", title="T1", category="misc",
                           description="fixture", remote=True)],
        flags={"chal-1": "flag{fixture}"}, remote_limit=1,
    )
    db, service, state, ops, workflow_id = new_fixture_service(tmp_path, platform, "ctf-dispatch")
    try:
        started = service.start(workflow_id, "ctf-dispatch-run")
        run_id = started["run"]["id"]
        assert started["run"]["config_snapshot"]["dispatch_mode"] == "ctf"
        service.tick()
        seats = service.store.assignments(run_id, active_only=True)
        assert [seat["role"] for seat in seats] == ["primary"]
    finally:
        service.shutdown()
        db.close()


@pytest.mark.postgres
def test_pentest_dispatch_flag_submission_gets_platform_verdict(tmp_path, monkeypatch):
    """A3: no seats, but submit_flag must still reach the TSecBench verdict path."""
    monkeypatch.setenv("START_MODE", "pentest")
    platform = FixturePlatform(
        [PlatformChallenge(external_id="chal-1", title="T1", category="misc",
                           description="fixture", remote=True)],
        flags={"chal-1": "flag{fixture}"}, remote_limit=1,
    )
    db, service, state, ops, workflow_id = new_fixture_service(tmp_path, platform, "pentest-flag")
    try:
        run_id = service.start(workflow_id, "pentest-flag-run")["run"]["id"]
        service.tick()
        challenge = service.store.challenges(run_id)[0]
        assert challenge["state"] == "solving"
        assert service.store.assignments(run_id, active_only=True) == []

        from backend.core.ipc import submit_flag_candidate

        with db.connect() as connection:
            submit_flag_candidate(
                connection, challenge["project_id"], "flag{fixture}",
                source="member:amber",
            )
        for _ in range(4):
            service.tick()

        assert platform.calls == [("chal-1", "flag{fixture}")]
        assert service.store.challenges(run_id)[0]["state"] == "solved"
        with db.connect() as connection:
            rows = connection.execute(
                "SELECT status,candidate,member FROM competition_submissions WHERE run_id=%s",
                (run_id,),
            ).fetchall()
            assert [(r["status"], r["candidate"], r["member"]) for r in rows] == [
                ("correct", "flag{fixture}", "amber")
            ]
            # The authorship session is not a competition seat.
            assert connection.execute(
                "SELECT 1 FROM competition_assignments WHERE run_id=%s LIMIT 1",
                (run_id,),
            ).fetchone() is None
    finally:
        service.shutdown()
        db.close()


@pytest.mark.postgres
def test_pentest_dispatch_non_remote_challenge_reaches_solving_without_instance(tmp_path, monkeypatch):
    monkeypatch.setenv("START_MODE", "pentest")
    platform = FixturePlatform(
        [PlatformChallenge(external_id="chal-local", title="Local", category="misc",
                           description="local challenge", remote=False)],
        flags={"chal-local": "flag{local}"},
    )
    db, service, state, ops, workflow_id = new_fixture_service(tmp_path, platform, "pentest-local")
    try:
        run_id = service.start(workflow_id, "pentest-local-run")["run"]["id"]
        service.tick()
        current = service.store.challenges(run_id)[0]
        assert current["state"] == "solving"
        assert current["project_id"] in state.orchestrator.started
        assert platform.instances() == []
        assert service.store.assignments(run_id, active_only=True) == []
    finally:
        service.shutdown()
        db.close()


@pytest.mark.postgres
def test_pentest_project_completed_marks_challenge_solved(tmp_path, monkeypatch):
    """A Pentest goal-proof close (projects.status completed/solved) must
    mirror into the competition ledger and release the platform instance."""
    monkeypatch.setenv("START_MODE", "pentest")
    platform = FixturePlatform(
        [PlatformChallenge(external_id="chal-1", title="T1", category="misc",
                           description="fixture", remote=True)],
        flags={"chal-1": "flag{fixture}"}, remote_limit=1,
    )
    db, service, state, ops, workflow_id = new_fixture_service(tmp_path, platform, "pentest-complete")
    try:
        run_id = service.start(workflow_id, "pentest-complete-run")["run"]["id"]
        service.tick()
        challenge = service.store.challenges(run_id)[0]
        assert challenge["state"] == "solving"
        with db.connect() as connection:
            connection.execute(
                "UPDATE projects SET status=%s WHERE id=%s",
                ("completed", challenge["project_id"]),
            )
        service.tick()
        assert service.store.challenges(run_id)[0]["state"] == "solved"
        assert challenge["project_id"] in state.orchestrator.stopped
        with db.connect() as connection:
            instance = connection.execute(
                "SELECT state FROM competition_instances WHERE challenge_id=%s",
                (challenge["id"],),
            ).fetchone()
        assert instance["state"] in ("stop_pending", "stopped", "expired", "stop_abandoned")
    finally:
        service.shutdown()
        db.close()
