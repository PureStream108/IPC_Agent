"""Deterministic control loop over the contract, observations and judgments."""

from __future__ import annotations

from backend.foundation import store
from backend.foundation.contracts import work_question
from backend.foundation.evaluator import aggregate, evaluate, open_required_items
from backend.foundation.models import SUPPORTED, TASK_ENGINE


def _snapshot(conn, project_id: str) -> dict:
    contract, items = store.current_contract(conn, project_id)
    if contract is None:
        return {
            "contract": None,
            "items": [],
            "judgments": [],
            "verdict": None,
            "supported": [],
            "open": [],
        }
    observations = store.observations(conn, project_id)
    judgments = evaluate(contract, items, observations)
    verdict = aggregate(items, judgments)
    return {
        "contract": contract,
        "items": items,
        "judgments": judgments,
        "verdict": verdict,
        "supported": [j.item_key for j in judgments if j.result == SUPPORTED],
        "open": open_required_items(items, judgments),
    }


def recompute(conn, project_id: str) -> dict:
    state = _snapshot(conn, project_id)
    if state["contract"] is not None:
        store.save_judgments(
            conn, project_id, state["judgments"], contract_version=state["contract"].version
        )
        store.set_verdict(
            conn, project_id, state["verdict"], contract_version=state["contract"].version
        )
    return state


def ensure_work(conn, project_id: str, state: dict | None = None) -> list[int]:
    state = state or recompute(conn, project_id)
    if state["contract"] is None:
        return []
    created: list[int] = []
    for item in state["open"]:
        work_id = store.ensure_work(
            conn,
            project_id,
            item.key,
            work_question(item),
            kind="investigate",
            delivery={"item": item.key, "kind": item.kind},
        )
        if work_id is not None:
            created.append(work_id)
    return created


def settle(conn, project_id: str, *, keep_open: bool = True) -> dict:
    """Re-judge the project and queue work for whatever is still unproven."""

    state = recompute(conn, project_id)
    if keep_open and state["contract"] is not None:
        state["created_work"] = ensure_work(conn, project_id, state)
    else:
        state["created_work"] = []
    return state


def close_ready(conn, project_id: str) -> bool:
    state = recompute(conn, project_id)
    return state["verdict"] == SUPPORTED


def summary(conn, project_id: str, *, read_only: bool = False) -> dict:
    state = _snapshot(conn, project_id) if read_only else recompute(conn, project_id)
    contract = state["contract"]
    from backend.foundation.context import item_description

    return {
        "engine": TASK_ENGINE,
        "verdict": state["verdict"],
        "version": contract.version if contract else None,
        "policy": contract.policy if contract else None,
        "objective": contract.objective if contract else None,
        "scope": contract.scope if contract else None,
        "items": [
            {
                "key": item.key,
                "kind": item.kind,
                "required": item.required,
                "description": item_description(item),
                "result": next(
                    (j.result for j in state["judgments"] if j.item_key == item.key), None
                ),
                "gaps": list(
                    next((j.gaps for j in state["judgments"] if j.item_key == item.key), ())
                ),
            }
            for item in state["items"]
        ],
        "work": [
            {
                "id": int(work.id),
                "item": work.item_key,
                "kind": work.kind,
                "status": work.status,
                "question": work.question,
                "member": work.member,
                "attempts": work.attempts,
            }
            for work in store.work_rows(conn, project_id)
        ],
        "work_counts": store.counts(conn, project_id),
    }
