from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ProjectStatus = Literal[
    "created",
    "running",
    "parked",
    "flag_found",
    "solved",
    "completed",
    "timeout",
    "infra_error",
    "failed",
    "stopped",
]


class ProjectReason(BaseModel):
    worker: str
    trigger: str
    started_at: str
    last_heartbeat_at: str


class Attachment(BaseModel):
    id: str
    filename: str
    path: str
    created_at: str


class Broadcast(BaseModel):
    id: int
    project_id: str | None = None
    title: str
    flag: str
    created_at: str


class MemberSeat(BaseModel):
    member: str
    work_id: int | None = None
    item_key: str | None = None
    work_status: str | None = None
    lease_owner: str | None = None
    session_id: str | None = None


class ProjectMeta(BaseModel):
    id: str
    external_id: str | None = None
    title: str
    category: str
    task_engine: str = "foundation"
    completion_policy: str = "verified_flag"
    status: ProjectStatus
    postprocess_status: str = "not_started"
    terminal_reason: str | None = None
    flag: str | None = None
    flag_verified_at: str | None = None
    wp_path: str | None = None
    log_filename: str | None = None
    runtime_phase: str = "idle"
    runtime_error: str | None = None
    verdict: str | None = None
    priority: int = 0
    queued: bool = False
    ended_at: str | None = None
    created_at: str
    updated_at: str
    reason: ProjectReason | None = None


class ProjectSummary(ProjectMeta):
    item_count: int = 0
    open_item_count: int = 0
    observation_count: int = 0
    open_work_count: int = 0
    member_count: int = 0
    ownership: dict | None = None


class ProjectDetail(BaseModel):
    ownership: dict | None = None
    foundation: dict | None = None
    project: ProjectMeta
    members: list[MemberSeat] = Field(default_factory=list)
    attachments: list[Attachment] = Field(default_factory=list)


def _non_empty(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        raise ValueError("must not be empty")
    return text


class CreateHintInline(BaseModel):
    content: str
    creator: str

    _v = field_validator("content", "creator")(lambda cls, v: _non_empty(v))


class CreateProjectRequest(BaseModel):
    title: str
    origin: str
    goal: str
    category: str = "misc"
    hints: list[CreateHintInline] | None = None
    pentest: dict | None = None
    external_id: str | None = None
    priority: int = 0

    _v = field_validator("title", "origin", "goal")(lambda cls, v: _non_empty(v))


class ReasonClaimRequest(BaseModel):
    worker: str
    trigger: str

    _v = field_validator("worker", "trigger")(lambda cls, v: _non_empty(v))


class HeartbeatRequest(BaseModel):
    worker: str
    lease_token: str | None = None

    _v = field_validator("worker")(lambda cls, v: _non_empty(v))


class CompleteRequest(BaseModel):
    from_: list[str] = Field(default_factory=list, alias="from")
    description: str = "flag submitted through the completion entry"
    worker: str = "operator"
    flag: str | None = None

    model_config = ConfigDict(populate_by_name=True)

    _v = field_validator("description", "worker")(lambda cls, v: _non_empty(v))
