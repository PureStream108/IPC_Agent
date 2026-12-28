from __future__ import annotations

import copy
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from psycopg.types.json import Jsonb

from backend.persistence.database import Database
from backend.projects.ids import next_project_id, utcnow
from backend.workers import diamond_observer as obs

pytestmark = pytest.mark.postgres

READONLY_TABLES = (
    "projects",
    "foundation_contracts",
    "foundation_items",
    "foundation_observations",
    "foundation_judgments",
    "project_state",
    "worker_runs",
    "worker_states",
    "worker_outcomes",
    "advisor_requests",
    "advisor_briefs",
    "worker_inbox",
)


@pytest.fixture
def db():
    database = Database().configure(skip_if_migrated=True)
    try:
        yield database
    finally:
        database.close()


def _project(conn, title="observer") -> str:
    pid = next_project_id(conn)
    now = utcnow()
    conn.execute(
        "INSERT INTO projects (id, title, category, status, log_filename, created_at, updated_at) "
        "VALUES (%s, %s, 'web', 'created', %s, %s, %s)",
        (pid, title, f"{pid}.jsonl", now, now),
    )
    return pid


def _add_contract(conn, pid, *, version=1, objective="Find the flag", items=None):
    now = utcnow()
    conn.execute(
        "INSERT INTO foundation_contracts "
        "(project_id, version, objective, scope, policy, permissions, budget, stop_conditions, "
        " created_by, change_reason, created_at) "
        "VALUES (%s, %s, %s, 'web target', 'read-only first', %s, %s, %s, 'operator', %s, %s)",
        (
            pid,
            version,
            objective,
            Jsonb({"scope_epoch": 1}),
            Jsonb({"tokens": 10000}),
            Jsonb(["stop when flag verified"]),
            f"version {version}",
            now,
        ),
    )
    for key, kind, required in items or (("flag", "flag", True), ("web", "goal", True)):
        conn.execute(
            "INSERT INTO foundation_items "
            "(project_id, contract_version, item_key, kind, required, target, criteria, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (pid, version, key, kind, required, Jsonb({"host": "target.test"}), Jsonb({"text": f"prove {key}"}), now),
        )


def _judgment(conn, pid, key, *, result="insufficient", refs=(), gaps=("not_evaluated",), watermark=0, version=1):
    conn.execute(
        "INSERT INTO foundation_judgments "
        "(project_id, item_key, contract_version, result, refs, gaps, watermark, evaluated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (project_id, item_key) DO UPDATE SET "
        "contract_version = EXCLUDED.contract_version, result = EXCLUDED.result, "
        "refs = EXCLUDED.refs, gaps = EXCLUDED.gaps, watermark = EXCLUDED.watermark, "
        "evaluated_at = EXCLUDED.evaluated_at",
        (pid, key, version, result, Jsonb(list(refs)), Jsonb(list(gaps)), watermark, utcnow()),
    )


def _observation(conn, pid, *, kind="flag_evidence", item_key="flag", summary="flag proof", version=1):
    row = conn.execute(
        "INSERT INTO foundation_observations "
        "(project_id, contract_version, kind, source_kind, source_ref, item_key, payload, observed_at, dedupe_key) "
        "VALUES (%s, %s, %s, 'tool', 'probe', %s, %s, %s, %s) RETURNING id",
        (pid, version, kind, item_key, Jsonb({"summary": summary, "details": {"ok": True}}), utcnow(), uuid.uuid4().hex),
    ).fetchone()
    return int(row["id"])


def _worker(conn, pid, slot, *, phase="EXPLORER", status="active", focus="", next_action="", last_outcome_at=None, last_outcome_watermark=0):
    run = conn.execute(
        "INSERT INTO worker_runs (project_id, slot) VALUES (%s, %s) RETURNING id", (pid, slot)
    ).fetchone()
    conn.execute(
        "INSERT INTO worker_states "
        "(worker_id, project_id, slot, phase, status, focus_question, next_action, last_outcome_at, last_outcome_watermark) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (run["id"], pid, slot, phase, status, focus, next_action, last_outcome_at, last_outcome_watermark),
    )
    return int(run["id"])


def _add_advisor(conn, pid, worker_id, slot, *, direction="Probe the login form next", episode=1, status="unread"):
    request = conn.execute(
        "INSERT INTO advisor_requests (project_id, worker_slot, worker_id, reason, episode, status) "
        "VALUES (%s, %s, %s, 'bootstrap', %s, 'delivered') RETURNING id",
        (pid, slot, worker_id, episode),
    ).fetchone()
    payload = {
        "direction": direction,
        "untrusted_advice": True,
        "source": "bootstrap_advisor",
        "request_id": int(request["id"]),
    }
    brief = conn.execute(
        "INSERT INTO advisor_briefs (project_id, request_id, worker_slot, kind, payload) "
        "VALUES (%s, %s, %s, 'bootstrap', %s) RETURNING id",
        (pid, request["id"], slot, Jsonb(payload)),
    ).fetchone()
    conn.execute(
        "INSERT INTO worker_inbox (project_id, worker_slot, worker_id, brief_id, status) "
        "VALUES (%s, %s, %s, %s, %s)",
        (pid, slot, worker_id, brief["id"], status),
    )
    return int(brief["id"])


