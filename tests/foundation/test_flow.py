"""End-to-end foundation flows: contract, evidence, judgment, close, and the panel.

The backend flows drive the real database (and, where a flow is observable, the
real orchestrator). The panel check drives the frontend module that renders the
same contract, so both halves agree on when a project is judged.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from backend.foundation import context, controller, ledger, pentest_bridge, runtime
from backend.foundation import store as foundation_store
from backend.foundation.completion import close
from backend.foundation.contracts import item_key_for_goal
from backend.foundation.models import (
    ITEM_OBJECTIVE,
    OBS_OPERATOR_HINT,
    OBS_OPERATOR_VERDICT,
    SOURCE_OPERATOR,
)
from backend.pentest import store as pentest_store
from backend.persistence.database import Database
from backend.projects import store as project_store
from backend.projects.ids import next_project_id, utcnow

pytestmark = pytest.mark.postgres

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def db():
    database = Database().configure(skip_if_migrated=True)
    try:
        yield database
    finally:
        database.close()


@pytest.fixture
def state(tmp_path):
    from backend.core.state import AppState
    from tests.support.config import write_mock_config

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
    with state.db.connect() as conn:
        return project_store.create_project(
            conn,
            "Foundation demo",
            "http://target",
            "capture the flag",
            category,
            platform=platform,
            external_id=external_id,
        )


def _bare_project(conn, title="no-contract") -> str:
    """A project whose contract has not been created yet."""

    project_id = next_project_id(conn)
    now = utcnow()
    conn.execute(
        "INSERT INTO projects (id, title, category, status, log_filename, created_at, updated_at) "
        "VALUES (%s, %s, 'web', 'created', %s, %s, %s)",
        (project_id, title, f"{project_id}.jsonl", now, now),
    )
    return project_id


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
    row = _row(state, project_id, "SELECT task_engine, completion_policy FROM projects WHERE id=%s")
    assert row["task_engine"] == "foundation"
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
    with state.db.connect() as conn:
        project_id = project_store.create_project(
            conn,
            "Pentest demo",
            "scope: example.test",
            "get a shell and read the flag",
            "pentest",
            pentest_setup={"goals": ["get a shell", "read /flag"]},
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


def test_close_refuses_a_project_without_a_contract(state):
    with state.db.connect() as conn:
        bare = _bare_project(conn)
        assert close(conn, bare) == {"closed": False, "verdict": None, "reason": "no_contract"}


def test_close_refuses_an_unproven_contract_and_a_missing_flag(state):
    project_id = _foundation_project(state)
    with state.db.connect() as conn:
        assert close(conn, project_id) == {
            "closed": False,
            "verdict": "insufficient",
            "reason": "verdict_not_supported",
        }
        # A supported verdict is still not a submitted flag for a flag policy.
        ledger.flag_accepted(conn, project_id, candidate="flag{found}", source="member:m1")
        assert close(conn, project_id) == {
            "closed": False,
            "verdict": "supported",
            "reason": "flag_missing",
        }


def test_flag_policy_close_solves_announces_and_queues_postprocess(state):
    project_id = _foundation_project(state)
    with state.db.connect() as conn:
        conn.execute("UPDATE projects SET flag = %s WHERE id = %s", ("flag{real}", project_id))
        ledger.flag_accepted(conn, project_id, candidate="flag{real}", source="member:m1")
        result = close(conn, project_id)
        assert result == {
            "closed": True,
            "verdict": "supported",
            "policy": "verified_flag",
            "flag": "flag{real}",
        }
        row = conn.execute(
            "SELECT status, flag_verified_at, postprocess_status FROM projects WHERE id = %s",
            (project_id,),
        ).fetchone()
        assert row["status"] == "solved" and row["flag_verified_at"] is not None
        assert row["postprocess_status"] == "pending"
        queued = conn.execute(
            "SELECT kind FROM postprocess_jobs WHERE project_id = %s ORDER BY kind",
            (project_id,),
        ).fetchall()
        assert [item["kind"] for item in queued] == ["archive", "memory", "writeup"]
        broadcast = conn.execute(
            "SELECT title, flag FROM broadcasts WHERE project_id = %s", (project_id,)
        ).fetchone()
        assert broadcast["flag"] == "flag{real}"
        repeated = close(conn, project_id)
        assert repeated == {
            "closed": True,
            "verdict": "supported",
            "already": True,
            "policy": "verified_flag",
        }


def test_operator_verdict_closes_an_objective_contract(state):
    with state.db.connect() as conn:
        project_id = _bare_project(conn, "objective")
        foundation_store.create_contract(
            conn,
            project_id,
            objective="ship it",
            policy="goals",
            items=[{"key": "objective", "kind": ITEM_OBJECTIVE, "required": True}],
        )
        ledger.operator_verdict(conn, project_id, accepted=False, note="not signed off")
        # The ledger records the operator event; an objective item is judged from
        # the verdict attached to its key.
        foundation_store.record(
            conn,
            project_id,
            kind=OBS_OPERATOR_VERDICT,
            source_kind=SOURCE_OPERATOR,
            source_ref="operator",
            item_key="objective",
            payload={"accepted": False, "note": "not signed off"},
        )
        refuted = controller.recompute(conn, project_id)
        assert refuted["verdict"] == "contradicted"
        assert refuted["judgments"][0].gaps == ("operator_rejected",)

        foundation_store.record(
            conn,
            project_id,
            kind=OBS_OPERATOR_VERDICT,
            source_kind=SOURCE_OPERATOR,
            source_ref="operator",
            item_key="objective",
            payload={"accepted": True, "note": "signed off"},
        )
        supported = controller.recompute(conn, project_id)
        assert supported["verdict"] == "supported"
        result = close(conn, project_id)
        assert result["closed"] is True and result["policy"] == "goals"
        row = conn.execute("SELECT status FROM projects WHERE id=%s", (project_id,)).fetchone()
        assert row["status"] == "completed"


def test_settle_without_keep_open_leaves_the_queue_empty(state):
    project_id = _foundation_project(state)
    with state.db.connect() as conn:
        settled = controller.settle(conn, project_id, keep_open=False)
        assert settled["created_work"] == []
        assert foundation_store.open_work(conn, project_id) == []

        queued = controller.settle(conn, project_id)
        assert len(queued["created_work"]) == 1
        assert [item.key for item in queued["open"]] == ["flag"]


def test_read_only_summary_does_not_persist_judgments(state):
    project_id = _foundation_project(state)
    with state.db.connect() as conn:
        summary = controller.summary(conn, project_id, read_only=True)
        assert summary["engine"] == "foundation"
        assert summary["verdict"] == "insufficient"
        assert summary["items"][0]["description"] == "flag"
        assert summary["items"][0]["gaps"] == ["missing_local_confirmation"]
        assert foundation_store.judgments(conn, project_id) == []

        assert controller.summary(conn, project_id)["verdict"] == "insufficient"
        assert len(foundation_store.judgments(conn, project_id)) == 1


def test_controller_reports_a_project_without_a_contract(state):
    with state.db.connect() as conn:
        bare = _bare_project(conn)
        assert controller.recompute(conn, bare) == {
            "contract": None,
            "items": [],
            "judgments": [],
            "verdict": None,
            "supported": [],
            "open": [],
        }
        assert controller.ensure_work(conn, bare) == []
        summary = controller.summary(conn, bare)
        assert summary["version"] is None
        assert summary["items"] == [] and summary["work"] == []
    assert runtime.member_context(state.db, bare, None) is None


def test_member_and_planner_views_agree_on_the_same_judgment(state):
    with state.db.connect() as conn:
        project_id = project_store.create_project(
            conn,
            "Pentest views",
            "scope: example.test",
            "own the host",
            "pentest",
            pentest_setup={"goals": ["get a shell"]},
        )
        snapshot = controller.settle(conn, project_id)
        work = foundation_store.open_work(conn, project_id)[0]
        ledger.work_proposal(conn, project_id, member="m1", text="try the upload form")
        ledger.member_claim(
            conn, project_id, member="m1", work_id=work.id, text="upload accepts any type"
        )
        unrelated = foundation_store.record(
            conn,
            project_id,
            kind=OBS_OPERATOR_HINT,
            source_kind=SOURCE_OPERATOR,
            source_ref="human",
            item_key="goal:unrelated",
            payload={"content": "check the admin panel"},
        )
        observations = foundation_store.observations(conn, project_id)

        member = context.member_view(snapshot, observations, work=work)
        planner = context.planner_view(snapshot, observations)
        payload = {"facts": ["old"], "goal": "old", "keep": 1}
        assert context.strip_legacy(payload) == {"keep": 1}

    assert member["contract"]["policy"] == "goals"
    assert member["acceptance"][0]["description"] == "get a shell"
    assert member["acceptance"][0]["result"] == "insufficient"
    assert member["assigned_work"]["item"] == work.item_key
    assert member["judgment"]["result"] == "insufficient"
    assert member["judgment"]["gaps"] == ["missing_goal_proof"]
    assert member["rules"] == context.RULES
    # Proposals are not evidence; the claim is, and it keeps its source.
    evidence_kinds = {entry["kind"] for entry in member["evidence"]}
    assert "work_proposal" not in evidence_kinds
    assert "member_claim" in evidence_kinds
    # Evidence recorded for another item never leaks into the assigned view.
    assert f"operator_hint/{unrelated}" not in {
        entry["ref"] for entry in member["evidence"]
    }

    assert planner["items"][0]["gaps"] == ["missing_goal_proof"]
    assert {entry["kind"] for entry in planner["evidence"]} == {
        "work_proposal",
        "member_claim",
        "operator_hint",
    }


def test_pentest_bridge_extends_the_item_list_without_duplicates(db):
    with db.connect() as conn:
        project_id = project_store.create_project(
            conn,
            "Bridge",
            "scope: example.test",
            "own the host",
            "pentest",
            pentest_setup={"goals": ["get a shell"]},
        )
        assert pentest_bridge.ensure_goal_item(conn, project_id, "   ") is None
        key = pentest_bridge.ensure_goal_item(conn, project_id, "read /flag")
        assert key == item_key_for_goal("read /flag")
        assert pentest_bridge.ensure_goal_item(conn, project_id, "read /flag") == key
        assert pentest_bridge.goal_item_key(conn, project_id, "read /flag") == key
        _contract, items = foundation_store.current_contract(conn, project_id)
        assert key in {item.key for item in items}

        # A proof row without a description has no goal item to mirror into.
        assert pentest_bridge.record_proof(conn, project_id, {"id": "goal:x", "data": {}}, {}, {}) is None


def test_runtime_helpers_drive_the_work_lease_lifecycle(state):
    project_id = _foundation_project(state)
    assert runtime.member_context(state.db, project_id, None)["contract"]["version"] == 1
    assert runtime.bootstrap(state.db, project_id)["created_work"]

    work = runtime.open_work(state.db, project_id)[0]
    token = runtime.claim_work(
        state.db, project_id, work.id, "m1", lease_owner="owner", timeout=60
    )
    assert token
    assert runtime.heartbeat_work(
        state.db, project_id, work.id, lease_owner="owner", lease_token=token, timeout=60
    )
    runtime.release_work(state.db, project_id, work.id, lease_owner="owner", lease_token=token)
    assert [item.status for item in runtime.open_work(state.db, project_id)] == ["open"]

    token = runtime.claim_work(
        state.db, project_id, work.id, "m1", lease_owner="owner", timeout=60
    )
    runtime.record_proposal(state.db, project_id, "m1", "try the login form")
    runtime.record_claim(
        state.db, project_id, "m1", work.id, "login accepted default credentials"
    )
    assert runtime.judge(state.db, project_id)["verdict"] == "insufficient"
    assert runtime.finish_work(state.db, project_id, work.id, lease_token=token)
    summary = runtime.project_summary(state.db, project_id)
    assert summary["engine"] == "foundation"
    assert summary["work_counts"] == {"done": 1}
    assert runtime.supported(state.db, project_id) is False


def test_runtime_helpers_record_flags_receipts_and_support(state):
    project_id = _foundation_project(state, platform="fixture", external_id="9")
    runtime.record_flag(
        state.db,
        project_id,
        candidate="flag{wrong}",
        accepted=False,
        source="platform:fixture",
        detail="rejected",
        matches_project=False,
    )
    assert runtime.judge(state.db, project_id)["verdict"] == "insufficient"

    runtime.record_platform_receipt(
        state.db,
        project_id,
        candidate="flag{right}",
        status="correct",
        complete=True,
        source="platform:fixture",
        receipt_id=1,
    )
    assert runtime.judge(state.db, project_id)["verdict"] == "supported"
    assert runtime.supported(state.db, project_id) is True

    # A locally accepted candidate supports a verified_flag contract directly.
    accepted = _foundation_project(state)
    runtime.record_flag(
        state.db,
        accepted,
        candidate="flag{right}",
        accepted=True,
        source="platform:fixture",
        evidence_artifact="evidence/flag.txt",
    )
    assert runtime.judge(state.db, accepted)["verdict"] == "supported"


@contextmanager
def _lease(conn, pid, member, index=0):
    """Hold one claimed work item for one write, like a Member turn."""

    controller.settle(conn, pid)
    work = foundation_store.open_work(conn, pid)
    assert len(work) > index, "each acceptance item must queue work"
    item = work[index]
    owner = f"owner-{member}"
    token = foundation_store.claim_work(
        conn, pid, item.id, member, lease_owner=owner, timeout=600
    )
    assert token, "work item must be claimable"
    actor = {
        "member": member,
        "intent_id": str(item.id),
        "lease_owner": owner,
        "lease_token": token,
    }
    try:
        yield actor
    finally:
        foundation_store.release_work(
            conn, pid, item.id, lease_owner=owner, lease_token=token
        )


def _evidence(conn, pid, actor, path="evidence/id.txt"):
    return pentest_store.apply(
        conn,
        pid,
        "record_evidence",
        {"summary": "identity output", "path": path, "command": "id"},
        actor=actor,
        read_artifact=lambda _path: "uid=0(root)",
    )


def _finding(conn, pid, asset_id, evidence_id, actor):
    return pentest_store.apply(
        conn,
        pid,
        "report_finding",
        {
            "title": "root shell",
            "asset_id": asset_id,
            "vulnerability": "rce",
            "description": "command injection reaches a shell",
            "reproduction": "curl ...",
            "evidence_ids": [evidence_id],
        },
        actor=actor,
    )


def _project(conn, goals, title="Pentest foundation"):
    return project_store.create_project(
        conn,
        title,
        "scope: example.test",
        "own the host",
        "pentest",
        pentest_setup={"goals": goals},
    )


def test_pentest_records_become_observations_and_close_by_judgment(db):
    with db.connect() as conn:
        pid = _project(conn, ["get a shell", "read /flag"])
        asset = pentest_store.apply(
            conn, pid, "register_asset", {"kind": "domain", "value": "example.test"}
        )
        with _lease(conn, pid, "m1", 0) as actor:
            evidence = _evidence(conn, pid, actor)
            finding = _finding(conn, pid, asset["id"], evidence["id"], actor)
        kinds = {
            row["kind"]
            for row in conn.execute(
                "SELECT kind FROM foundation_observations WHERE project_id=%s", (pid,)
            ).fetchall()
        }
        assert {"evidence_recorded", "finding_recorded"} <= kinds

        goals = pentest_store.records(conn, pid, "goal")
        assert len(goals) == 2
        with _lease(conn, pid, "m2", 1) as actor:
            pentest_store.apply(
                conn,
                pid,
                "verify_finding",
                {
                    "finding_id": finding["id"],
                    "outcome": "confirmed",
                    "evidence_ids": [evidence["id"]],
                    "note": "reproduced from a second work item",
                },
                actor=actor,
            )
            pentest_store.apply(
                conn,
                pid,
                "prove_goal",
                {
                    "goal_id": goals[0]["id"],
                    "evidence_ids": [evidence["id"]],
                    "finding_ids": [finding["id"]],
                    "note": "shell proven",
                },
                actor=actor,
            )
        row = conn.execute(
            "SELECT status, verdict FROM projects WHERE id=%s", (pid,)
        ).fetchone()
        assert row["verdict"] == "insufficient"
        assert row["status"] != "completed"

        with _lease(conn, pid, "m3", 1) as actor:
            pentest_store.apply(
                conn,
                pid,
                "prove_goal",
                {
                    "goal_id": goals[1]["id"],
                    "evidence_ids": [evidence["id"]],
                    "finding_ids": [finding["id"]],
                    "note": "flag file proven",
                },
                actor=actor,
            )
        row = conn.execute(
            "SELECT status, verdict FROM projects WHERE id=%s", (pid,)
        ).fetchone()
        assert row["verdict"] == "supported"
        assert row["status"] == "completed"
        assert conn.execute(
            "SELECT count(*) AS n FROM foundation_observations "
            "WHERE project_id=%s AND kind='goal_proven'", (pid,)
        ).fetchone()["n"] == len(goals)


def test_rejected_finding_refutes_a_proven_goal(db):
    with db.connect() as conn:
        pid = _project(conn, ["get a shell", "cleanup"], title="Pentest refute")
        asset = pentest_store.apply(
            conn, pid, "register_asset", {"kind": "domain", "value": "example.test"}
        )
        with _lease(conn, pid, "m1", 0) as actor:
            evidence = _evidence(conn, pid, actor, "evidence/two.txt")
            finding = _finding(conn, pid, asset["id"], evidence["id"], actor)
        goal = next(
            item
            for item in pentest_store.records(conn, pid, "goal")
            if item["data"].get("description") == "get a shell"
        )
        with _lease(conn, pid, "m3", 1) as actor:
            pentest_store.apply(
                conn,
                pid,
                "verify_finding",
                {
                    "finding_id": finding["id"],
                    "outcome": "confirmed",
                    "evidence_ids": [evidence["id"]],
                    "note": "reproduced",
                },
                actor=actor,
            )
        with _lease(conn, pid, "m2", 1) as actor:
            pentest_store.apply(
                conn,
                pid,
                "prove_goal",
                {
                    "goal_id": goal["id"],
                    "evidence_ids": [evidence["id"]],
                    "finding_ids": [finding["id"]],
                    "note": "claimed",
                },
                actor=actor,
            )
        with _lease(conn, pid, "m4", 1) as actor:
            pentest_store.apply(
                conn,
                pid,
                "verify_finding",
                {
                    "finding_id": finding["id"],
                    "outcome": "rejected",
                    "evidence_ids": [evidence["id"]],
                    "note": "a later review could not reproduce it",
                },
                actor=actor,
            )
        state = controller.recompute(conn, pid)
        key = item_key_for_goal("get a shell")
        judgment = next(item for item in state["judgments"] if item.item_key == key)
        assert judgment.result == "contradicted"
        assert "finding_rejected" in judgment.gaps


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_foundation_panel_renders_only_with_a_contract():
    result = subprocess.run(
        ["node", str(REPO_ROOT / "tests/js/foundation_panel_checks.mjs"), str(REPO_ROOT)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert result.stdout.strip().endswith("foundation panel checks passed")
