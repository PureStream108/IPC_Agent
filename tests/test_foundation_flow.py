from __future__ import annotations

import time

import pytest

from backend.foundation import store as foundation_store

pytestmark = pytest.mark.postgres


@pytest.fixture
def state(tmp_path):
    from backend.core.state import AppState
    from tests.helpers import write_mock_config

    cfgdir = write_mock_config(tmp_path / "config")
    st = AppState(root=tmp_path, config_dir=cfgdir)
    st.pool.backend = "local"
    st.network.backend = "local"
    try:
        yield st
    finally:
        if st.orchestrator is not None:
            st.orchestrator.shutdown()
        st.close()


def _foundation_project(state, *, category="web", platform=None, external_id=None):
    from backend.blackboard import graph_store

    with state.db.connect() as conn:
        return graph_store.create_project(
            conn,
            "Foundation demo",
            "http://target",
            "capture the flag",
            category,
            engine="foundation",
            platform=platform,
            external_id=external_id,
        )


def _row(state, project_id, statement, params=None):
    with state.db.connect() as conn:
        return conn.execute(statement, (project_id,) + tuple(params or ())).fetchone()


def _wait_status(state, project_id, wanted, timeout=40.0):
    deadline = time.time() + timeout
    row = None
    while time.time() < deadline:
        row = _row(state, project_id, "SELECT status, verdict FROM projects WHERE id=%s")
        if row is not None and row["status"] in wanted:
            return row
        time.sleep(0.2)
    return row


def test_scripted_member_solves_a_foundation_project_through_judgment(state):
    from backend.core.orchestrator import Orchestrator

    project_id = _foundation_project(state)
    row = _row(state, project_id, "SELECT engine, completion_policy FROM projects WHERE id=%s")
    assert row["engine"] == "foundation"
    assert row["completion_policy"] == "verified_flag"

    scripts = {
        member.name: [
            {"action": "bash", "command": 'python -c "print(7)"'},
            {"action": "flag", "flag": "flag{found}", "description": "recovered from the service"},
        ]
        for member in state.config.available_members()
    }
    orchestrator = Orchestrator(state, scripts=scripts)
    state.orchestrator = orchestrator
    orchestrator.start_project(project_id)

    final = _wait_status(state, project_id, {"solved", "completed", "failed", "stopped"})
    assert final is not None and final["status"] == "solved", final
    assert final["verdict"] == "supported"

    facts = _row(state, project_id, "SELECT count(*) AS n FROM facts WHERE project_id=%s")
    intents = _row(state, project_id, "SELECT count(*) AS n FROM intents WHERE project_id=%s")
    assert facts["n"] == 0, "foundation projects must not write the blackboard"
    assert intents["n"] == 0, "foundation projects must not dispatch through intents"

    accepted = _row(
        state,
        project_id,
        "SELECT count(*) AS n FROM foundation_observations WHERE project_id=%s AND kind='flag_accepted'",
    )
    assert accepted["n"] == 1
    done = _row(
        state,
        project_id,
        "SELECT count(*) AS n FROM foundation_work WHERE project_id=%s AND status='done'",
        (),
    )
    assert done["n"] == 1
    work = _row(
        state,
        project_id,
        "SELECT item_key, status, attempts FROM foundation_work WHERE project_id=%s",
        (),
    )
    assert work["item_key"] == "flag"
    assert work["attempts"] == 1


def test_rejected_candidate_keeps_the_item_open(state):
    from backend.foundation import controller, ledger

    project_id = _foundation_project(state, platform="fixture", external_id="9")
    with state.db.connect() as conn:
        ledger.flag_rejected(
            conn,
            project_id,
            candidate="flag{wrong}",
            source="platform:fixture",
            detail="rejected",
            matches_project=False,
        )
        state_after = controller.recompute(conn, project_id)
    assert state_after["verdict"] == "insufficient"
    assert state_after["judgments"][0].gaps == ("missing_matching_platform_receipt",)


def test_matching_rejection_refutes_and_complete_receipt_supports(state):
    from backend.foundation import controller, ledger

    project_id = _foundation_project(state, platform="fixture", external_id="10")
    with state.db.connect() as conn:
        conn.execute("UPDATE projects SET flag = %s WHERE id = %s", ("flag{real}", project_id))
        ledger.flag_rejected(
            conn,
            project_id,
            candidate="flag{real}",
            source="platform:fixture",
            detail="platform says wrong",
            matches_project=True,
        )
        state_refuted = controller.recompute(conn, project_id)
        assert state_refuted["verdict"] == "contradicted"
        assert "matching_rejection" in state_refuted["judgments"][0].gaps

        ledger.platform_receipt(
            conn,
            project_id,
            candidate="flag{real}",
            status="correct",
            complete=True,
            source="platform:fixture",
            receipt_id=77,
        )
        state_supported = controller.recompute(conn, project_id)
        assert state_supported["verdict"] == "supported"


def test_goal_contract_closes_as_completed_without_a_flag(state):
    from backend.blackboard import graph_store
    from backend.foundation import controller, ledger
    from backend.foundation.completion import close

    with state.db.connect() as conn:
        project_id = graph_store.create_project(
            conn,
            "Pentest demo",
            "scope: example.test",
            "get a shell and read the flag",
            "pentest",
            pentest_setup={"goals": ["get a shell", "read /flag"]},
            engine="foundation",
        )
        contract, items = foundation_store.current_contract(conn, project_id)
        assert contract.policy == "goals"
        assert len(items) == 2
        key = items[0].key
        ledger.evidence_recorded(conn, project_id, key="ev-1", digest="a" * 64)
        ledger.finding_recorded(conn, project_id, key="fnd-1", state="confirmed")
        ledger.goal_proven(
            conn,
            project_id,
            goal_key=key,
            evidence=[{"key": "ev-1"}],
            findings=[{"key": "fnd-1", "state": "confirmed"}],
            record_id="goal-record-1",
        )
        state_partial = controller.recompute(conn, project_id)
        assert state_partial["verdict"] == "insufficient"

        other = items[1].key
        ledger.evidence_recorded(conn, project_id, key="ev-2", digest="b" * 64)
        ledger.finding_recorded(conn, project_id, key="fnd-2", state="confirmed")
        ledger.goal_proven(
            conn,
            project_id,
            goal_key=other,
            evidence=[{"key": "ev-2"}],
            findings=[{"key": "fnd-2", "state": "confirmed"}],
            record_id="goal-record-2",
        )
        state_full = controller.recompute(conn, project_id)
        assert state_full["verdict"] == "supported"
        result = close(conn, project_id)
        assert result["closed"] is True
        assert result["policy"] == "goals"
        row = conn.execute("SELECT status FROM projects WHERE id=%s", (project_id,)).fetchone()
        assert row["status"] == "completed"