def _add_outcome(conn, pid, worker_id, slot, *, kind="progress", summary="tested login", watermark=1):
    conn.execute(
        "INSERT INTO worker_outcomes "
        "(project_id, worker_id, slot, kind, source_kind, source_ref, dedupe_key, payload) "
        "VALUES (%s, %s, %s, %s, 'worker', %s, %s, %s)",
        (pid, worker_id, slot, kind, f"worker:{slot}", uuid.uuid4().hex, Jsonb({"summary": summary})),
    )


def _set_state(conn, pid, revision, topology, attempts, frontier):
    conn.execute(
        "INSERT INTO project_state (project_id, revision, topology, attempts, frontier, computed_at) "
        "VALUES (%s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (project_id) DO UPDATE SET revision = EXCLUDED.revision, "
        "topology = EXCLUDED.topology, attempts = EXCLUDED.attempts, frontier = EXCLUDED.frontier, "
        "computed_at = EXCLUDED.computed_at",
        (pid, revision, Jsonb(topology), Jsonb(attempts), Jsonb(frontier), utcnow()),
    )


def _readonly_snapshot(conn, pid):
    return {
        table: sorted(
            (dict(row) for row in conn.execute(f"SELECT * FROM {table} WHERE project_id = %s", (pid,)).fetchall()),
            key=lambda row: repr(row),
        )
        for table in READONLY_TABLES
        if table != "projects"
    } | {
        "projects": [dict(row) for row in conn.execute("SELECT * FROM projects WHERE id = %s", (pid,)).fetchall()]
    }


def _summary_for(input_dict):
    snapshot = input_dict["fresh_snapshot"]
    foundation = snapshot["foundation"]
    state = snapshot["state"]
    allowed = set(input_dict["allowed_sources"])
    assert allowed
    changes = []
    for journal in input_dict.get("new_journal", [])[:10]:
        source_ref = journal.get("source_ref") or ""
        if source_ref in allowed:
            changes.append({"summary": str(journal["summary"])[:300], "refs": [source_ref]})
    required_items = [
        {
            "key": item["key"],
            "result": item["result"],
            "gaps": list(item["gaps"]),
            "refs": list(item["refs"]),
            "note": f"{item['key']} equals fresh truth",
        }
        for item in foundation["required_items"]
    ]
    workers = []
    for worker in snapshot["workers"]:
        refs = [f"worker:{worker['slot']}"]
        refs += [f"worker_outcome:{entry['id']}" for entry in worker.get("recent_outcomes", [])]
        workers.append(
            {
                "slot": worker["slot"],
                "summary": f"slot {worker['slot']} is {worker['phase']} and {worker['status']}",
                "phase": worker["phase"],
                "status": worker["status"],
                "focus": worker["focus_question"],
                "next_action": worker["next_action"],
                "last_outcome_age_seconds": worker["last_outcome_age_seconds"],
                "last_outcome_watermark": worker["last_outcome_watermark"],
                "refs": refs,
            }
        )
    return {
        "foundation": {
            "contract_version": foundation["contract_version"],
            "verdict": foundation["verdict"],
            "required_items": required_items,
            "changes": changes,
            "summary": "Foundation state follows the fresh snapshot truth.",
        },
        "state": {
            "summary": "State summary from the fresh snapshot.",
            "topology": [f"topology entries: {len(state.get('topology') or [])}"],
            "tested": [f"attempts recorded: {len(state.get('attempts') or [])}"],
            "untested": [],
            "frontier": [f"frontier entries: {len(state.get('frontier') or [])}"],
            "dead_ends": [],
            "attempts": [],
        },
        "workers": workers,
        "open_questions": ["Resolve the remaining gaps without inventing proof."],
        "pending_advice": ["Read the advisor direction before acting."],
        "next_observations": ["Request a verifiable observation for each gap."],
        "watermark": dict(input_dict["base_watermark"]),
        "sources": ["foundation", "state"],
    }


def _seed_ready_project(conn, *, workers=3):
    pid = _project(conn)
    _add_contract(conn, pid, version=1)
    first_obs = _observation(conn, pid, summary="flag proof one")
    _judgment(
        conn,
        pid,
        "flag",
        result="supported",
        refs=[f"flag_evidence/{first_obs}"],
        gaps=[],
        watermark=first_obs,
        version=1,
    )
    _judgment(conn, pid, "web", result="insufficient", gaps=["not_evaluated"], watermark=0, version=1)
    _set_state(conn, pid, 1, [{"id": "asset:web", "status": "untested"}], [], ["asset:web"])
    worker_ids = []
    outcome_at = utcnow()
    for slot in range(workers):
        worker_ids.append(
            _worker(
                conn,
                pid,
                slot,
                phase="EXPLORER",
                focus=f"slot {slot} focus",
                next_action=f"slot {slot} next",
                last_outcome_watermark=1 if slot == 1 else 0,
                last_outcome_at=outcome_at if slot == 1 else None,
            )
        )
    if workers > 1:
        _add_outcome(conn, pid, worker_ids[1], 1, watermark=1)
    return pid, worker_ids


