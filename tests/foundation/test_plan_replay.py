"""Plan-ledger behaviour: ignored retries retire a binding, 18 traces replay.

The replay drives scripted challenge traces through the real coordinator and
PostgreSQL. It verifies deterministic transitions and observability; it does not
measure live model success, human false-exhaustion judgments or real benchmark
deltas.
"""

from __future__ import annotations

import pytest

from backend.core.config import RuntimeConfig
from backend.foundation import store as foundation_store
from backend.foundation.models import OBS_EVIDENCE_RECORDED, OBS_OPERATOR_HINT, SOURCE_TOOL
from backend.projects import store as project_store
from tests.support.plan import finish, planning as planning_fixture

pytestmark = pytest.mark.postgres

planning = planning_fixture


def test_three_ignored_retries_same_plan_then_retire(planning):
    service, run, challenge, seat, iid = planning
    plan = service.store.append_plan(
        run["id"],
        challenge["id"],
        source="human",
        member=seat["member"],
        directions=["validate"],
        must_intents=[iid],
        ban_repeats=["/admin"],
    )
    for n in range(1, 4):
        finish(service, run, seat, iid, n, claimed=False)
        current = service.store.recent_plans(challenge["id"])[0]
        assert current["id"] == plan["id"] and current["misses"] == n
        if n < 3:
            assert current["retired_at"] is None
            replacement = service.store.append_plan(
                run["id"],
                challenge["id"],
                source="member",
                member=seat["member"],
                directions=["replacement"],
            )
            assert replacement["id"] == plan["id"]
        else:
            assert current["retired_at"] is not None
    assert service.store.plan_metrics(run["id"])["binding_tightened"] == 2
    assert service.store.plan_metrics(run["id"])["binding_retired"] == 1
    new = service.store.append_plan(
        run["id"],
        challenge["id"],
        source="member",
        member=seat["member"],
        directions=["replacement"],
    )
    assert new["seq"] == plan["seq"] + 1
    with service.state.db.connect() as conn:
        hints = [
            str((observation.payload or {}).get("content") or "")
            for observation in foundation_store.observations(
                conn, challenge["project_id"]
            )
            if observation.kind == OBS_OPERATOR_HINT
        ]
    assert any("禁止重复：/admin" in hint for hint in hints)


@pytest.mark.parametrize("steps,count,outcome", [(1, 5, "executed"), (0, 3, "empty")])
def test_execution_or_empty_never_accumulates_binding_misses(
    planning, steps, count, outcome
):
    service, run, challenge, seat, iid = planning
    service.store.append_plan(
        run["id"],
        challenge["id"],
        source="member",
        member=seat["member"],
        directions=["test"],
    )
    for n in range(count):
        finish(service, run, seat, iid, n, steps=steps)
    current = service.store.recent_plans(challenge["id"])[0]
    assert current["outcome"] == outcome and current["misses"] == 0
    assert service.store.challenges(run["id"])[0]["metadata"]["idle_plans"] == count
    if not steps:
        assert (
            service.store.plan_metrics(run["id"])["event_counts"][
                "challenge.plan_empty"
            ]
            == count
        )


