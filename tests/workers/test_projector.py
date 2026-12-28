from __future__ import annotations

import json
from collections import Counter

import pytest
from psycopg.types.json import Jsonb

from backend.persistence.database import Database
from backend.projects.ids import next_project_id, utcnow
from backend.workers.projector import (
    Sources,
    build_projection,
    get_state,
    record_attempt,
    refresh_state,
)

AT = "2026-01-01T00:00:00+00:00"


def _row(rid, kind, state, data, *, at=None):
    at = at or AT
    return {
        "id": rid,
        "kind": kind,
        "state": state,
        "data": data,
        "revision": 1,
        "created_at": at,
        "updated_at": at,
    }


def _asset(aid, value=None, *, kind="domain", in_scope=True, parent_id=None, at=None):
    return _row(
        aid,
        "asset",
        "discovered",
        {
            "kind": kind,
            "value": value or aid,
            "in_scope": in_scope,
            "parent_id": parent_id,
        },
        at=at,
    )


def _coverage(cid, asset_id, *, state="tested", test="web probe", evidence_ids=(), at=None):
    return _row(
        cid,
        "coverage",
        state,
        {
            "asset_id": asset_id,
            "test": test,
            "state": state,
            "evidence_ids": list(evidence_ids),
        },
        at=at,
    )


def _finding(
    fid,
    asset_id,
    *,
    state="candidate",
    evidence_ids=("evidence:1",),
    title="SQL injection",
    vulnerability="sqli",
    severity="high",
    reviews=(),
    at=None,
):
    return _row(
        fid,
        "finding",
        state,
        {
            "title": title,
            "asset_id": asset_id,
            "vulnerability": vulnerability,
            "severity": severity,
            "evidence_ids": list(evidence_ids),
            "reviews": list(reviews),
        },
        at=at,
    )


def _observation(oid, kind, payload, *, item_key=None, at=None):
    return {
        "id": oid,
        "kind": kind,
        "source_kind": "tool",
        "source_ref": "",
        "item_key": item_key,
        "payload": payload,
        "observed_at": at or AT,
    }


def _attempt(
    wid,
    *,
    conclusion="inconclusive",
    question="Is the admin panel exposed?",
    method="http probe",
    result="timed out",
    evidence_refs=("evidence:1",),
    state_refs=(),
    occurred_at=None,
):
    return {
        "id": wid,
        "worker_id": 1,
        "slot": 0,
        "question": question,
        "method": method,
        "result": result,
        "conclusion": conclusion,
        "evidence_refs": list(evidence_refs),
        "state_refs": list(state_refs),
        "occurred_at": occurred_at or AT,
        "created_at": occurred_at or AT,
    }


def _blocked(bid, *, state="open", reason="no credentials", detail="need login", need="credential", evidence_ids=()):
    return _row(
        bid,
        "blocked",
        state,
        {"reason": reason, "detail": detail, "need": need, "evidence_ids": list(evidence_ids)},
    )


def _item(key, *, kind="goal", required=True, description="get the flag", contract_version=3):
    return {
        "project_id": "project-1",
        "contract_version": contract_version,
        "item_key": key,
        "kind": kind,
        "required": required,
        "target": {},
        "criteria": {"description": description},
    }


def _judgment(key, result, *, refs=(), gaps=(), contract_version=3):
    return {
        "item_key": key,
        "contract_version": contract_version,
        "result": result,
        "refs": list(refs),
        "gaps": list(gaps),
        "watermark": 1,
    }


