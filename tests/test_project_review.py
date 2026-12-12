from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.types.json import Jsonb

from backend.api.graph import router
from backend.blackboard.graph_store import create_project
from backend.core.project_review import project_review, timeline
from backend.core.review_store import Snapshot, load_snapshot
from backend.persistence.database import Database


def snap(policy):
    return Snapshot(
        dict(
            completion_policy=policy,
            linked=False,
            created_at="2026-01-01",
            flag_verified_at=None,
            status="solved",
        )
    )


@pytest.mark.parametrize(
    "policy,expected",
    [
        ("future_policy", "insufficient"),
        ("goals", "insufficient"),
        ("verified_flag", "insufficient"),
    ],
)
def test_no_implicit_success(policy, expected):
    s = snap(policy)
    s.edges = [dict(id="i001", concluded_at=None)]
    r = project_review(s)
    assert r["result"] == expected and r == project_review(s)
    assert r["unknown_time"] and all(e["ts"] for e in r["events"])


@pytest.mark.parametrize(
    "rows,expected",
    [
        ([], "insufficient"),
        ([(False, "wrong", True), (True, "correct", True)], "supported"),
        ([(True, "wrong", True)], "contradicted"),
        ([(True, "correct", False)], "insufficient"),
    ],
)
def test_platform_candidate_scope(rows, expected):
    s = snap("verified_flag")
    s.project["linked"] = True
    s.submissions = [
        dict(
            id=2,
            matches=True,
            status="verified",
            platform_claim=True,
            created_at=None,
            verified_at=None,
        )
    ]
    s.receipts = [
        dict(id=i, matches=m, status=v, verdict=v, complete=c, submitted_at=None)
        for i, (m, v, c) in enumerate(rows)
    ]
    assert project_review(s)["result"] == expected


@pytest.mark.postgres
def test_api_readonly_and_privacy():
    db = Database()
    role = "review_" + uuid4().hex
    secret = "candidate-SENSITIVE"
    path = "/private/SENSITIVE.txt"
    with db.connect() as c:
        pid = create_project(
            c, path, path, path, "misc", external_id="test", platform="fixture"
        )
        active = create_project(c, path, path, path, "misc")
        c.execute("INSERT INTO facts(project_id,id,description,created_at) SELECT %s,id,'fixture',now() FROM unnest(%s::text[]) AS id", (pid,['f123','i123','fSENSITIVE','i','f001a']))
        c.execute(
            "UPDATE projects SET status='solved',flag=%s WHERE id=%s", (secret, pid)
        )
        c.execute(
            "INSERT INTO intents(id,project_id,to_fact_id,description,creator,created_at,concluded_at) VALUES('i001',%s,'goal',%s,'operator',now(),now())",
            (pid, path),
        )
        schema = c.execute("SELECT current_schema() AS s").fetchone()["s"]
        c.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
        c.execute(
            sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                sql.Identifier(schema), sql.Identifier(role)
            )
        )
        c.execute(
            sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(
                sql.Identifier(schema), sql.Identifier(role)
            )
        )

    @contextmanager
    def connect():
        with db.connect() as c:
            c.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
            yield c
            assert (
                c.execute("SHOW transaction_read_only").fetchone()[
                    "transaction_read_only"
                ]
                == "on"
            )
            assert (
                c.execute("SHOW transaction_isolation").fetchone()[
                    "transaction_isolation"
                ]
                == "repeatable read"
            )

    app = FastAPI()
    app.include_router(router)
    app.state.ipc = SimpleNamespace(db=SimpleNamespace(connect=connect))
    try:
        with TestClient(app) as client:
            base = f"/projects/{pid}/review"
            resp = client.get(base)
            assert resp.status_code == 200
            review = resp.json()
            assert (
                review["run_status"] == "solved" and review["result"] == "insufficient"
            )
            assert "intent/i001" in review["checks"][-1]["refs"]
            exported = client.get(base + "/export")
            assert exported.text == yaml.safe_dump(review, sort_keys=False)
            summary = client.get(base, params={"view": "summary"}).json()
            assert summary == {
                k: v for k, v in review.items() if k not in ("events", "unknown_time")
            }
            for bucket in ("events", "unknown_time"):
                combined = []
                params = dict(bucket=bucket, limit=1)
                for _ in range(len(review[bucket]) + 1):
                    page = client.get(base + "/events", params=params)
                    assert page.status_code == 200 and "SENSITIVE" not in page.text
                    data = page.json()
                    combined.extend(data["items"])
                    if not data["next_cursor"]:
                        break
                    params["cursor"] = data["next_cursor"]
                assert combined == review[bucket]
            assert client.get(base + "/events?cursor=bad").status_code == 400
            assert client.get(base + "/events?limit=0").status_code == 422
            text = client.get(base + "/export?format=timeline")
            assert yaml.safe_load(exported.text) == review and text.text == timeline(
                review
            )
            for response in (resp, exported, text):
                assert "SENSITIVE" not in response.text
            assert client.get(f"/projects/{active}/review").status_code == 409
            assert client.get("/projects/missing/review").status_code == 404
            assert client.get(base + "/export?format=raw").status_code == 400
        with db.connect() as c:
            assert c.execute(
                "SELECT status,flag FROM projects WHERE id=%s", (pid,)
            ).fetchone() == dict(status="solved", flag=secret)
    finally:
        with db.connect() as c:
            c.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            c.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
        db.close()


@pytest.mark.postgres
def test_goal_proof_scope():
    db = Database()
    with db.connect() as c:
        pids = [
            create_project(c, "fixture", "fixture", "fixture", "misc") for _ in range(2)
        ]
        c.execute(
            "UPDATE projects SET completion_policy='goals',status='completed' WHERE id=%s",
            (pids[0],),
        )

        def record(pid, rid, kind, state, data):
            c.execute(
                "INSERT INTO pentest_records(project_id,id,kind,state,dedupe_key,data) VALUES(%s,%s,%s,%s,%s,%s)",
                (pid, rid, kind, state, rid, Jsonb(data)),
            )

        for i in range(4):
            gid = f"goal:{i:020x}"
            eid = f"evidence:{i:020x}"
            record(
                pids[0],
                gid,
                "goal",
                "proven",
                dict(proof=dict(goal_id=gid, evidence_ids=[eid], finding_ids=[])),
            )
            record(
                pids[i == 3],
                eid,
                "evidence",
                "recorded",
                dict(sha256="a" * 64, path="/private/test"),
            )
    r = project_review(load_snapshot(db, pids[0]))
    assert r["result"] == "insufficient" and [c["result"] for c in r["checks"]] == [
        "supported"
    ] * 3 + ["insufficient"]
    assert r["checks"][-1]["gaps"] == ["missing_evidence_record"]
    db.close()
