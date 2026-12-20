from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from backend.api.deps import get_state
from backend.api.pentest import _public
from backend.core.state import AppState
from backend.pentest import store as pentest_store
from backend.workers import observability

router = APIRouter(tags=["workers"])
_STATE = Depends(get_state)


@router.get("/projects/{project_id}/workers")
def read_workers(
    project_id: str,
    event_limit: int = Query(60, ge=0, le=500),
    request_limit: int = Query(25, ge=0, le=100),
    compaction_limit: int = Query(25, ge=0, le=100),
    state: AppState = _STATE,
):
    """Read per-worker phases, focus, sparse advice metrics, and Diamond context use."""
    try:
        with state.db.connect() as conn:
            flag = pentest_store.project(conn, project_id).get("flag")
            runtime = getattr(state.config, "runtime", None)
            ratio = float(getattr(runtime, "diamond_compaction_trigger_ratio", 0.60) or 0.60)
            data = observability.project_view(
                conn, project_id, event_limit=event_limit, request_limit=request_limit,
                compaction_limit=compaction_limit, trigger_ratio=ratio,
                project_known=True,
            )
        return _public(data, flag)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