def _topology_sources():
    return Sources(
        assets=[
            _asset("asset:clean", "clean.example"),
            _asset("asset:vuln", "vuln.example"),
            _asset("asset:blocked", "blocked.example"),
            _asset("asset:untested", "untested.example"),
            _asset("asset:candidate", "candidate.example"),
            _asset("asset:na", "na.example"),
            _asset("asset:mixed", "mixed.example"),
            _asset("asset:out", "out.example", in_scope=False),
        ],
        coverages=[
            _coverage("coverage:clean", "asset:clean", evidence_ids=["evidence:1"]),
            _coverage("coverage:vuln", "asset:vuln", evidence_ids=["evidence:2"]),
            _coverage("coverage:blocked", "asset:blocked", state="failed"),
            _coverage("coverage:na", "asset:na", state="not_applicable", evidence_ids=["evidence:3"]),
            _coverage("coverage:mixed-test", "asset:mixed", test="http", evidence_ids=["evidence:5"]),
            _coverage("coverage:mixed-failed", "asset:mixed", test="ssh", state="failed"),
        ],
        findings=[
            _finding("finding:1", "asset:vuln", state="confirmed", evidence_ids=["evidence:2"]),
            _finding("finding:2", "asset:candidate", state="candidate", evidence_ids=["evidence:4"]),
        ],
        observations=[
            _observation(9001, "evidence_recorded", {"key": "evidence:1"}),
            _observation(9002, "finding_recorded", {"key": "finding:1", "state": "confirmed"}),
        ],
    )


def _full_sources():
    return Sources(
        assets=[
            _asset("asset:alpha", "alpha.example"),
            _asset("asset:beta", "beta.example", kind="service", parent_id="asset:alpha"),
            _asset("asset:hidden", "hidden.example", in_scope=False),
        ],
        coverages=[
            _coverage("coverage:alpha", "asset:alpha", test="http probe", evidence_ids=["evidence:1"]),
            _coverage("coverage:beta", "asset:beta", test="port probe", state="failed"),
        ],
        findings=[
            _finding("finding:alpha", "asset:alpha", state="confirmed", evidence_ids=["evidence:1"]),
            _finding("finding:beta", "asset:beta", state="candidate", evidence_ids=["evidence:2"]),
        ],
        blockers=[_blocked("blocked:1", evidence_ids=["evidence:1"])],
        worker_attempts=[
            _attempt(11, conclusion="inconclusive", state_refs=["asset:beta"], evidence_refs=["evidence:2"]),
            _attempt(12, conclusion="refuted", evidence_refs=["evidence:1"]),
        ],
        observations=[
            _observation(101, "evidence_recorded", {"key": "evidence:1"}),
            _observation(102, "finding_recorded", {"key": "finding:alpha", "state": "confirmed"}),
            _observation(
                103,
                "goal_proven",
                {
                    "evidence": [{"key": "evidence:1"}],
                    "findings": [{"key": "finding:alpha", "state": "confirmed"}],
                },
                item_key="goal:flag",
            ),
        ],
        contract={"version": 2, "objective": "solve", "scope": "alpha.example"},
        items=[
            _item("goal:flag", kind="flag", required=True, contract_version=2),
            _item("goal:extra", kind="goal", required=True, contract_version=2),
        ],
        judgments=[
            _judgment(
                "goal:flag",
                "insufficient",
                refs=["goal_proven/103"],
                gaps=["need flag"],
                contract_version=2,
            )
        ],
    )


def _allowed_refs(sources: Sources) -> set[str]:
    refs: set[str] = set()
    for row in (*sources.assets, *sources.coverages, *sources.findings, *sources.blockers):
        refs.add(str(row["id"]))
        data = row.get("data") or {}
        refs.update(str(value) for value in data.get("evidence_ids") or ())
        for review in data.get("reviews") or ():
            refs.update(str(value) for value in review.get("evidence_ids") or ())
    for obs in sources.observations:
        refs.add(f"{obs['kind']}/{obs['id']}")
    for attempt in sources.worker_attempts:
        refs.add(f"worker_attempt:{attempt['id']}")
    for judgment in sources.judgments:
        refs.update(str(value) for value in judgment.get("refs") or ())
    version = (sources.contract or {}).get("version")
    for item in sources.items:
        key = item.get("item_key") or item.get("key")
        item_version = item.get("contract_version", version)
        refs.add(
            f"foundation_item:{key}@{item_version}"
            if item_version is not None
            else f"foundation_item:{key}"
        )
    return refs


