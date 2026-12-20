from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


EXPLORER = "EXPLORER"
PLAN = "PLAN"
EXECUTE = "EXECUTE"
RESEARCH = "RESEARCH"
PHASES = (EXPLORER, PLAN, EXECUTE, RESEARCH)
TRANSITIONS = {
    EXPLORER: (PLAN,),
    PLAN: (EXECUTE, EXPLORER),
    EXECUTE: (RESEARCH,),
    RESEARCH: (EXPLORER, PLAN),
}

ACTIVE = "active"
WAITING = "waiting"
BLOCKED = "blocked"
STALLED = "stalled"
NEEDS_OPERATOR = "needs_operator"
STOPPED = "stopped"
STATUSES = (ACTIVE, WAITING, BLOCKED, STALLED, NEEDS_OPERATOR, STOPPED)
CONCLUSIONS = ("supported", "refuted", "inconclusive")

CANDIDATE_KEYS = ("claim", "why", "refs")
PLAN_KEYS = ("action", "expected_observation", "success", "failure", "stop_condition")


class TransitionRejected(ValueError):
    pass


class StateConflict(RuntimeError):
    pass


@dataclass(frozen=True)
class WorkerState:
    worker_id: int
    project_id: str
    slot: int
    generation: int
    phase: str
    phase_revision: int
    revision: int
    focus_question: str = ""
    candidates: list = field(default_factory=list)
    plan: dict = field(default_factory=dict)
    exit_conditions: list = field(default_factory=list)
    phase_artifact: dict = field(default_factory=dict)
    next_action: str = ""
    blockers: list = field(default_factory=list)
    waiting_reason: str = ""
    status: str = ACTIVE
    idle_turns: int = 0
    turns_total: int = 0
    turn_active: bool = False
    turn_started_at: Any = None
    turn_start_outcome_id: int = 0
    last_turn_completed_at: Any = None
    last_outcome_at: Any = None
    last_outcome_watermark: int = 0
    current_work_id: int | None = None
    lease_state: dict = field(default_factory=dict)
    consumed_brief_ids: list = field(default_factory=list)
    initial_brief_consumed_at: Any = None
    consecutive_stall_episodes: int = 0
    last_advisor_at: Any = None
    next_advisor_eligible_at: Any = None
    created_at: Any = None
    updated_at: Any = None
    member: str = ""

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _refs(value: Any) -> list:
    if not isinstance(value, list):
        return []
    return [item for item in value if item is not None and str(item).strip()]


def candidate_errors(candidates: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(candidates, list) or not candidates:
        return ["candidates must contain at least one concrete candidate"]
    for index, item in enumerate(candidates):
        if not isinstance(item, dict):
            errors.append(f"candidate[{index}] must be an object")
            continue
        for key in CANDIDATE_KEYS:
            value = item.get(key)
            if key == "refs":
                if not _refs(value):
                    errors.append(f"candidate[{index}].refs needs an item, evidence or State reference")
            elif not _text(value):
                errors.append(f"candidate[{index}].{key} is required")
    return errors


def plan_errors(plan: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(plan, dict) or not plan:
        return ["plan must be an object with an executable next probe"]
    for key in PLAN_KEYS:
        if not _text(plan.get(key)):
            errors.append(f"plan.{key} is required")
    return errors


def artifact_errors(current: str, target: str, artifact: Any) -> list[str]:
    data = artifact if isinstance(artifact, dict) else {}
    if current in (EXPLORER, PLAN):
        return []
    if current == EXECUTE and target == RESEARCH:
        errors: list[str] = []
        receipt = data.get("receipt")
        if not (_text(receipt) or (isinstance(receipt, dict) and receipt)):
            errors.append("EXECUTE to RESEARCH requires an actual action receipt")
        refs = _refs(data.get("observation_refs")) or _refs(data.get("evidence_refs"))
        if not refs:
            errors.append("EXECUTE to RESEARCH requires observation or evidence refs")
        return errors
    if current == RESEARCH:
        errors = []
        if _text(data.get("conclusion")) not in CONCLUSIONS:
            errors.append("RESEARCH exit requires conclusion supported, refuted or inconclusive")
        if not _refs(data.get("evidence_refs")):
            errors.append("RESEARCH exit requires evidence_refs")
        if not _text(data.get("impact")):
            errors.append("RESEARCH exit requires the impact on the next question")
        return errors
    return []


def transition_errors(state: WorkerState, target: str, *, artifact: dict | None = None, candidates: Any = None, plan: Any = None) -> list[str]:
    if target not in PHASES:
        return [f"unknown phase: {target}"]
    if target not in TRANSITIONS.get(state.phase, ()):
        return [f"illegal transition {state.phase} -> {target}"]
    errors: list[str] = []
    candidates_value = state.candidates if candidates is None else candidates
    plan_value = state.plan if plan is None else plan
    if target == PLAN:
        errors.extend(candidate_errors(candidates_value))
    elif target == EXECUTE:
        errors.extend(plan_errors(plan_value))
    errors.extend(artifact_errors(state.phase, target, artifact))
    return errors


def coerce_worker_state(row: dict) -> WorkerState:
    data = dict(row)
    for key in ("candidates", "exit_conditions", "blockers", "consumed_brief_ids"):
        if data.get(key) is None:
            data[key] = []
    for key in ("plan", "phase_artifact", "lease_state"):
        if data.get(key) is None:
            data[key] = {}
    allowed = WorkerState.__dataclass_fields__
    return WorkerState(**{key: value for key, value in data.items() if key in allowed})
