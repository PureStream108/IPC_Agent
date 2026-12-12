"""Glue between the foundation layers and the existing runtime."""

from __future__ import annotations

from backend.foundation import controller, ledger, store
from backend.foundation.context import member_view
from backend.foundation.models import ENGINE_FOUNDATION, ENGINE_LEGACY


def engine_for(config) -> str:
    runtime = getattr(config, "runtime", None)
    enabled = bool(getattr(runtime, "foundation_enabled", True))
    return ENGINE_FOUNDATION if enabled else ENGINE_LEGACY


def project_engine(db, project_id: str) -> str:
    try:
        with db.connect() as conn:
            return store.engine(conn, project_id)
    except Exception:
        return ENGINE_LEGACY


def project_is_foundation(db, project_id: str) -> bool:
    return project_engine(db, project_id) == ENGINE_FOUNDATION


def bootstrap(db, project_id: str) -> dict:
    with db.connect() as conn:
        return controller.settle(conn, project_id)


def judge(db, project_id: str) -> dict:
    with db.connect() as conn:
        return controller.recompute(conn, project_id)


def member_context(db, project_id: str, work_id) -> dict | None:
    with db.connect() as conn:
        state = controller.recompute(conn, project_id)
        if state["contract"] is None:
            return None
        work = store.work_row(conn, project_id, work_id) if work_id is not None else None
        observations = store.observations(conn, project_id)
        return member_view(state, observations, work=work)


def project_summary(db, project_id: str) -> dict:
    with db.connect() as conn:
        return controller.summary(conn, project_id)


def open_work(db, project_id: str) -> list:
    with db.connect() as conn:
        return store.open_work(conn, project_id)


def claim_work(db, project_id: str, work_id, member: str, *, lease_owner: str, timeout: int) -> str | None:
    with db.connect() as conn:
        return store.claim_work(
            conn, project_id, work_id, member, lease_owner=lease_owner, timeout=timeout
        )


def heartbeat_work(db, project_id: str, work_id, *, lease_owner: str, lease_token: str, timeout: int) -> bool:
    with db.connect() as conn:
        return store.heartbeat_work(
            conn,
            project_id,
            work_id,
            lease_owner=lease_owner,
            lease_token=lease_token,
            timeout=timeout,
        )


def release_work(db, project_id: str, work_id, *, lease_owner: str, lease_token: str) -> None:
    with db.connect() as conn:
        store.release_work(conn, project_id, work_id, lease_owner=lease_owner, lease_token=lease_token)


def finish_work(db, project_id: str, work_id, *, status: str = "done", lease_token: str | None = None, force: bool = False) -> bool:
    with db.connect() as conn:
        return store.finish_work(conn, project_id, work_id, status=status, lease_token=lease_token, force=force)


def record_proposal(db, project_id: str, member: str, text: str) -> None:
    with db.connect() as conn:
        ledger.work_proposal(conn, project_id, member=member, text=text)


def record_claim(db, project_id: str, member: str, work_id, text: str) -> None:
    with db.connect() as conn:
        ledger.member_claim(conn, project_id, member=member, work_id=work_id, text=text)
        controller.recompute(conn, project_id)


def record_flag(
    db,
    project_id: str,
    *,
    candidate: str,
    accepted: bool,
    source: str,
    detail: str = "",
    matches_project: bool = False,
    evidence_artifact: str | None = None,
    submission_id=None,
) -> None:
    with db.connect() as conn:
        if accepted:
            ledger.flag_accepted(
                conn,
                project_id,
                candidate=candidate,
                source=source,
                evidence_artifact=evidence_artifact,
                submission_id=submission_id,
            )
        else:
            ledger.flag_rejected(
                conn,
                project_id,
                candidate=candidate,
                source=source,
                detail=detail,
                matches_project=matches_project,
                submission_id=submission_id,
            )
        controller.recompute(conn, project_id)


def record_platform_receipt(
    db,
    project_id: str,
    *,
    candidate: str,
    status: str,
    complete: bool,
    source: str,
    receipt_id,
    submitted_at=None,
) -> None:
    with db.connect() as conn:
        ledger.platform_receipt(
            conn,
            project_id,
            candidate=candidate,
            status=status,
            complete=complete,
            source=source,
            receipt_id=receipt_id,
            submitted_at=submitted_at,
        )
        controller.recompute(conn, project_id)


def supported(db, project_id: str) -> bool:
    with db.connect() as conn:
        return controller.close_ready(conn, project_id)