def _reversed_sources(sources: Sources) -> Sources:
    return Sources(
        assets=list(reversed(sources.assets)),
        coverages=list(reversed(sources.coverages)),
        findings=list(reversed(sources.findings)),
        blockers=list(reversed(sources.blockers)),
        worker_attempts=list(reversed(sources.worker_attempts)),
        observations=list(reversed(sources.observations)),
        contract=sources.contract,
        items=list(reversed(sources.items)),
        judgments=list(reversed(sources.judgments)),
    )


def test_empty_sources_produce_empty_projection():
    expected = {"topology": [], "attempts": [], "frontier": []}
    assert build_projection(Sources()) == expected
    assert build_projection({}) == expected


def test_projection_is_deterministic_under_input_reordering():
    sources = _full_sources()
    first = build_projection(sources)
    assert first == build_projection(sources)
    assert first == build_projection(_reversed_sources(sources))
    assert json.loads(json.dumps(first, sort_keys=True)) == first


def test_topology_statuses_come_from_trusted_records():
    projection = build_projection(_topology_sources())
    by_id = {item["id"]: item for item in projection["topology"]}
    assert set(by_id) == {
        "asset:clean",
        "asset:vuln",
        "asset:blocked",
        "asset:untested",
        "asset:candidate",
        "asset:na",
        "asset:mixed",
    }
    assert by_id["asset:clean"]["status"] == "tested-clean"
    assert by_id["asset:vuln"]["status"] == "tested-vulnerable"
    assert by_id["asset:blocked"]["status"] == "blocked"
    assert by_id["asset:untested"]["status"] == "untested"
    assert by_id["asset:candidate"]["status"] == "untested"
    assert by_id["asset:na"]["status"] == "untested"
    assert by_id["asset:mixed"]["status"] == "blocked"

    clean_refs = set(by_id["asset:clean"]["evidence_refs"])
    assert {"asset:clean", "coverage:clean", "evidence:1", "evidence_recorded/9001"} <= clean_refs
    vuln_refs = set(by_id["asset:vuln"]["evidence_refs"])
    assert {"asset:vuln", "finding:1", "finding_recorded/9002", "evidence:2"} <= vuln_refs
    assert "coverage:vuln" in vuln_refs
    assert set(by_id["asset:blocked"]["evidence_refs"]) == {"asset:blocked", "coverage:blocked"}
    assert by_id["asset:untested"]["evidence_refs"] == ["asset:untested"]
    assert set(by_id["asset:candidate"]["finding_refs"]) == {"finding:2"}
    assert set(by_id["asset:clean"]["coverage_refs"]) == {"coverage:clean"}
    assert by_id["asset:vuln"]["parent_id"] is None

    allowed = _allowed_refs(_topology_sources())
    for item in projection["topology"]:
        assert item["evidence_refs"]
        assert item["id"] in item["evidence_refs"]
        assert item["evidence_refs"] == sorted(set(item["evidence_refs"]))
        assert set(item["evidence_refs"]) <= allowed


def test_worker_report_never_becomes_a_topology_verdict():
    sources = Sources(
        assets=[_asset("asset:1", "one.example")],
        worker_attempts=[
            _attempt(21, conclusion="supported", state_refs=["asset:1"], evidence_refs=["evidence:1"])
        ],
    )
    projection = build_projection(sources)
    assert projection["topology"][0]["status"] == "untested"
    assert projection["topology"][0]["evidence_refs"] == ["asset:1"]
    attempt = projection["attempts"][0]
    assert attempt["id"] == "worker_attempt:21"
    assert attempt["source"] == "worker_attempt"
    assert attempt["conclusion"] == "supported"
    assert any(
        entry["kind"] == "untested_asset" and entry["asset_id"] == "asset:1"
        for entry in projection["frontier"]
    )

    trusted = Sources(
        assets=sources.assets,
        coverages=[_coverage("coverage:1", "asset:1", evidence_ids=["evidence:1"])],
        worker_attempts=sources.worker_attempts,
    )
    assert build_projection(trusted)["topology"][0]["status"] == "tested-clean"