def test_ensure_observer_window_resolution_and_metrics(db, monkeypatch):
    with db.connect() as conn:
        pid = _project(conn)
        first = obs.ensure_observer(conn, pid)
        assert first["project_id"] == pid
        assert first["revision"] == 1
        assert first["checkpoint"] == {}
        again = obs.ensure_observer(conn, pid)
        assert again["revision"] == 1
        stored = obs.ensure_observer(conn, pid, context_window_tokens=4096)
        assert stored["context_window_tokens"] == 4096

        monkeypatch.setenv(obs.CONTEXT_WINDOW_ENV, "2048")
        metrics = obs.context_metrics(conn, pid)
        assert metrics["context_window_tokens"] == 4096
        assert metrics["estimated_tokens"] == 0
        assert metrics["ratio"] == 0.0
        assert metrics["should_compact"] is False
        explicit = obs.context_metrics(conn, pid, context_window_tokens=10000)
        assert explicit["context_window_tokens"] == 10000
        assert obs.ensure_observer(conn, pid)["context_window_tokens"] == 4096

        pid2 = _project(conn, "env-window")
        obs.ensure_observer(conn, pid2)
        assert obs.context_metrics(conn, pid2)["context_window_tokens"] == 2048

        monkeypatch.delenv(obs.CONTEXT_WINDOW_ENV)
        pid3 = _project(conn, "unknown-window")
        obs.ensure_observer(conn, pid3)
        with pytest.raises(obs.ContextWindowUnknown):
            obs.context_metrics(conn, pid3)
        with pytest.raises(ValueError):
            obs.ensure_observer(conn, pid3, context_window_tokens=0)
        with pytest.raises(LookupError):
            obs.context_metrics(conn, "missing-project", 1000)


def test_sync_initial_change_feed_idempotent_and_read_only(db):
    with db.connect() as conn:
        pid, worker_ids = _seed_ready_project(conn)
        advisor_id = _add_advisor(conn, pid, worker_ids[0], 0)
        initial_observation_id = conn.execute(
            "SELECT id FROM foundation_observations WHERE project_id = %s", (pid,)
        ).fetchone()["id"]

        before = _readonly_snapshot(conn, pid)
        first = obs.sync(conn, pid, context_window_tokens=4096)
        assert first["initial"] is True
        assert first["created"] == 1
        assert len(first["journal_ids"]) == 1
        assert first["last_journal_id"] == first["journal_ids"][0]
        assert first["revision"] == 2
        row = conn.execute("SELECT * FROM diamond_observers WHERE project_id = %s", (pid,)).fetchone()
        assert row["seen"]["initialized"] is True
        assert row["last_journal_id"] == first["last_journal_id"]
        assert _readonly_snapshot(conn, pid) == before
        journal = conn.execute("SELECT * FROM diamond_journal WHERE project_id = %s", (pid,)).fetchall()
        assert len(journal) == 1
        assert journal[0]["kind"] == "snapshot"
        assert journal[0]["source_ref"] == "initial"
        assert journal[0]["incorporated_at"] is None
        assert "initial snapshot" in journal[0]["summary"]
        assert "contract v1" in journal[0]["summary"]
        for slot in (0, 1, 2):
            assert f"slot {slot}" in journal[0]["summary"]
        assert journal[0]["payload"]["initial"] is True
        assert journal[0]["payload"]["advisor_brief_count"] == 1
        assert [entry["id"] for entry in journal[0]["payload"]["observations"]] == [initial_observation_id]
        assert "flag proof one" in journal[0]["payload"]["observations"][0]["summary"]
        assert [entry["id"] for entry in journal[0]["payload"]["advisor_briefs"]] == [advisor_id]

        observer_after_first = dict(row)
        again = obs.sync(conn, pid)
        assert again["initial"] is False
        assert again["created"] == 0
        assert again["journal_ids"] == []
        assert again["revision"] == first["revision"]
        assert again["last_journal_id"] == first["last_journal_id"]
        assert conn.execute("SELECT count(*) AS n FROM diamond_journal WHERE project_id = %s", (pid,)).fetchone()["n"] == 1
        observer_after_again = conn.execute(
            "SELECT * FROM diamond_observers WHERE project_id = %s", (pid,)
        ).fetchone()
        assert observer_after_again["revision"] == observer_after_first["revision"]
        assert observer_after_again["last_journal_id"] == observer_after_first["last_journal_id"]
        assert observer_after_again["seen"] == observer_after_first["seen"]

        new_obs = _observation(conn, pid, summary="fresh flag proof beta", version=2)
        _add_contract(
            conn,
            pid,
            version=2,
            objective="Find the flag before the deadline",
            items=(("flag", "flag", True), ("web", "goal", True), ("admin", "goal", True)),
        )
        _judgment(
            conn,
            pid,
            "flag",
            result="supported",
            refs=[f"flag_evidence/{new_obs}"],
            gaps=[],
            watermark=new_obs,
            version=2,
        )
        _judgment(conn, pid, "web", result="contradicted", gaps=[], watermark=new_obs, version=2)
        conn.execute("UPDATE projects SET verdict = 'inconclusive' WHERE id = %s", (pid,))
        _set_state(conn, pid, 2, [{"id": "asset:web", "status": "tested"}], [{"id": "attempt:1", "result": "denied"}], [])
        conn.execute(
            "UPDATE worker_states SET phase = 'EXECUTE', status = 'waiting', focus_question = 'new focus', "
            "next_action = 'new next', last_outcome_at = %s, last_outcome_watermark = %s WHERE project_id = %s AND slot = 1",
            (utcnow(), new_obs, pid),
        )
        _add_outcome(conn, pid, worker_ids[1], 1, summary="new worker summary", watermark=new_obs)
        new_brief = _add_advisor(conn, pid, worker_ids[2], 2, direction="Check the admin panel now")

        before_change_sync = _readonly_snapshot(conn, pid)
        changed = obs.sync(conn, pid)
        assert changed["initial"] is False
        assert changed["created"] == len(changed["journal_ids"]) == 8
        assert len(set(changed["journal_ids"])) == 8
        assert _readonly_snapshot(conn, pid) == before_change_sync

        rows = conn.execute(
            "SELECT id, kind, source_ref, summary, payload FROM diamond_journal WHERE project_id = %s ORDER BY id",
            (pid,),
        ).fetchall()
        new_rows = [row for row in rows if row["id"] > first["last_journal_id"]]
        counts = {}
        for row in new_rows:
            counts[row["kind"]] = counts.get(row["kind"], 0) + 1
        assert counts == {
            "foundation_contract": 1,
            "foundation_verdict": 1,
            "foundation_judgment": 2,
            "foundation_observation": 1,
            "project_state": 1,
            "worker_state": 1,
            "advisor_brief": 1,
        }

        by_kind = {row["kind"]: row for row in new_rows if row["kind"] != "foundation_judgment"}
        assert "v1 -> v2" in by_kind["foundation_contract"]["summary"]
        assert by_kind["foundation_contract"]["payload"]["contract"]["objective"] == "Find the flag before the deadline"
        assert by_kind["foundation_verdict"]["payload"] == {"previous": None, "verdict": "inconclusive"}
        observation_row = by_kind["foundation_observation"]
        assert observation_row["source_ref"] == f"flag_evidence/{new_obs}"
        assert observation_row["payload"]["id"] == new_obs
        assert "fresh flag proof beta" in observation_row["summary"]
        assert by_kind["project_state"]["payload"]["revision"] == 2
        assert by_kind["project_state"]["payload"]["previous_revision"] == 1
        assert by_kind["project_state"]["payload"]["frontier"] == []
        assert by_kind["worker_state"]["payload"]["slot"] == 1
        assert "EXECUTE" in by_kind["worker_state"]["summary"]
        assert "waiting" in by_kind["worker_state"]["summary"]
        assert "phase" in by_kind["worker_state"]["payload"]["changed"]
        assert by_kind["advisor_brief"]["payload"]["brief_id"] == new_brief
        assert by_kind["advisor_brief"]["payload"]["inbox_status"] == "unread"
        judgment_rows = [row for row in new_rows if row["kind"] == "foundation_judgment"]
        assert {row["source_ref"] for row in judgment_rows} == {"judgment:flag", "judgment:web"}
        flag_event = next(row for row in judgment_rows if row["source_ref"] == "judgment:flag")
        assert flag_event["payload"]["judgment"]["result"] == "supported"
        assert flag_event["payload"]["judgment"]["contract_version"] == 2
        assert flag_event["payload"]["previous"]["contract_version"] == 1

        stable = obs.sync(conn, pid)
        assert stable["created"] == 0
        assert conn.execute("SELECT count(*) AS n FROM diamond_journal WHERE project_id = %s", (pid,)).fetchone()["n"] == 9


