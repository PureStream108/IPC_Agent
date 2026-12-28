"""Persistence for contracts, observations, judgments, work leases and shadow rows."""

from __future__ import annotations

import asyncio
import hashlib
import os
import time

import pytest

from backend.foundation import controller, ledger, shadow, store
from backend.foundation.contracts import flag_items, goal_items, item_key_for_goal, work_question
from backend.foundation.evaluator import evaluate
from backend.foundation.models import Item
from backend.persistence.database import Database
from backend.projects import store as project_store
from backend.projects.ids import next_project_id, utcnow

pytestmark = pytest.mark.postgres


@pytest.fixture
def db():
    database = Database().configure(skip_if_migrated=True)
    try:
        yield database
    finally:
        database.close()


def _project(conn, title="foundation") -> str:
    """A bare project row; the caller creates the contract it wants to version."""

    pid = next_project_id(conn)
    now = utcnow()
    conn.execute(
        "INSERT INTO projects (id, title, category, status, log_filename, created_at, updated_at) "
        "VALUES (%s, %s, 'web', 'created', %s, %s, %s)",
        (pid, title, f"{pid}.jsonl", now, now),
    )
    return pid


def _contract(conn, pid, *, policy="verified_flag", objective="solve it"):
    return store.create_contract(
        conn,
        pid,
        objective=objective,
        policy=policy,
        items=flag_items(policy=policy),
    )


def test_contract_is_versioned(db):
    with db.connect() as conn:
        pid = _project(conn)
        first = _contract(conn, pid, objective="goal text")
        assert first.version == 1
        contract, items = store.current_contract(conn, pid)
        assert contract.version == 1
        assert [item.key for item in items] == ["flag"]
        second = _contract(conn, pid, objective="goal text v2")
        assert second.version == 2
        contract, items = store.current_contract(conn, pid)
        assert contract.objective == "goal text v2"
        assert len(items) == 1


def test_observations_are_deduped_and_drive_the_verdict(db):
    with db.connect() as conn:
        pid = _project(conn, "judged")
        _contract(conn, pid)
        state = controller.settle(conn, pid)
        assert state["verdict"] == "insufficient"
        assert state["created_work"], "an open item must queue work"
        assert store.counts(conn, pid).get("open") == 1

        ledger.flag_accepted(conn, pid, candidate="flag{one}", source="member:m1")
        ledger.flag_accepted(conn, pid, candidate="flag{one}", source="member:m1")
        assert len(store.observations(conn, pid)) == 1

        state = controller.settle(conn, pid)
        assert state["verdict"] == "supported"
        assert store.verdict(conn, pid) == "supported"
        summary = controller.summary(conn, pid)
        assert summary["items"][0]["result"] == "supported"


def test_platform_receipt_stays_open_until_complete(db):
    with db.connect() as conn:
        pid = _project(conn, "platform")
        store.create_contract(
            conn,
            pid,
            objective="solve it",
            policy="platform_flags",
            items=flag_items(policy="platform_flags", external_id="7"),
        )
        ledger.platform_receipt(
            conn, pid, candidate="flag{p}", status="correct", complete=False,
            source="platform:gzctf", receipt_id=1,
        )
        state = controller.recompute(conn, pid)
        assert state["verdict"] == "insufficient"
        assert state["judgments"][0].gaps == ("partial_receipt",)

        ledger.platform_receipt(
            conn, pid, candidate="flag{p}", status="correct", complete=True,
            source="platform:gzctf", receipt_id=2,
        )
        state = controller.recompute(conn, pid)
        assert state["verdict"] == "supported"


def test_stale_computation_cannot_lower_the_persisted_version(db):
    with db.connect() as conn:
        pid = _project(conn, "versioned")
        _contract(conn, pid, objective="v1")
        stale = controller.recompute(conn, pid)
        assert stale["contract"].version == 1
        assert stale["verdict"] == "insufficient"
        _contract(conn, pid, objective="v2")
        ledger.flag_accepted(conn, pid, candidate="flag{two}", source="member:m2")
        fresh = controller.recompute(conn, pid)
        assert fresh["contract"].version == 2
        assert fresh["verdict"] == "supported"
    # A writer that computed version 1 finishes after version 2 was saved.
    with db.connect() as conn:
        store.save_judgments(conn, pid, stale["judgments"], contract_version=1)
        store.set_verdict(conn, pid, stale["verdict"], contract_version=1)
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT contract_version FROM foundation_judgments WHERE project_id = %s",
            (pid,),
        ).fetchall()
        assert rows and {row["contract_version"] for row in rows} == {2}
        assert store.verdict(conn, pid) == "supported"


def test_stale_computation_cannot_insert_judgments_for_an_old_contract(db):
    with db.connect() as conn:
        pid = _project(conn, "stale-insert")
        _contract(conn, pid, objective="v1")
        contract, items = store.current_contract(conn, pid)
        stale = evaluate(contract, items, store.observations(conn, pid))
        assert store.judgments(conn, pid) == []
        _contract(conn, pid, objective="v2")
        store.save_judgments(conn, pid, stale, contract_version=1)
        assert store.judgments(conn, pid) == []