def test_attempts_merge_worker_attempts_and_board_history():
    sources = Sources(
        assets=[_asset("asset:1", "one.example")],
        coverages=[
            _coverage("coverage:1", "asset:1", state="tested", evidence_ids=["evidence:1"]),
            _coverage("coverage:2", "asset:1", state="failed", evidence_ids=[]),
        ],
        findings=[
            _finding("finding:1", "asset:1", state="confirmed", evidence_ids=["evidence:1"]),
            _finding("finding:2", "asset:1", state="rejected", evidence_ids=["evidence:2"]),
            _finding("finding:3", "asset:1", state="candidate", evidence_ids=["evidence:3"]),
        ],
        worker_attempts=[_attempt(1, conclusion="inconclusive", state_refs=["asset:1"])],
    )
    attempts = {entry["id"]: entry for entry in build_projection(sources)["attempts"]}
    assert set(attempts) == {
        "coverage:1",
        "coverage:2",
        "finding:1",
        "finding:2",
        "finding:3",
        "worker_attempt:1",
    }
    assert attempts["coverage:1"]["conclusion"] == "supported"
    assert attempts["coverage:2"]["conclusion"] == "inconclusive"
    assert attempts["coverage:2"]["result"] == "failed"
    assert attempts["finding:1"]["conclusion"] == "supported"
    assert attempts["finding:2"]["conclusion"] == "refuted"
    assert attempts["finding:3"]["conclusion"] == "inconclusive"
    assert attempts["worker_attempt:1"]["conclusion"] == "inconclusive"
    for entry in attempts.values():
        assert entry["question"]
        assert entry["method"]
        assert entry["result"]
        assert entry["occurred_at"]
        assert entry["evidence_refs"]
        assert entry["conclusion"] in ("supported", "refuted", "inconclusive")
    assert "asset:1" in attempts["coverage:1"]["state_refs"]
    assert "asset:1" in attempts["finding:1"]["state_refs"]


def test_frontier_lists_sourced_facts_without_ranking():
    sources = _full_sources()
    frontier = build_projection(sources)["frontier"]
    kinds = Counter(entry["kind"] for entry in frontier)
    assert kinds == {
        "blocked_asset": 1,
        "blocked_coverage": 1,
        "pending_finding": 1,
        "open_requirement": 2,
        "open_attempt": 1,
        "open_blocker": 1,
    }
    allowed = _allowed_refs(sources)
    for entry in frontier:
        assert entry["evidence_refs"], entry
        assert entry["evidence_refs"] == sorted(set(entry["evidence_refs"]))
        assert set(entry["evidence_refs"]) <= allowed
        assert not ({"priority", "rank", "score"} & set(entry))
    by_kind = {entry["kind"]: entry for entry in frontier}
    assert by_kind["open_attempt"]["attempt_id"] == "worker_attempt:11"
    assert by_kind["open_attempt"]["state_refs"] == ["asset:beta"]
    assert by_kind["pending_finding"]["finding_id"] == "finding:beta"
    assert by_kind["blocked_coverage"]["coverage_id"] == "coverage:beta"
    assert by_kind["open_blocker"]["blocker_id"] == "blocked:1"
    assert by_kind["open_blocker"]["need"] == "credential"


