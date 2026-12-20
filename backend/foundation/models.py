from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SUPPORTED = "supported"
CONTRADICTED = "contradicted"
INSUFFICIENT = "insufficient"
NOT_APPLICABLE = "not_applicable"
RESULTS = (SUPPORTED, CONTRADICTED, INSUFFICIENT, NOT_APPLICABLE)
SEVERITY = {CONTRADICTED: 0, INSUFFICIENT: 1, SUPPORTED: 2, NOT_APPLICABLE: 3}

ITEM_FLAG = "flag"
ITEM_GOAL = "goal"
ITEM_OBJECTIVE = "objective"
ITEM_KINDS = (ITEM_FLAG, ITEM_GOAL, ITEM_OBJECTIVE)

OBS_FLAG_CANDIDATE = "flag_candidate"
OBS_FLAG_ACCEPTED = "flag_accepted"
OBS_FLAG_REJECTED = "flag_rejected"
OBS_PLATFORM_RECEIPT = "platform_receipt"
OBS_GOAL_PROPOSED = "goal_proposed"
OBS_GOAL_PROVEN = "goal_proven"
OBS_EVIDENCE_RECORDED = "evidence_recorded"
OBS_FINDING_RECORDED = "finding_recorded"
OBS_FINDING_REJECTED = "finding_rejected"
OBS_MEMBER_CLAIM = "member_claim"
OBS_WORK_PROPOSAL = "work_proposal"
OBS_OPERATOR_VERDICT = "operator_verdict"
OBS_OPERATOR_HINT = "operator_hint"
OBS_CONTRACT_REVISED = "contract_revised"
OBS_RUN_STARTED = "run_started"
OBS_RUN_RESULT = "run_result"

SOURCE_TOOL = "tool"
SOURCE_MEMBER = "member"
SOURCE_PLATFORM = "platform"
SOURCE_OPERATOR = "operator"
SOURCE_RUNTIME = "runtime"

WORK_OPEN = "open"
WORK_CLAIMED = "claimed"
WORK_DONE = "done"
WORK_DROPPED = "dropped"

TASK_ENGINE = "foundation"


@dataclass(frozen=True)
class Contract:
    project_id: str
    version: int
    objective: str
    scope: str = ""
    policy: str = ""
    permissions: dict = field(default_factory=dict)
    budget: dict = field(default_factory=dict)
    stop_conditions: list = field(default_factory=list)
    created_by: str = "operator"
    change_reason: str | None = None
    created_at: Any = None


@dataclass(frozen=True)
class Item:
    project_id: str
    contract_version: int
    key: str
    kind: str
    required: bool = True
    target: dict = field(default_factory=dict)
    criteria: dict = field(default_factory=dict)
    created_at: Any = None


@dataclass(frozen=True)
class Observation:
    id: int
    project_id: str
    kind: str
    source_kind: str
    source_ref: str = ""
    item_key: str | None = None
    contract_version: int = 0
    condition: dict = field(default_factory=dict)
    artifact_ref: str | None = None
    digest: str | None = None
    payload: dict = field(default_factory=dict)
    observed_at: Any = None

    @property
    def ref(self) -> str:
        return f"{self.kind}/{self.id}"


@dataclass(frozen=True)
class Judgment:
    item_key: str
    result: str
    refs: tuple[str, ...] = ()
    gaps: tuple[str, ...] = ()
    watermark: int = 0


@dataclass(frozen=True)
class Work:
    id: int
    project_id: str
    item_key: str
    kind: str
    status: str
    question: str
    delivery: dict = field(default_factory=dict)
    budget: dict = field(default_factory=dict)
    member: str | None = None
    attempts: int = 0
    lease_owner: str | None = None
    lease_token: str | None = None
    created_at: Any = None
    updated_at: Any = None