def test_context_metrics_6000_boundary_skips_until_sixty_percent(db):
    calls = []

    def summarize(input_dict):
        calls.append(input_dict)
        return _summary_for(input_dict)

    with db.connect() as conn:
        pid = _project(conn)
        obs.ensure_observer(conn, pid, context_window_tokens=10000)

    below = obs.compact(
        db, pid, summarize, context_window_tokens=10000, fixed_overhead_tokens=5999
    )
    assert below["status"] == "skipped"
    assert below["reason"] == "below_threshold"
    assert below["ratio"] == pytest.approx(0.5999)
    assert below["threshold_tokens"] == 6000.0
    assert below["estimated_tokens"] == 5999
    assert calls == []
    with db.connect() as conn:
        metrics = obs.context_metrics(conn, pid, 10000, fixed_overhead_tokens=5999)
        assert metrics["ratio"] == pytest.approx(0.5999)
        assert metrics["should_compact"] is False
        assert conn.execute("SELECT count(*) AS n FROM diamond_compactions WHERE project_id = %s", (pid,)).fetchone()["n"] == 0
        assert conn.execute("SELECT compaction_in_progress FROM diamond_observers WHERE project_id = %s", (pid,)).fetchone()["compaction_in_progress"] is False

    at_sixty = obs.compact(
        db, pid, summarize, context_window_tokens=10000, fixed_overhead_tokens=6000
    )
    assert at_sixty["status"] == "success"
    assert at_sixty["ratio"] == pytest.approx(0.6)
    assert at_sixty["context_tokens"] == 6000
    assert len(calls) == 1
    assert calls[0]["base_watermark"] == {"revision": 1, "journal_id": 0}
    assert calls[0]["fresh_snapshot"]["workers"] == []
    assert calls[0]["fresh_snapshot"]["foundation"]["required_items"] == []
    assert at_sixty["checkpoint"]["workers"] == []
    assert at_sixty["incorporated"] == 0
    assert at_sixty["watermark"] == 0

    with db.connect() as conn:
        row = conn.execute("SELECT * FROM diamond_observers WHERE project_id = %s", (pid,)).fetchone()
        assert row["checkpoint"] == at_sixty["checkpoint"]
        assert row["checkpoint_watermark"] == 0
        assert row["compaction_in_progress"] is False
        assert row["compaction_owner"] is None
        assert row["last_compaction_error"] is None
        assert conn.execute("SELECT count(*) AS n FROM diamond_checkpoints WHERE project_id = %s", (pid,)).fetchone()["n"] == 1
        assert conn.execute("SELECT count(*) AS n FROM diamond_compactions WHERE project_id = %s AND status = 'success'", (pid,)).fetchone()["n"] == 1