def test_frontier_includes_untested_and_in_progress_positions():
    sources = Sources(
        assets=[_asset("asset:1", "one.example"), _asset("asset:2", "two.example")],
        coverages=[_coverage("coverage:ip", "asset:1", state="in_progress", evidence_ids=[])],
    )
    frontier = build_projection(sources)["frontier"]
    kinds = Counter(entry["kind"] for entry in frontier)
    assert kinds["untested_asset"] == 2
    assert kinds["in_progress_coverage"] == 1
    entry = next(entry for entry in frontier if entry["kind"] == "in_progress_coverage")
    assert entry["coverage_id"] == "coverage:ip"
    assert "coverage:ip" in entry["evidence_refs"]


def test_open_requirements_use_only_current_contract_judgments():
    contract = {"version": 3, "objective": "solve", "scope": "scope"}
    sources = Sources(
        contract=contract,
        items=[
            _item("goal:open", description="get the flag"),
            _item("goal:done", description="already proven"),
            _item("goal:old", description="stale judgment"),
            _item("goal:opt", required=False, description="optional"),
            _item("flag", kind="flag", description="ignored for flag"),
        ],
        judgments=[
            _judgment("goal:done", "supported", refs=["goal_proven/1"]),
            _judgment(
                "goal:open",
                "insufficient",
                refs=["member_claim/2"],
                gaps=["missing flag proof"],
            ),
            _judgment("goal:old", "supported", contract_version=2),
            _judgment("goal:opt", "insufficient"),
        ],
        observations=[_observation(1, "goal_proven", {"evidence": []}, item_key="goal:open")],
    )
    frontier = build_projection(sources)["frontier"]
    requirements = {entry["item_key"]: entry for entry in frontier if entry["kind"] == "open_requirement"}
    assert set(requirements) == {"goal:open", "goal:old", "flag"}
    opened = requirements["goal:open"]
    assert opened["result"] == "insufficient"
    assert opened["gaps"] == ["missing flag proof"]
    assert opened["description"] == "get the flag"
    assert {
        "foundation_item:goal:open@3",
        "member_claim/2",
        "goal_proven/1",
    } <= set(opened["evidence_refs"])
    old = requirements["goal:old"]
    assert old["result"] is None
    assert old["gaps"] == ["not_evaluated"]
    assert old["evidence_refs"] == ["foundation_item:goal:old@3"]
    assert requirements["flag"]["description"] == "flag"
    assert "goal:done" not in requirements
    assert "goal:opt" not in requirements


def test_missing_evidence_never_counts_as_tested():
    sources = Sources(
        assets=[_asset("asset:1", "one.example")],
        coverages=[_coverage("coverage:noev", "asset:1", state="tested", evidence_ids=[])],
        findings=[_finding("finding:noev", "asset:1", state="confirmed", evidence_ids=[])],
    )
    projection = build_projection(sources)
    assert projection["topology"][0]["status"] == "untested"
    conclusions = {entry["id"]: entry["conclusion"] for entry in projection["attempts"]}
    assert conclusions == {"coverage:noev": "inconclusive", "finding:noev": "inconclusive"}


def test_scope_flag_and_parent_relation():
    sources = Sources(
        assets=[
            _asset("asset:root", "root.example"),
            _asset("asset:child", "child.example", parent_id="asset:root"),
            _asset("asset:hidden", "hidden.example", in_scope=False),
        ]
    )
    topology = {item["id"]: item for item in build_projection(sources)["topology"]}
    assert set(topology) == {"asset:root", "asset:child"}
    assert topology["asset:child"]["parent_id"] == "asset:root"
    assert topology["asset:root"]["parent_id"] is None


def test_observations_attach_evidence_and_finding_refs():
    sources = _full_sources()
    topology = {item["id"]: item for item in build_projection(sources)["topology"]}
    alpha_refs = set(topology["asset:alpha"]["evidence_refs"])
    assert {"evidence_recorded/101", "finding_recorded/102", "goal_proven/103"} <= alpha_refs
    attempt = next(entry for entry in build_projection(sources)["attempts"] if entry["id"] == "finding:alpha")
    assert {"finding:alpha", "evidence:1", "evidence_recorded/101", "goal_proven/103"} <= set(
        attempt["evidence_refs"]
    )