@pytest.mark.parametrize("threshold,expected_exhausted", [(0, 0), (6, 9)])
def test_eighteen_challenge_replay(planning, threshold, expected_exhausted):
    service, run, initial, _seat, _iid = planning
    service.state.config.runtime = RuntimeConfig(
        graph_idle_empty_plans=threshold, memory_inject_mode="off"
    )
    service.store.release_challenge_assignments(run["id"], initial["id"])
    service.store.set_challenge_state(initial["id"], "cancelled")
    for index in range(18):
        row = service.store.register_challenge(
            run["id"],
            f"replay-{index}",
            {"title": f"trace {index}", "category": "web", "attempts": 2},
        )
        with service.state.db.connect() as conn:
            pid = project_store.create_project(
                conn, f"trace {index}", "scripted trace", "verify evidence", "web"
            )
            work_id = foundation_store.ensure_work(
                conn, pid, "flag", "validate distinct evidence"
            )
        service.store.link_project(row["id"], pid)
        service.store.mark_ready(row["id"])
        seat = service.store.assign(run["id"], row["id"], "amber", service.owner)
        challenge = next(
            c for c in service.store.challenges(run["id"]) if c["id"] == row["id"]
        )
        band = index % 6
        plan = service.store.append_plan(
            run["id"],
            row["id"],
            source="human",
            member="amber",
            directions=["verify an independent signal"],
            must_intents=[str(work_id)] if band == 4 else [],
        )
        service.store.begin_plan_task(seat, f"initial-{index}", str(work_id))
        if band < 2:
            with service.state.db.connect() as conn:
                foundation_store.record(
                    conn,
                    pid,
                    kind=OBS_EVIDENCE_RECORDED,
                    source_kind=SOURCE_TOOL,
                    payload={"summary": "an independently observed signal"},
                )
            finish(service, run, seat, str(work_id), f"{index}-progress")
        elif band == 4:
            finish(service, run, seat, str(work_id), f"{index}-ignored", claimed=False)
            assert service.store.recent_plans(row["id"])[0]["id"] == plan["id"]
            with service.state.db.connect() as conn:
                foundation_store.record(
                    conn,
                    pid,
                    kind=OBS_EVIDENCE_RECORDED,
                    source_kind=SOURCE_TOOL,
                    payload={"summary": "the tightened binding was executed"},
                )
            finish(service, run, seat, str(work_id), f"{index}-recovered")
        else:
            for turn in range(6):
                finish(
                    service,
                    run,
                    seat,
                    str(work_id),
                    f"{index}-{turn}",
                    steps=0 if band == 5 else 1,
                )
        service.store.release_challenge_assignments(run["id"], challenge["id"])
    metrics = service.store.plan_metrics(run["id"])
    assert metrics["exhausted_challenges"] == expected_exhausted
    assert metrics["binding_tightened"] == 3
    assert metrics["binding_retired"] == 0
    assert metrics["outcomes"]["oracle"] == 9
    service._write_run_summary(run)
    summary = [
        e
        for e in service.store.run_events(run["id"], limit=1000)
        if e["kind"] == "run.summary"
    ][-1]
    assert summary["payload"]["exhausted_challenges"] == expected_exhausted
    assert summary["payload"]["binding_tightened"] == 3


def test_no_progress_nudge_at_three_and_graph_idle_at_six(planning):
    service, run, challenge, seat, iid = planning
    service.state.config.runtime = RuntimeConfig(
        memory_inject_mode="off",
        graph_idle_empty_plans=6,
        no_progress_nudge_plans=3,
    )
    for n in range(2):
        finish(service, run, seat, iid, n, steps=1)
    row = next(c for c in service.store.challenges(run["id"]) if c["id"] == challenge["id"])
    assert row["metadata"]["idle_plans"] == 2
    assert not row["metadata"].get("no_progress_nudged")

    finish(service, run, seat, iid, 2, steps=1)
    row = next(c for c in service.store.challenges(run["id"]) if c["id"] == challenge["id"])
    assert row["metadata"]["idle_plans"] == 3
    assert row["metadata"]["no_progress_nudged"] is True
    assert row["metadata"]["no_progress_nudge_count"] == 1
    plans = service.store.recent_plans(challenge["id"])
    assert plans[0]["evidence"].get("no_progress_nudge") is True
    assert "催换方向" in " ".join(plans[0]["directions"])
    events = service.store.run_events(run["id"], limit=1000)
    assert sum(e["kind"] == "challenge.no_progress_nudged" for e in events) == 1
    with service.state.db.connect() as connection:
        hints = foundation_store.observations(connection, challenge["project_id"])
    assert any(
        getattr(item, "kind", "") == OBS_OPERATOR_HINT
        and "催换方向" in str((getattr(item, "payload", {}) or {}).get("content", ""))
        for item in hints
    )

    for n in range(3, 6):
        finish(service, run, seat, iid, n, steps=1)
    row = next(c for c in service.store.challenges(run["id"]) if c["id"] == challenge["id"])
    assert row["state"] == "exhausted"
    events = service.store.run_events(run["id"], limit=1000)
    assert sum(e["kind"] == "challenge.no_progress_nudged" for e in events) == 1
