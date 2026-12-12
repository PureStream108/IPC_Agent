"""Convert domain events into provenance-carrying observations."""

from __future__ import annotations

import hashlib

from backend.foundation import store
from backend.foundation.contracts import FLAG_ITEM
from backend.foundation.models import (
    OBS_EVIDENCE_RECORDED,
    OBS_FINDING_RECORDED,
    OBS_FINDING_REJECTED,
    OBS_FLAG_ACCEPTED,
    OBS_FLAG_CANDIDATE,
    OBS_FLAG_REJECTED,
    OBS_GOAL_PROVEN,
    OBS_MEMBER_CLAIM,
    OBS_OPERATOR_VERDICT,
    OBS_PLATFORM_RECEIPT,
    OBS_WORK_PROPOSAL,
    SOURCE_MEMBER,
    SOURCE_OPERATOR,
    SOURCE_PLATFORM,
    SOURCE_RUNTIME,
    SOURCE_TOOL,
)


def candidate_digest(candidate: str | None) -> str | None:
    text = str(candidate or "").strip()
    if not text:
        return None
    return hashlib.sha256(text.encode()).hexdigest()


def _flag_item_key(conn, project_id: str) -> str:
    contract, items = store.current_contract(conn, project_id)
    del contract
    for item in items:
        if item.kind == "flag":
            return item.key
    return FLAG_ITEM


def flag_candidate(conn, project_id: str, *, candidate: str, status: str, source: str, submission_id=None) -> int | None:
    return store.record(
        conn,
        project_id,
        kind=OBS_FLAG_CANDIDATE,
        source_kind=SOURCE_MEMBER if str(source).startswith("member") else SOURCE_RUNTIME,
        source_ref=str(source),
        item_key=_flag_item_key(conn, project_id),
        digest=candidate_digest(candidate),
        payload={"status": status, "submission": submission_id},
        dedupe_key=f"candidate:{submission_id or candidate_digest(candidate)}:{status}",
    )


def flag_accepted(conn, project_id: str, *, candidate: str, source: str, evidence_artifact=None, submission_id=None) -> int | None:
    return store.record(
        conn,
        project_id,
        kind=OBS_FLAG_ACCEPTED,
        source_kind=SOURCE_PLATFORM if str(source).startswith("platform") else SOURCE_MEMBER,
        source_ref=str(source),
        item_key=_flag_item_key(conn, project_id),
        digest=candidate_digest(candidate),
        artifact_ref=evidence_artifact,
        payload={"submission": submission_id},
        dedupe_key=f"accepted:{submission_id or candidate_digest(candidate)}",
    )


def flag_rejected(conn, project_id: str, *, candidate: str, source: str, detail: str, matches_project: bool, submission_id=None) -> int | None:
    return store.record(
        conn,
        project_id,
        kind=OBS_FLAG_REJECTED,
        source_kind=SOURCE_PLATFORM,
        source_ref=str(source),
        item_key=_flag_item_key(conn, project_id),
        digest=candidate_digest(candidate),
        payload={"matches_project": bool(matches_project), "detail": str(detail or "")[:400], "submission": submission_id},
        dedupe_key=f"rejected:{submission_id or candidate_digest(candidate)}",
    )


def platform_receipt(conn, project_id: str, *, candidate: str, status: str, complete: bool, source: str, receipt_id, submitted_at=None) -> int | None:
    return store.record(
        conn,
        project_id,
        kind=OBS_PLATFORM_RECEIPT,
        source_kind=SOURCE_PLATFORM,
        source_ref=str(source),
        item_key=_flag_item_key(conn, project_id),
        digest=candidate_digest(candidate),
        payload={"status": status, "complete": bool(complete)},
        observed_at=submitted_at,
        dedupe_key=f"receipt:{receipt_id}",
    )


def goal_proven(conn, project_id: str, *, goal_key: str, evidence: list[dict], findings: list[dict], generation=None, record_id=None, candidate_check: bool = True) -> int | None:
    return store.record(
        conn,
        project_id,
        kind=OBS_GOAL_PROVEN,
        source_kind=SOURCE_MEMBER,
        source_ref=str(record_id or goal_key),
        item_key=goal_key,
        payload={
            "evidence": evidence,
            "findings": findings,
            "generation": generation,
            "verification": "candidate" if candidate_check else "none",
        },
        dedupe_key=f"proven:{record_id or goal_key}:{len(evidence)}:{len(findings)}",
    )


def evidence_recorded(conn, project_id: str, *, key: str, digest: str | None, generation=None, path=None) -> int | None:
    return store.record(
        conn,
        project_id,
        kind=OBS_EVIDENCE_RECORDED,
        source_kind=SOURCE_TOOL,
        source_ref=str(key),
        payload={"key": key, "digest": digest, "generation": generation, "path": path},
        digest=digest,
        dedupe_key=f"evidence:{key}",
    )


def finding_recorded(conn, project_id: str, *, key: str, state: str, generation=None) -> int | None:
    return store.record(
        conn,
        project_id,
        kind=OBS_FINDING_RECORDED,
        source_kind=SOURCE_MEMBER,
        source_ref=str(key),
        payload={"key": key, "state": state, "generation": generation},
        dedupe_key=f"finding:{key}:{state}",
    )


def finding_rejected(conn, project_id: str, *, key: str, generation=None, review_id=None) -> int | None:
    return store.record(
        conn,
        project_id,
        kind=OBS_FINDING_REJECTED,
        source_kind=SOURCE_MEMBER,
        source_ref=str(review_id or key),
        payload={"key": key, "generation": generation},
        dedupe_key=f"finding_rejected:{key}:{review_id}",
    )


def member_claim(conn, project_id: str, *, member: str, work_id, text: str) -> int | None:
    return store.record(
        conn,
        project_id,
        kind=OBS_MEMBER_CLAIM,
        source_kind=SOURCE_MEMBER,
        source_ref=str(member),
        payload={"text": str(text or "")[:2000], "work": work_id},
        dedupe_key=f"claim:{member}:{work_id}:{hashlib.sha1(str(text).encode()).hexdigest()[:16]}",
    )


def work_proposal(conn, project_id: str, *, member: str, text: str) -> int | None:
    return store.record(
        conn,
        project_id,
        kind=OBS_WORK_PROPOSAL,
        source_kind=SOURCE_MEMBER,
        source_ref=str(member),
        payload={"text": str(text or "")[:2000]},
        dedupe_key=f"proposal:{member}:{hashlib.sha1(str(text).encode()).hexdigest()[:16]}",
    )


def operator_verdict(conn, project_id: str, *, accepted: bool, note: str = "", operator: str = "operator") -> int | None:
    return store.record(
        conn,
        project_id,
        kind=OBS_OPERATOR_VERDICT,
        source_kind=SOURCE_OPERATOR,
        source_ref=str(operator),
        payload={"accepted": bool(accepted), "note": str(note or "")[:1000]},
        dedupe_key=f"operator:{operator}:{accepted}:{hashlib.sha1(str(note).encode()).hexdigest()[:16]}",
    )