@pytest.fixture
def db():
    database = Database().configure(skip_if_migrated=True)
    try:
        yield database
    finally:
        database.close()


def _project(conn, title="projector") -> str:
    pid = next_project_id(conn)
    now = utcnow()
    conn.execute(
        "INSERT INTO projects (id, title, category, status, log_filename, created_at, updated_at) "
        "VALUES (%s, %s, 'web', 'created', %s, %s, %s)",
        (pid, title, f"{pid}.jsonl", now, now),
    )
    return pid


def _worker_run(conn, pid, slot=0) -> int:
    row = conn.execute(
        "INSERT INTO worker_runs (project_id, slot) VALUES (%s, %s) RETURNING id",
        (pid, slot),
    ).fetchone()
    return int(row["id"])


def _insert_asset(conn, pid, aid="asset:web", value="web.example"):
    now = utcnow()
    conn.execute(
        "INSERT INTO pentest_records (project_id, id, kind, dedupe_key, state, data, revision, "
        "created_at, updated_at) VALUES (%s, %s, 'asset', %s, 'discovered', %s, 1, %s, %s)",
        (
            pid,
            aid,
            aid,
            Jsonb({"kind": "domain", "value": value, "in_scope": True, "parent_id": None}),
            now,
            now,
        ),
    )


def _insert_coverage(conn, pid, cid, asset_id, *, state="tested", evidence_ids=("evidence:1",)):
    now = utcnow()
    data = {"asset_id": asset_id, "test": "http probe", "state": state, "evidence_ids": list(evidence_ids)}
    conn.execute(
        "INSERT INTO pentest_records (project_id, id, kind, dedupe_key, state, data, revision, "
        "created_at, updated_at) VALUES (%s, %s, 'coverage', %s, %s, %s, 1, %s, %s)",
        (pid, cid, cid, state, Jsonb(data), now, now),
    )


def _insert_finding(conn, pid, fid, asset_id, *, state="confirmed", evidence_ids=("evidence:1",)):
    now = utcnow()
    data = {
        "title": "SQL injection",
        "asset_id": asset_id,
        "vulnerability": "sqli",
        "severity": "high",
        "evidence_ids": list(evidence_ids),
        "reviews": [],
    }
    conn.execute(
        "INSERT INTO pentest_records (project_id, id, kind, dedupe_key, state, data, revision, "
        "created_at, updated_at) VALUES (%s, %s, 'finding', %s, %s, %s, 1, %s, %s)",
        (pid, fid, fid, state, Jsonb(data), now, now),
    )


def _insert_evidence_observation(conn, pid, evidence_id, *, item_key=None):
    row = conn.execute(
        "INSERT INTO foundation_observations (project_id, contract_version, kind, source_kind, "
        "source_ref, item_key, payload, observed_at, dedupe_key) "
        "VALUES (%s, 0, 'evidence_recorded', 'tool', 'probe', %s, %s, %s, %s) RETURNING id",
        (pid, item_key, Jsonb({"key": evidence_id}), utcnow(), f"evidence_recorded:{evidence_id}"),
    ).fetchone()
    return f"evidence_recorded/{row['id']}"