def test_work_leases_are_exclusive_and_reclaimable(db):
    with db.connect() as conn:
        pid = _project(conn, "leased")
        _contract(conn, pid)
        controller.settle(conn, pid)
        work = store.open_work(conn, pid)[0]
        token = store.claim_work(conn, pid, work.id, "m1", lease_owner="owner", timeout=60)
        assert token
        assert store.claim_work(conn, pid, work.id, "m2", lease_owner="owner2", timeout=60) is None
        assert store.heartbeat_work(conn, pid, work.id, lease_owner="owner", lease_token=token, timeout=60)
        assert store.finish_work(conn, pid, work.id, lease_token=token)
        assert store.counts(conn, pid).get("done") == 1
        assert store.open_work(conn, pid) == []


def test_current_contract_and_add_item_need_the_first_version(db):
    with db.connect() as conn:
        pid = _project(conn, "unversioned")
        assert store.current_contract(conn, pid) == (None, [])
        assert store.add_item(conn, pid, key="goal:manual", kind="goal") is None

        _contract(conn, pid)
        item = store.add_item(
            conn,
            pid,
            key="goal:manual",
            kind="goal",
            target={"description": "manually added"},
            criteria={"description": "manually added"},
        )
        assert item is not None and item.key == "goal:manual"
        # The unique item key keeps a second add a no-op instead of an error.
        assert store.add_item(conn, pid, key="goal:manual", kind="goal") is None
        contract, items = store.current_contract(conn, pid)
        assert contract.version == 1
        assert [entry.key for entry in items] == ["flag", "goal:manual"]


def test_observations_filter_by_item_and_page(db):
    with db.connect() as conn:
        pid = _project(conn, "paged")
        _contract(conn, pid)
        candidate = ledger.flag_candidate(
            conn, pid, candidate="flag{a}", status="rejected", source="member:m1"
        )
        accepted = ledger.flag_accepted(conn, pid, candidate="flag{a}", source="member:m1")
        evidence = ledger.evidence_recorded(conn, pid, key="ev-1", digest="a" * 64)
        assert candidate and accepted and evidence

        assert [item.kind for item in store.observations(conn, pid, item_key="flag")] == [
            "flag_candidate",
            "flag_accepted",
        ]
        assert [item.id for item in store.observations(conn, pid, after=accepted)] == [evidence]
        assert len(store.observations(conn, pid, limit=1)) == 1


def test_verdict_can_be_persisted_without_a_contract_guard(db):
    with db.connect() as conn:
        pid = _project(conn, "raw-verdict")
        _contract(conn, pid)
        store.set_verdict(conn, pid, "supported")
        assert store.verdict(conn, pid) == "supported"
        store.set_verdict(conn, pid, "insufficient", contract_version=1)
        assert store.verdict(conn, pid) == "insufficient"


def test_expired_and_released_work_returns_to_the_open_pool(db):
    with db.connect() as conn:
        pid = _project(conn, "expiring")
        _contract(conn, pid)
        controller.settle(conn, pid)
        work = store.open_work(conn, pid)[0]
        token = store.claim_work(conn, pid, work.id, "m1", lease_owner="owner", timeout=60)
        assert token
        assert store.adopt_work(conn, pid, work.id, "m1", lease_owner="owner") == token
        assert store.adopt_work(conn, pid, work.id, "m2", lease_owner="other") is None
        assert [entry.id for entry in store.claimed_work(conn, pid)] == [work.id]

        conn.execute(
            "UPDATE foundation_work SET lease_expires_at = now() - interval '1 minute' "
            "WHERE project_id = %s AND id = %s",
            (pid, work.id),
        )
        assert store.claimed_work(conn, pid) == []
        assert store.expire_work(conn, pid) == 1
        assert [entry.status for entry in store.open_work(conn, pid)] == ["open"]
        assert store.expire_work(conn) == 0

        assert store.claim_work(conn, pid, work.id, "m2", lease_owner="owner2", timeout=60)
        assert store.release_all_work(conn, pid) == 1
        assert store.release_all_work(conn, pid) == 0
        assert store.work_row(conn, pid, work.id).status == "open"
        assert store.work_row(conn, pid, 2**62) is None


def test_flag_candidates_are_recorded_once_per_submission(db):
    with db.connect() as conn:
        pid = _project(conn, "candidates")
        _contract(conn, pid)
        first = ledger.flag_candidate(
            conn, pid, candidate="flag{one}", status="rejected", source="member:amber", submission_id=7
        )
        assert first is not None
        again = ledger.flag_candidate(
            conn, pid, candidate="flag{one}", status="rejected", source="member:amber", submission_id=7
        )
        assert again is None
        assert ledger.candidate_digest("") is None
        assert ledger.candidate_digest("flag{one}") == hashlib.sha256(b"flag{one}").hexdigest()

        # A contract without a flag item records the candidate under the default key.
        goals_pid = project_store.create_project(
            conn,
            "Goal ledger",
            "scope: example.test",
            "own the host",
            "pentest",
            pentest_setup={"goals": ["get a shell"]},
        )
        recorded = ledger.flag_candidate(
            conn, goals_pid, candidate="flag{x}", status="accepted", source="runtime"
        )
        assert recorded is not None
        observation = store.observations(conn, goals_pid, item_key="flag")[0]
        assert observation.source_kind == "runtime"