def test_compact_success_keeps_concurrent_append_and_blocks_reentry(db):
    with db.connect() as conn:
        pid, worker_ids = _seed_ready_project(conn)
        first = obs.sync(conn, pid, context_window_tokens=100)

    captured = {}
    calls = []

    def summarize(input_dict):
        calls.append(input_dict)
        assert input_dict["base_watermark"]["journal_id"] == first["last_journal_id"]
        assert input_dict["previous_checkpoint"] == {}
        assert [entry["kind"] for entry in input_dict["new_journal"]] == ["snapshot"]
        inner_db = Database().configure(skip_if_migrated=True)
        try:
            reentry = obs.compact(inner_db, pid, lambda inner: _summary_for(inner), force=True)
            captured["reentry"] = reentry
            assert reentry["status"] == "busy"
            captured["owner"] = reentry["compaction_owner"]
            assert captured["owner"]
            captured["calls_during_lease"] = len(calls)
            with inner_db.connect() as conn:
                assert conn.execute("SELECT count(*) AS n FROM diamond_compactions WHERE project_id = %s", (pid,)).fetchone()["n"] == 0
                conn.execute(
                    "UPDATE worker_states SET phase = 'RESEARCH', status = 'active', focus_question = 'concurrent focus', "
                    "next_action = 'concurrent next', last_outcome_watermark = 5 WHERE project_id = %s AND slot = 2",
                    (pid,),
                )
                _observation(conn, pid, summary="observation appended during summarize")
                appended = obs.sync(conn, pid)
                captured["appended"] = appended
        finally:
            inner_db.close()
        return _summary_for(input_dict)

    with db.connect() as conn:
        owner = conn.execute(
            "SELECT compaction_in_progress FROM diamond_observers WHERE project_id = %s", (pid,)
        ).fetchone()
        assert owner["compaction_in_progress"] is False

    result = obs.compact(db, pid, summarize, context_window_tokens=100, fixed_overhead_tokens=0)
    assert result["status"] == "success"
    assert len(calls) == 1
    assert captured["calls_during_lease"] == 1
    assert captured["appended"]["created"] >= 2
    assert all(journal_id > first["last_journal_id"] for journal_id in captured["appended"]["journal_ids"])
    assert result["watermark"] == first["last_journal_id"]
    assert result["incorporated"] == 1
    assert result["base_revision"] == first["revision"]
    assert result["revision"] == first["revision"] + captured["appended"]["created"] + 1
    assert result["checkpoint"]["workers"][2]["phase"] == "EXPLORER"

    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, incorporated_at FROM diamond_journal WHERE project_id = %s ORDER BY id", (pid,)
        ).fetchall()
        old_rows = [row for row in rows if row["id"] <= first["last_journal_id"]]
        new_rows = [row for row in rows if row["id"] > first["last_journal_id"]]
        assert old_rows and all(row["incorporated_at"] is not None for row in old_rows)
        assert new_rows and all(row["incorporated_at"] is None for row in new_rows)
        assert {row["id"] for row in new_rows} == set(captured["appended"]["journal_ids"])
        observer = conn.execute("SELECT * FROM diamond_observers WHERE project_id = %s", (pid,)).fetchone()
        assert observer["checkpoint"] == result["checkpoint"]
        assert observer["checkpoint_watermark"] == first["last_journal_id"]
        assert observer["compaction_in_progress"] is False
        assert observer["compaction_owner"] is None
        assert observer["last_compaction_error"] is None
        assert observer["last_compaction_at"] is not None
        checkpoints = conn.execute("SELECT * FROM diamond_checkpoints WHERE project_id = %s", (pid,)).fetchall()
        assert len(checkpoints) == 1
        assert checkpoints[0]["checkpoint"] == result["checkpoint"]
        assert checkpoints[0]["watermark"] == first["last_journal_id"]
        assert checkpoints[0]["previous_watermark"] == 0
        compactions = conn.execute("SELECT * FROM diamond_compactions WHERE project_id = %s", (pid,)).fetchall()
        assert len(compactions) == 1
        assert compactions[0]["status"] == "success"
        assert compactions[0]["committed_watermark"] == first["last_journal_id"]
        assert compactions[0]["base_revision"] == first["revision"]
        assert compactions[0]["base_journal_id"] == first["last_journal_id"]
        assert compactions[0]["error"] is None
        metrics = obs.context_metrics(conn, pid, 100)
        assert metrics["pending_journal_ids"] == captured["appended"]["journal_ids"]
        assert metrics["delta_tokens"] > 0
        assert metrics["checkpoint_tokens"] == obs.estimate_tokens(result["checkpoint"])
        assert metrics["checkpoint_watermark"] == first["last_journal_id"]

        updated_worker = conn.execute(
            "SELECT phase, focus_question, last_outcome_watermark FROM worker_states WHERE project_id = %s AND slot = 2",
            (pid,),
        ).fetchone()
        assert updated_worker["phase"] == "RESEARCH"
        assert updated_worker["focus_question"] == "concurrent focus"
        assert updated_worker["last_outcome_watermark"] == 5