@pytest.mark.postgres
def test_refresh_state_revisions_and_history(db):
    with db.connect() as conn:
        pid = _project(conn)
        before = get_state(conn, pid)
        assert before == {
            "project_id": pid,
            "revision": 0,
            "topology": [],
            "attempts": [],
            "frontier": [],
        }

        first = refresh_state(conn, pid)
        assert first["revision"] == 1
        assert first["topology"] == [] and first["frontier"] == []

        again = refresh_state(conn, pid)
        assert again["revision"] == 1

        _insert_asset(conn, pid)
        assert get_state(conn, pid)["revision"] == 1
        after_asset = refresh_state(conn, pid)
        assert after_asset["revision"] == 2
        assert after_asset["topology"][0]["status"] == "untested"
        assert any(entry["kind"] == "untested_asset" for entry in after_asset["frontier"])

        worker_id = _worker_run(conn, pid)
        attempt_id = record_attempt(
            conn,
            pid,
            worker_id,
            0,
            question="Is the login form injectable?",
            method="sqlmap",
            result="no injection found",
            conclusion="supported",
            evidence_refs=["evidence:1"],
            state_refs=["asset:web"],
            dedupe_key="probe-login",
        )
        assert attempt_id is not None
        assert get_state(conn, pid)["revision"] == 2
        after_attempt = refresh_state(conn, pid)
        assert after_attempt["revision"] == 3
        assert after_attempt["topology"][0]["status"] == "untested"
        assert any(
            attempt["id"] == f"worker_attempt:{attempt_id}" for attempt in after_attempt["attempts"]
        )
        assert not any(entry["kind"] == "open_attempt" for entry in after_attempt["frontier"])

        obs_ref = _insert_evidence_observation(conn, pid, "evidence:1")
        _insert_coverage(conn, pid, "coverage:web", "asset:web")
        after_coverage = refresh_state(conn, pid)
        assert after_coverage["revision"] == 4
        assert after_coverage["topology"][0]["status"] == "tested-clean"
        assert obs_ref in after_coverage["topology"][0]["evidence_refs"]
        assert not any(entry["kind"] == "untested_asset" for entry in after_coverage["frontier"])

        _insert_finding(conn, pid, "finding:web", "asset:web")
        after_finding = refresh_state(conn, pid)
        assert after_finding["revision"] == 5
        assert after_finding["topology"][0]["status"] == "tested-vulnerable"
        assert "finding:web" in after_finding["topology"][0]["evidence_refs"]

        stable = refresh_state(conn, pid)
        assert stable["revision"] == 5

        history = conn.execute(
            "SELECT revision, topology, attempts, frontier FROM project_state_history "
            "WHERE project_id = %s ORDER BY revision",
            (pid,),
        ).fetchall()
        assert [row["revision"] for row in history] == [1, 2, 3, 4, 5]
        latest = history[-1]
        assert latest["topology"] == after_finding["topology"]
        assert latest["attempts"] == after_finding["attempts"]
        assert latest["frontier"] == after_finding["frontier"]
        current = conn.execute(
            "SELECT revision, topology, attempts, frontier FROM project_state WHERE project_id = %s",
            (pid,),
        ).fetchone()
        assert current["revision"] == 5
        assert current["topology"] == after_finding["topology"]


@pytest.mark.postgres
def test_record_attempt_validates_evidence_and_dedupes(db):
    with db.connect() as conn:
        pid = _project(conn)
        worker_id = _worker_run(conn, pid)
        common = dict(
            question="Is /admin exposed?",
            method="curl",
            result="HTTP 200",
            conclusion="inconclusive",
            evidence_refs=["evidence:1"],
            state_refs=["asset:web"],
        )

        with pytest.raises(ValueError):
            record_attempt(conn, pid, worker_id, 0, dedupe_key="bad-conclusion", **{**common, "conclusion": "maybe"})
        with pytest.raises(ValueError):
            record_attempt(conn, pid, worker_id, 0, dedupe_key="empty-evidence", **{**common, "evidence_refs": []})
        with pytest.raises(ValueError):
            record_attempt(conn, pid, worker_id, 1, dedupe_key="wrong-slot", **common)
        with pytest.raises(ValueError):
            record_attempt(conn, pid, worker_id + 999, 0, dedupe_key="wrong-worker", **common)
        assert conn.execute(
            "SELECT count(*) AS n FROM worker_attempts WHERE project_id = %s", (pid,)
        ).fetchone()["n"] == 0

        first = record_attempt(conn, pid, worker_id, 0, dedupe_key="probe-1", **common)
        assert isinstance(first, int)
        duplicate = record_attempt(conn, pid, worker_id, 0, dedupe_key="probe-1", **common)
        assert duplicate is None
        count = conn.execute(
            "SELECT count(*) AS n FROM worker_attempts WHERE project_id = %s", (pid,)
        ).fetchone()["n"]
        assert count == 1

        stored = conn.execute(
            "SELECT conclusion, evidence_refs, state_refs FROM worker_attempts WHERE project_id = %s",
            (pid,),
        ).fetchone()
        assert stored["conclusion"] == "inconclusive"
        assert stored["evidence_refs"] == ["evidence:1"]
        assert stored["state_refs"] == ["asset:web"]

        state = refresh_state(conn, pid)
        attempts = [entry for entry in state["attempts"] if entry["source"] == "worker_attempt"]
        assert len(attempts) == 1
        assert attempts[0]["id"] == f"worker_attempt:{first}"
        assert attempts[0]["question"] == "Is /admin exposed?"
        assert attempts[0]["conclusion"] == "inconclusive"
        open_attempts = [entry for entry in state["frontier"] if entry["kind"] == "open_attempt"]
        assert len(open_attempts) == 1
        assert open_attempts[0]["attempt_id"] == f"worker_attempt:{first}"
        assert f"worker_attempt:{first}" in open_attempts[0]["evidence_refs"]


