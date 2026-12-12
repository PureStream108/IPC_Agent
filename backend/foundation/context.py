"""Assemble what one round of work needs, not the whole transcript."""

from __future__ import annotations

from backend.foundation.evaluator import aggregate
from backend.foundation.models import (
    ITEM_FLAG,
    OBS_MEMBER_CLAIM,
    OBS_WORK_PROPOSAL,
)

RULES = [
    "The acceptance contract is fixed. You may add evidence for your assigned item; you cannot change or shrink the acceptance items, and you cannot mark the project passed.",
    "A missing record is not a refutation, and a rejection of one candidate does not prove the item false. Report the gap instead of upgrading a claim.",
    "Cite evidence by its recorded reference (artifact path plus sha256, command, or record id). A claim without a locatable record stays unsupported.",
    "Only the verifier turns evidence into a judgment. When the evidence cannot settle the item, say what is missing and stop.",
]

LEGACY_KEYS = (
    "facts",
    "facts_snapshot",
    "handoff",
    "goal",
    "latest_fact_id",
    "assigned_intent",
    "assigned_intent_sources",
    "open_intents",
)


def item_description(item) -> str:
    if item.kind == ITEM_FLAG:
        return "flag"
    return str(
        (item.criteria or {}).get("description")
        or (item.target or {}).get("description")
        or item.key
    )


def _describe_item(item) -> str:
    return item_description(item)


def _evidence_refs(observations, item_key: str, limit: int = 12) -> list[dict]:
    out: list[dict] = []
    for observation in observations:
        if observation.item_key not in (None, item_key):
            continue
        if observation.kind in (OBS_WORK_PROPOSAL,):
            continue
        if observation.kind == OBS_MEMBER_CLAIM and observation.source_ref != "":
            pass
        out.append(
            {
                "ref": observation.ref,
                "kind": observation.kind,
                "source": f"{observation.source_kind}:{observation.source_ref}"[:80],
                "digest": observation.digest,
                "artifact": observation.artifact_ref,
                "at": str(observation.observed_at or ""),
            }
        )
    return out[-limit:]


def strip_legacy(payload: dict) -> dict:
    for key in LEGACY_KEYS:
        payload.pop(key, None)
    return payload


def member_view(state: dict, observations, *, work=None) -> dict:
    contract = state["contract"]
    items = state["items"]
    judgments = state["judgments"]
    by_key = {judgment.item_key: judgment for judgment in judgments}
    assigned_key = work.item_key if work is not None else None
    assigned = by_key.get(assigned_key) if assigned_key else None
    acceptance = []
    for item in items:
        judgment = by_key.get(item.key)
        acceptance.append(
            {
                "key": item.key,
                "kind": item.kind,
                "required": item.required,
                "description": _describe_item(item) if item.kind != ITEM_FLAG else "flag",
                "result": judgment.result if judgment else "insufficient",
                "gaps": list(judgment.gaps) if judgment else ["not_evaluated"],
                "refs": list(judgment.refs)[-6:] if judgment else [],
            }
        )
    return {
        "contract": {
            "version": contract.version,
            "objective": contract.objective,
            "scope": contract.scope,
            "policy": contract.policy,
            "permissions": contract.permissions,
            "budget": contract.budget,
            "stop_conditions": contract.stop_conditions,
        },
        "acceptance": acceptance,
        "verdict": aggregate(items, judgments),
        "assigned_work": (
            {
                "id": work.id,
                "item": work.item_key,
                "question": work.question,
                "delivery": work.delivery,
                "attempts": work.attempts,
            }
            if work is not None
            else None
        ),
        "judgment": (
            {
                "result": assigned.result,
                "gaps": list(assigned.gaps),
                "refs": list(assigned.refs),
            }
            if assigned is not None
            else {"result": "insufficient", "gaps": ["not_evaluated"], "refs": []}
        ),
        "evidence": _evidence_refs(observations, assigned_key or ""),
        "rules": list(RULES),
    }


def planner_view(state: dict, observations) -> dict:
    """Compact board for a planning model: items, gaps and recent evidence refs."""

    contract = state["contract"]
    items = state["items"]
    judgments = state["judgments"]
    by_key = {judgment.item_key: judgment for judgment in judgments}
    return {
        "contract": {
            "version": contract.version,
            "objective": contract.objective,
            "scope": contract.scope,
            "policy": contract.policy,
            "budget": contract.budget,
            "stop_conditions": contract.stop_conditions,
        },
        "verdict": aggregate(items, judgments),
        "items": [
            {
                "key": item.key,
                "kind": item.kind,
                "required": item.required,
                "description": _describe_item(item),
                "result": by_key[item.key].result if item.key in by_key else "insufficient",
                "gaps": list(by_key[item.key].gaps) if item.key in by_key else ["not_evaluated"],
            }
            for item in items
        ],
        "evidence": [
            {
                "ref": observation.ref,
                "kind": observation.kind,
                "item": observation.item_key,
                "source": f"{observation.source_kind}:{observation.source_ref}"[:80],
                "digest": observation.digest,
            }
            for observation in observations[-20:]
        ],
    }