def test_compact_failures_keep_old_checkpoint_delta_and_recover(db):
    with db.connect() as conn:
        pid, worker_ids = _seed_ready_project(conn)
        obs.sync(conn, pid, context_window_tokens=10000)

    with db.connect() as conn:
        initial = conn.execute("SELECT * FROM diamond_observers WHERE project_id = %s", (pid,)).fetchone()
        initial_journal = conn.execute(
            "SELECT id, incorporated_at FROM diamond_journal WHERE project_id = %s ORDER BY id", (pid,)
        ).fetchall()
        proposal = obs.build_summary_input(conn, pid)
    valid = _summary_for(proposal)
    assert len(valid["workers"]) == 3

    missing_worker = copy.deepcopy(valid)
    missing_worker["workers"] = missing_worker["workers"][:-1]
    with_action = copy.deepcopy(valid)
    with_action["action"] = "run_next"
    lying = copy.deepcopy(valid)
    lying["foundation"]["required_items"][0]["result"] = "contradicted"
    bogus_ref = copy.deepcopy(valid)
    bogus_ref["foundation"]["changes"] = [{"summary": "invented", "refs": ["evidence:999999"]}]
    wrong_watermark = copy.deepcopy(valid)
    wrong_watermark["watermark"]["journal_id"] += 1

    def raises_timeout(input_dict):
        raise TimeoutError("simulated model timeout")

    failures = [
        (lambda input_dict: missing_worker, "missing=[2]"),
        (lambda input_dict: with_action, "action"),
        (lambda input_dict: lying, "required_items[flag].result"),
        (lambda input_dict: bogus_ref, "unknown sources"),
        (lambda input_dict: wrong_watermark, "watermark must equal"),
        (lambda input_dict: "not json at all", "SummaryValidationError"),
        (raises_timeout, "simulated model timeout"),
        (lambda input_dict: {"foundation": {}}, "validation error"),
    ]

    for index, (callback, expected) in enumerate(failures, start=1):
        result = obs.compact(db, pid, callback, force=True)
        assert result["status"] == "failed", (index, result)
        assert expected.lower() in result["error"].lower(), result["error"]
        with db.connect() as conn:
            observer = conn.execute("SELECT * FROM diamond_observers WHERE project_id = %s", (pid,)).fetchone()
            assert observer["checkpoint"] == initial["checkpoint"]
            assert observer["checkpoint_watermark"] == initial["checkpoint_watermark"]
            assert observer["last_compaction_error"] == result["error"]
            assert observer["compaction_in_progress"] is False
            assert observer["compaction_owner"] is None
            assert observer["compaction_started_at"] is None
            assert observer["compaction_attempts"] == index
            journal = conn.execute(
                "SELECT id, incorporated_at FROM diamond_journal WHERE project_id = %s ORDER BY id", (pid,)
            ).fetchall()
            assert journal == initial_journal
            failed = conn.execute(
                "SELECT * FROM diamond_compactions WHERE project_id = %s ORDER BY id DESC LIMIT 1", (pid,)
            ).fetchone()
            assert failed["status"] == "failed"
            assert failed["committed_watermark"] is None
            assert failed["error"] == result["error"]
            assert failed["base_journal_id"] == initial["last_journal_id"]
            assert failed["base_revision"] == initial["revision"]
            assert conn.execute("SELECT count(*) AS n FROM diamond_checkpoints WHERE project_id = %s", (pid,)).fetchone()["n"] == 0

    retry = obs.compact(db, pid, lambda input_dict: _summary_for(input_dict), force=True)
    assert retry["status"] == "success"
    with db.connect() as conn:
        observer = conn.execute("SELECT * FROM diamond_observers WHERE project_id = %s", (pid,)).fetchone()
        assert observer["compaction_in_progress"] is False
        assert observer["last_compaction_error"] is None
        assert observer["checkpoint_watermark"] == initial["last_journal_id"]
        assert observer["compaction_attempts"] == len(failures) + 1
        assert all(
            row["incorporated_at"] is not None
            for row in conn.execute("SELECT incorporated_at FROM diamond_journal WHERE project_id = %s", (pid,)).fetchall()
        )