@pytest.mark.postgres
def test_load_sources_reads_contract_items_and_judgments(db):
    with db.connect() as conn:
        pid = _project(conn, "foundation projection")
        now = utcnow()
        conn.execute(
            "INSERT INTO foundation_contracts (project_id, version, objective, scope, created_at) "
            "VALUES (%s, 1, 'solve', 'web.example', %s)",
            (pid, now),
        )
        conn.execute(
            "INSERT INTO foundation_items (project_id, contract_version, item_key, kind, required, "
            "target, criteria, created_at) VALUES (%s, 1, 'goal:1', 'goal', true, %s, %s, %s)",
            (pid, Jsonb({}), Jsonb({"description": "prove the flag"}), now),
        )
        conn.execute(
            "INSERT INTO foundation_judgments (project_id, item_key, contract_version, result, "
            "refs, gaps, watermark, evaluated_at) VALUES (%s, 'goal:1', 1, 'insufficient', %s, %s, 1, %s)",
            (pid, Jsonb(["member_claim/7"]), Jsonb(["need proof"]), now),
        )
        old = conn.execute(
            "INSERT INTO foundation_observations (project_id, contract_version, kind, source_kind, "
            "source_ref, item_key, payload, observed_at, dedupe_key) "
            "VALUES (%s, 1, 'goal_proven', 'tool', 'tool', 'goal:1', %s, %s, 'goal_proven:1') RETURNING id",
            (pid, Jsonb({"evidence": [{"key": "evidence:1"}], "findings": [{"key": "finding:web"}]}), now),
        ).fetchone()

        _insert_asset(conn, pid)
        _insert_coverage(conn, pid, "coverage:web", "asset:web")
        obs_ref = _insert_evidence_observation(conn, pid, "evidence:1")
        _insert_finding(conn, pid, "finding:web", "asset:web")

        state = refresh_state(conn, pid)
        topology = state["topology"][0]
        assert topology["status"] == "tested-vulnerable"
        assert obs_ref in topology["evidence_refs"]
        assert f"goal_proven/{old['id']}" in topology["evidence_refs"]

        requirements = [entry for entry in state["frontier"] if entry["kind"] == "open_requirement"]
        assert len(requirements) == 1
        requirement = requirements[0]
        assert requirement["item_key"] == "goal:1"
        assert requirement["description"] == "prove the flag"
        assert requirement["result"] == "insufficient"
        assert requirement["gaps"] == ["need proof"]
        assert "foundation_item:goal:1@1" in requirement["evidence_refs"]
        assert "member_claim/7" in requirement["evidence_refs"]
        assert f"goal_proven/{old['id']}" in requirement["evidence_refs"]
