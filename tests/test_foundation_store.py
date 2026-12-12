from __future__ import annotations

import pytest

from backend.blackboard import graph_store
from backend.foundation import controller, ledger, store
from backend.foundation.contracts import flag_items
from backend.persistence.database import Database

pytestmark = pytest.mark.postgres


def _project(conn, title="foundation") -> str:
    return graph_store.create_project(conn, title, "origin text", "goal text", "web")


def test_contract_is_versioned_and_switches_the_engine():
    database = Database().configure()
    try:
        with database.connect() as conn:
            pid = _project(conn)
            assert store.engine(conn, pid) == "legacy"
            first = store.create_contract(
                conn,
                pid,
                objective="goal text",
                policy="verified_flag",
                items=flag_items(policy="verified_flag"),
            )
            assert first.version == 1
            assert store.engine(conn, pid) == "foundation"
            contract, items = store.current_contract(conn, pid)
            assert contract.version == 1
            assert [item.key for item in items] == ["flag"]
            second = store.create_contract(
                conn,
                pid,
                objective="goal text v2",
                policy="verified_flag",
                items=flag_items(policy="verified_flag"),
            )
            assert second.version == 2
            contract, items = store.current_contract(conn, pid)
            assert contract.objective == "goal text v2"
            assert len(items) == 1
    finally:
        database.close()


def test_observations_are_deduped_and_drive_the_verdict():
    database = Database().configure()
    try:
        with database.connect() as conn:
            pid = _project(conn, "judged")
            store.create_contract(
                conn,
                pid,
                objective="solve it",
                policy="verified_flag",
                items=flag_items(policy="verified_flag"),
            )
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
    finally:
        database.close()


def test_platform_receipt_stays_open_until_complete():
    database = Database().configure()
    try:
        with database.connect() as conn:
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
    finally:
        database.close()


def test_work_leases_are_exclusive_and_reclaimable():
    database = Database().configure()
    try:
        with database.connect() as conn:
            pid = _project(conn, "leased")
            store.create_contract(
                conn,
                pid,
                objective="solve it",
                policy="verified_flag",
                items=flag_items(policy="verified_flag"),
            )
            controller.settle(conn, pid)
            work = store.open_work(conn, pid)[0]
            token = store.claim_work(conn, pid, work.id, "m1", lease_owner="owner", timeout=60)
            assert token
            assert store.claim_work(conn, pid, work.id, "m2", lease_owner="owner2", timeout=60) is None
            assert store.heartbeat_work(conn, pid, work.id, lease_owner="owner", lease_token=token, timeout=60)
            assert store.finish_work(conn, pid, work.id, lease_token=token)
            assert store.counts(conn, pid).get("done") == 1
            assert store.open_work(conn, pid) == []
    finally:
        database.close()


def test_goal_items_are_built_from_descriptions():
    database = Database().configure()
    try:
        with database.connect() as conn:
            pid = _project(conn, "pentest")
            from backend.foundation.contracts import goal_items

            items = goal_items(["get shell", "dump database", "get shell"])
            assert len(items) == 2
            store.create_contract(conn, pid, objective="pentest", policy="goals", items=items)
            contract, stored = store.current_contract(conn, pid)
            assert contract.policy == "goals"
            assert all(item.kind == "goal" for item in stored)
    finally:
        database.close()