def test_stale_lease_can_be_taken_over_and_fresh_lease_blocks(db):
    with db.connect() as conn:
        pid, _ = _seed_ready_project(conn)
        obs.sync(conn, pid, context_window_tokens=10000)
        conn.execute(
            "UPDATE diamond_observers SET compaction_in_progress = TRUE, compaction_owner = 'old-owner', "
            "compaction_started_at = %s, compaction_base_revision = revision, compaction_base_journal = last_journal_id "
            "WHERE project_id = %s",
            (utcnow(), pid),
        )

    called = []

    def would_call(input_dict):
        called.append(True)
        return _summary_for(input_dict)

    busy = obs.compact(db, pid, would_call, force=True)
    assert busy["status"] == "busy"
    assert busy["compaction_owner"] == "old-owner"
    assert called == []

    with db.connect() as conn:
        stale_at = datetime.now(timezone.utc) - timedelta(seconds=obs.LEASE_SECONDS + 10)
        conn.execute(
            "UPDATE diamond_observers SET compaction_started_at = %s WHERE project_id = %s", (stale_at, pid)
        )
    taken = obs.compact(db, pid, would_call, force=True)
    assert taken["status"] == "success"
    assert called == [True]
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM diamond_observers WHERE project_id = %s", (pid,)).fetchone()
        assert row["compaction_owner"] is None
        assert row["compaction_in_progress"] is False
        assert row["checkpoint_watermark"] == row["last_journal_id"]


def test_summary_validation_contract_and_allowed_sources(db):
    with db.connect() as conn:
        pid, _ = _seed_ready_project(conn)
        obs.sync(conn, pid, context_window_tokens=4096)
        inp = obs.build_summary_input(conn, pid)
        assert inp["base_watermark"] == {"revision": 2, "journal_id": 1}
        assert inp["previous_checkpoint"] == {}
        assert len(inp["new_journal"]) == 1
        snapshot = inp["fresh_snapshot"]
        assert snapshot["foundation"]["contract_version"] == 1
        assert snapshot["foundation"]["verdict"] is None
        required = {item["key"]: item for item in snapshot["foundation"]["required_items"]}
        assert required["flag"]["result"] == "supported"
        assert required["web"]["result"] == "insufficient"
        assert required["web"]["gaps"] == ["not_evaluated"]
        assert not required["web"]["refs"]
        assert len(snapshot["workers"]) == 3
        assert [worker["slot"] for worker in snapshot["workers"]] == [0, 1, 2]
        assert snapshot["workers"][1]["last_outcome_age_seconds"] is not None
        assert snapshot["workers"][0]["last_outcome_age_seconds"] is None
        assert snapshot["workers"][0]["recent_outcomes"] == []
        assert len(snapshot["workers"][1]["recent_outcomes"]) == 1
        allowed = set(inp["allowed_sources"])
        assert {"foundation", "state", "verdict", "contract:1", "item:flag", "judgment:flag", "worker:0", "worker:2"} <= allowed
        assert "flag_evidence/1" in allowed
        assert "journal:1" in allowed
        assert len(inp["output_schema"]["properties"]) == 8
        messages = obs.build_summary_messages(inp)
        assert [message["role"] for message in messages] == ["system", "user"]
        assert messages[0]["content"] == obs.SUMMARY_INSTRUCTIONS
        assert json.loads(messages[1]["content"]) == inp

        valid = _summary_for(inp)
        result = obs.validate_summary(valid, inp)
        assert result["workers"][2]["slot"] == 2
        assert result["watermark"] == inp["base_watermark"]

        def rejects(payload, needle):
            with pytest.raises(obs.SummaryValidationError) as exc:
                obs.validate_summary(payload, inp)
            assert needle.lower() in str(exc.value).lower(), str(exc.value)

        missing_third = copy.deepcopy(valid)
        missing_third["workers"] = missing_third["workers"][:2]
        rejects(missing_third, "missing=[2]")

        duplicate_slot = copy.deepcopy(valid)
        duplicate_slot["workers"][2]["slot"] = 1
        rejects(duplicate_slot, "duplicate slots")

        empty_summary = copy.deepcopy(valid)
        empty_summary["workers"][2]["summary"] = ""
        rejects(empty_summary, "validation error")

        action = copy.deepcopy(valid)
        action["workers"][0]["next_action"] = "do it"
        action["action"] = "execute"
        rejects(action, "action-like fields")

        lying = copy.deepcopy(valid)
        lying["foundation"]["required_items"][1]["result"] = "supported"
        rejects(lying, "result must equal fresh truth")

        dropped_required = copy.deepcopy(valid)
        dropped_required["foundation"]["required_items"] = dropped_required["foundation"]["required_items"][:1]
        rejects(dropped_required, "must cover every required item")

        unknown = copy.deepcopy(valid)
        unknown["sources"] = ["observation:424242"]
        rejects(unknown, "unknown sources")

        no_sources = copy.deepcopy(valid)
        no_sources["sources"] = []
        rejects(no_sources, "validation error")

        wrong_version = copy.deepcopy(valid)
        wrong_version["foundation"]["contract_version"] = 99
        rejects(wrong_version, "contract_version")

        wrong_wm = copy.deepcopy(valid)
        wrong_wm["watermark"]["revision"] = 0
        rejects(wrong_wm, "watermark must equal")

        wrong_age = copy.deepcopy(valid)
        wrong_age["workers"][0]["last_outcome_age_seconds"] = 1.5
        rejects(wrong_age, "must be null without an outcome")

        require_age = copy.deepcopy(valid)
        require_age["workers"][1]["last_outcome_age_seconds"] = None
        rejects(require_age, "required when an outcome exists")

        rejected_extra = copy.deepcopy(valid)
        rejected_extra["notes"] = "free text not allowed"
        rejects(rejected_extra, "validation error")


