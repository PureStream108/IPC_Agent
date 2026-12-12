from __future__ import annotations

import yaml
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from backend.api.deps import get_state
from backend.blackboard import graph_store
from backend.core.project_review import project_review, timeline
from backend.core.redaction import redact_object
from backend.core.replay import build_timeline, export_yaml
from backend.core.review_store import NotTerminal, load_snapshot
from backend.core.review_pages import event_page
from backend.core.state import AppState

router = APIRouter(tags=["graph"])



_GET_STATE_DEPENDENCY = Depends(get_state)

@router.get("/projects/{project_id}/export")
def export_project(project_id: str, format: str = "yaml", state: AppState = _GET_STATE_DEPENDENCY):
    if format not in ("yaml", "timeline"):
        raise HTTPException(400, "format must be yaml or timeline")
    with state.db.connect() as conn:
        detail = graph_store.project_detail(conn, project_id)
    if detail is None:
        raise HTTPException(404, "Project not found")
    public_detail = detail.__class__.model_validate(
        redact_object(detail.model_dump(mode="json"), detail.project.flag)
    )
    text = export_yaml(public_detail) if format == "yaml" else _timeline_text(public_detail)
    return Response(content=text, media_type="text/plain")


def _timeline_text(detail) -> str:
    events = build_timeline(detail)
    lines = []
    for ev in events:
        lines.append(f"[{ev['ts']}] {ev['kind'].upper()} {ev.get('label','')}".rstrip())
        if ev.get("detail"):
            lines.append(f"  {ev['detail']}")
    return "\n".join(lines) + "\n"


@router.get("/projects/{project_id}/replay")
def replay_timeline(project_id: str, state: AppState = _GET_STATE_DEPENDENCY):
    """Ordered event frames for the UI replay (Seed.md 重放)."""
    with state.db.connect() as conn:
        detail = graph_store.project_detail(conn, project_id)
    if detail is None:
        raise HTTPException(404, "Project not found")
    public_detail = detail.__class__.model_validate(
        redact_object(detail.model_dump(mode="json"), detail.project.flag)
    )
    return {"events": build_timeline(public_detail)}


FOUNDATION_TERMINAL = frozenset(
    {"solved", "completed", "stopped", "timeout", "failed", "infra_error"}
)


def _foundation_review(state, pid, *, with_events=True) -> dict | None:
    from backend.foundation import store as foundation_store
    from backend.foundation.evaluator import aggregate, evaluate

    with state.db.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        row = conn.execute(
            "SELECT status, completion_policy FROM projects WHERE id=%s", (pid,)
        ).fetchone()
        if row is None or not foundation_store.is_foundation(conn, pid):
            return None
        contract, items = foundation_store.current_contract(conn, pid)
        observations = foundation_store.observations(conn, pid)
    judgments = evaluate(contract, items, observations)
    verdict = aggregate(items, judgments)
    checks = [
        {
            "item": judgment.item_key,
            "result": judgment.result,
            "refs": sorted(judgment.refs),
            "gaps": sorted(judgment.gaps),
        }
        for judgment in judgments
    ]
    review = {
        "version": 1,
        "run_status": row["status"],
        "completion_policy": row["completion_policy"] or "unknown",
        "assessed_policy": contract.policy if contract else "unknown",
        "result": verdict or "insufficient",
        "checks": checks,
    }
    if with_events:
        events = [
            {"ref": observation.ref, "kind": observation.kind, "ts": observation.observed_at}
            for observation in observations
        ]
        ordered = sorted(events, key=lambda item: (item["ts"] or "", item["ref"], item["kind"]))
        review["events"] = [item for item in ordered if item["ts"]]
        review["unknown_time"] = [item for item in ordered if not item["ts"]]
    return review


def _review(state, pid, *, full=True):
    foundation = _foundation_review(state, pid, with_events=full)
    if foundation is not None:
        if foundation["run_status"] not in FOUNDATION_TERMINAL:
            raise HTTPException(409, 'Project is not terminal')
        return foundation
    try:
        snapshot = load_snapshot(state.db, pid, include_facts=full)
    except NotTerminal:
        raise HTTPException(409, 'Project is not terminal') from None
    if snapshot is None:
        raise HTTPException(404, 'Project not found')
    return project_review(snapshot, with_events=full)


@router.get('/projects/{project_id}/review')
def review_project(project_id: str, state: AppState = _GET_STATE_DEPENDENCY, view: Literal['full','summary']='full'):
    return _review(state, project_id, full=view=='full')


@router.get('/projects/{project_id}/review/events')
def review_events(project_id: str, bucket: Literal['events','unknown_time']='events', cursor: str | None=Query(None,max_length=2048), limit: int=Query(50,ge=1,le=200), state: AppState = _GET_STATE_DEPENDENCY):
    try:
        page = event_page(state.db, project_id, bucket, cursor, limit)
    except NotTerminal:
        raise HTTPException(409, 'Project is not terminal') from None
    except ValueError:
        raise HTTPException(400, 'Invalid review cursor') from None
    if page is None:
        raise HTTPException(404, 'Project not found')
    return page


@router.get('/projects/{project_id}/review/export')
def export_review(project_id: str, format: str = 'yaml', state: AppState = _GET_STATE_DEPENDENCY):
    if format not in ('yaml', 'timeline'):
        raise HTTPException(400, 'format must be yaml or timeline')
    review = _review(state, project_id)
    return Response(yaml.dump(review, Dumper=getattr(yaml, 'CSafeDumper', yaml.SafeDumper), sort_keys=False) if format == 'yaml' else timeline(review),
                    media_type='application/yaml' if format == 'yaml' else 'text/plain')
