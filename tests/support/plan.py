from __future__ import annotations

import pytest
from psycopg.types.json import Jsonb

from backend.competition.fixture import FixturePlatform
from backend.core.config import RuntimeConfig
from backend.foundation import store as foundation_store
from backend.platform.mapping import PlatformChallenge
from tests.support.competition import new_fixture_service

pytestmark = pytest.mark.postgres



@pytest.fixture
def planning(tmp_path):
    """A started fixture run with one challenge, one seat and one open work unit."""
    platform = FixturePlatform(
        [
            PlatformChallenge(
                external_id="plans",
                title="Plans",
                category="web",
                description="fixture",
            )
        ]
    )
    db, service, state, _ops, workflow = new_fixture_service(tmp_path, platform, "plans")
    state.config.runtime = RuntimeConfig(
        memory_inject_mode="off", no_progress_nudge_plans=0
    )
    run = service.start(workflow, "test-plan-ledger")["run"]
    service.tick()
    challenge = service.store.challenges(run["id"])[0]
    seat = next(
        s
        for s in service.store.assignments(run["id"], active_only=True)
        if s["role"] == "primary"
    )
    with db.connect() as conn:
        work_id = foundation_store.ensure_work(
            conn, challenge["project_id"], "flag", "explore the challenge"
        )
        conn.execute(
            "UPDATE competition_challenges SET metadata=metadata || %s WHERE id=%s",
            (Jsonb({"attempts": 2}), challenge["id"]),
        )
    try:
        yield service, run, challenge, seat, work_id
    finally:
        service.shutdown()
        db.close()


def finish(service, run, seat, iid, n, *, steps=1, claimed=True, repeats=()):
    """Finish one plan task so the service can project its events."""
    task = service.store.begin_plan_task(seat, f"task-{n}", iid)
    if claimed:
        task["claimed_intents"] = [iid]
    service.store.finish_plan_task(seat, task, steps=steps, repeated_paths=repeats)
    service._process_plan_events(run)
    return task