def test_empty_workers_summary_is_allowed(db):
    with db.connect() as conn:
        pid = _project(conn)
        obs.sync(conn, pid, context_window_tokens=4096)
        inp = obs.build_summary_input(conn, pid)
        assert inp["fresh_snapshot"]["workers"] == []
        assert inp["fresh_snapshot"]["foundation"]["required_items"] == []
        valid = _summary_for(inp)
        checked = obs.validate_summary(valid, inp)
        assert checked["workers"] == []
        assert checked["foundation"]["contract_version"] is None
        assert checked["foundation"]["verdict"] is None
    result = obs.compact(db, pid, lambda value: valid, force=True)
    assert result["status"] == "success"
    assert result["checkpoint"]["workers"] == []


def test_summary_validation_accepts_plain_fenced_and_prose_json(db):
    with db.connect() as conn:
        pid, _ = _seed_ready_project(conn)
        obs.sync(conn, pid, context_window_tokens=4096)
        inp = obs.build_summary_input(conn, pid)
        valid = _summary_for(inp)
        body = json.dumps(valid, ensure_ascii=False, indent=2)
        payloads = [
            valid,
            body,
            "```json\n" + body + "\n```",
            "Here is the summary:\n" + body + "\nEnd of summary.",
            "Preface\n```\n" + body + "\n```\nTail",
        ]
        for payload in payloads:
            checked = obs.validate_summary(payload, inp)
            assert checked["watermark"] == inp["base_watermark"]
            assert [worker["slot"] for worker in checked["workers"]] == [0, 1, 2]

        with pytest.raises(obs.SummaryValidationError) as ambiguous:
            obs.validate_summary(body + "\n" + body, inp)
        assert "ambiguous" in str(ambiguous.value).lower()

        action = copy.deepcopy(valid)
        action["action"] = "run_next"
        with pytest.raises(obs.SummaryValidationError) as forbidden:
            obs.validate_summary("```json\n" + json.dumps(action) + "\n```", inp)
        assert "action-like" in str(forbidden.value).lower()

    fenced = "Here is the checkpoint:\n```json\n" + body + "\n```\nReady."
    result = obs.compact(db, pid, lambda input_dict: fenced, force=True)
    assert result["status"] == "success"
    assert result["checkpoint"]["workers"][2]["slot"] == 2


def test_new_observation_and_new_worker_after_compaction_are_pending_next_round(db):
    with db.connect() as conn:
        pid, worker_ids = _seed_ready_project(conn, workers=1)
        obs.sync(conn, pid, context_window_tokens=10000)
    first = obs.compact(db, pid, lambda value: _summary_for(value), force=True)
    assert first["status"] == "success"
    assert first["incorporated"] == 1

    with db.connect() as conn:
        added_obs = _observation(conn, pid, summary="brand new evidence", version=1)
        _judgment(
            conn,
            pid,
            "flag",
            result="supported",
            refs=[f"flag_evidence/{added_obs}"],
            gaps=[],
            watermark=added_obs,
            version=1,
        )
        _worker(conn, pid, 1, phase="PLAN", focus="fresh worker focus", next_action="fresh worker next")
        changed = obs.sync(conn, pid)
        assert changed["created"] >= 2
        assert "worker:1" in {row["source_ref"] for row in conn.execute("SELECT source_ref FROM diamond_journal WHERE project_id = %s", (pid,)).fetchall()}
        inp = obs.build_summary_input(conn, pid)
        assert inp["previous_checkpoint"] == first["checkpoint"]
        assert len(inp["new_journal"]) == changed["created"]
        assert inp["base_watermark"] == {"revision": changed["revision"], "journal_id": changed["last_journal_id"]}
        assert [worker["slot"] for worker in inp["fresh_snapshot"]["workers"]] == [0, 1]
        assert any(
            item["key"] == "flag" and f"flag_evidence/{added_obs}" in item["refs"]
            for item in inp["fresh_snapshot"]["foundation"]["required_items"]
        )

    second = obs.compact(db, pid, lambda value: _summary_for(value), force=True)
    assert second["status"] == "success"
    assert second["previous_watermark"] == first["watermark"]
    assert second["incorporated"] == changed["created"]
    assert [worker["slot"] for worker in second["checkpoint"]["workers"]] == [0, 1]

    with db.connect() as conn:
        checkpoints = conn.execute("SELECT * FROM diamond_checkpoints WHERE project_id = %s ORDER BY id", (pid,)).fetchall()
        assert [row["watermark"] for row in checkpoints] == [first["watermark"], second["watermark"]]
        assert checkpoints[1]["previous_watermark"] == first["watermark"]
        metrics = obs.context_metrics(conn, pid, 10000)
        assert metrics["delta_tokens"] == 0
        assert metrics["pending_journal_ids"] == []


def test_force_bypasses_threshold_but_threshold_still_respected_without_force(db):
    calls = []
    with db.connect() as conn:
        pid = _project(conn)
        obs.ensure_observer(conn, pid, context_window_tokens=1000000)
    skipped = obs.compact(db, pid, lambda value: calls.append(value) or _summary_for(value), fixed_overhead_tokens=0)
    assert skipped["status"] == "skipped"
    assert calls == []
    forced = obs.compact(db, pid, lambda value: calls.append(value) or _summary_for(value), force=True)
    assert forced["status"] == "success"
    assert len(calls) == 1