def test_goal_items_are_built_from_descriptions(db):
    with db.connect() as conn:
        pid = _project(conn, "pentest")
        items = goal_items(["get shell", "dump database", "get shell", "", "   "])
        assert [entry["key"] for entry in items] == [
            item_key_for_goal("get shell"),
            item_key_for_goal("dump database"),
        ]
        store.create_contract(conn, pid, objective="pentest", policy="goals", items=items)
        contract, stored = store.current_contract(conn, pid)
        assert contract.policy == "goals"
        assert all(item.kind == "goal" for item in stored)

        by_key = {item.key: item for item in stored}
        assert work_question(by_key[item_key_for_goal("dump database")]) == "dump database"
        flag = Item(project_id=pid, contract_version=1, key="flag", kind="flag")
        assert work_question(flag) == "Obtain and submit the flag for this challenge."
        objective = Item(project_id=pid, contract_version=1, key="objective:1", kind="objective")
        assert work_question(objective) == "objective:1"


def test_mirroring_is_best_effort_when_no_ledger_is_available(db, monkeypatch):
    monkeypatch.setattr(shadow, "ledger", lambda: None)
    with db.connect() as conn:
        pid = _project(conn, "shadow-off")
        _contract(conn, pid)
        ledger.evidence_recorded(conn, pid, key="ev-1", digest="a" * 64)
        work_id = store.ensure_work(conn, pid, "flag", "find the flag")
        token = store.claim_work(conn, pid, work_id, "amber", lease_owner="owner")
        assert store.finish_work(conn, pid, work_id, lease_token=token)
        state = controller.recompute(conn, pid)
    # The application stays the only writer of record: nothing above raised.
    assert state["verdict"] == "insufficient"
    with db.connect() as conn:
        assert store.counts(conn, pid) == {"done": 1}


def test_shadow_ledger_probes_once_and_stays_off_without_a_dsn(monkeypatch):
    for name in ("IPC_SHADOW_DSN", "IPC_DATABASE_URL", "IPC_TEST_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    shadow.reset()
    try:
        assert shadow.ledger() is None
        assert shadow.ledger() is None
        shadow.mirror_observation("scope", "obs-1", "flag_accepted", {})
        shadow.mirror_judgments("scope", [])
        shadow.mirror(None, "proj_1")
    finally:
        shadow.reset()


def test_shadow_ledger_ignores_writes_before_it_starts():
    shadow_ledger = shadow.ShadowLedger("postgresql://unused")
    shadow_ledger.mirror_work("scope", [{"item_key": "flag", "status": "open"}])
    shadow_ledger.mirror_observation("scope", "obs-1", "flag_accepted", {"a": 1})
    shadow_ledger.mirror_judgment("scope", "flag", "supported", "")
    shadow_ledger.close()
    assert shadow_ledger.failed is False


def _read_shadow(project_id: str):
    from ipc_sdk import Client, ModelConfig

    dsn = os.environ.get("IPC_DATABASE_URL") or os.environ.get("IPC_TEST_DATABASE_URL")

    async def read():
        async with Client(ModelConfig("mock"), dsn) as client:
            return await client.work_items(project_id)

    deadline = time.monotonic() + 10
    while True:
        rows = asyncio.run(read())
        if rows or time.monotonic() > deadline:
            return rows
        time.sleep(0.2)


def _sdk_schema_version() -> int | None:
    """Version the installed binding expects; CI builds the wheel from source."""

    from ipc_sdk import Client, ModelConfig

    dsn = os.environ.get("IPC_DATABASE_URL") or os.environ.get("IPC_TEST_DATABASE_URL")

    async def probe():
        client = Client(ModelConfig("mock"), dsn)
        await client.__aenter__()
        await client.__aexit__()

    try:
        asyncio.run(probe())
    except Exception as exc:  # noqa: BLE001 - version mismatch surfaces as SdkError
        message = str(exc)
        if "schema version" in message:
            return None
        raise
    return 1


def test_work_transitions_mirror_into_the_sdk_ledger(db):
    if _sdk_schema_version() is None:
        pytest.skip("the installed ipc-sdk wheel predates the current SDK schema")
    shadow.reset()
    try:
        with db.connect() as conn:
            pid = _project(conn, "shadow")
            work_id = store.ensure_work(conn, pid, "flag", "find the flag")
            token = store.claim_work(
                conn, pid, work_id, "amber", lease_owner="shadow-test"
            )
            assert token
            assert store.finish_work(conn, pid, work_id, lease_token=token)

        rows = _read_shadow(pid)
        assert [
            (row["item_key"], row["status"], row["attempts"]) for row in rows
        ] == [("flag", "done", 1)]
    finally:
        shadow.reset()
