"""Deterministic public projection. Never emit arbitrary record content."""

import hashlib
import re

from backend.core.review_store import POLICIES


PUBLIC_ID = (
    r"origin|goal|[if]?[0-9]+|[a-f0-9]{32}|(?:goal|evidence|finding):[a-f0-9]{20}"
)


def _ref(kind, rid):
    rid = str(rid)
    if not re.fullmatch(PUBLIC_ID, rid):
        rid = "ref-" + hashlib.sha256(rid.encode()).hexdigest()[:16]
    return f"{kind}/{rid}"


def _refs(value, optional=False):
    if value is None and optional:
        return []
    if isinstance(value, list) and all(isinstance(i, str) and i for i in value):
        return value
    return None


def project_review(s, *, with_events=True):
    p = s.project
    events, checks = [], []

    def event(ref, kind, ts):
        if with_events:
            events.append(dict(ref=ref, kind=kind, ts=ts))

    def check(key, result, refs=(), gaps=()):
        checks.append(
            dict(
                item=key, result=result, refs=sorted(set(refs)), gaps=sorted(set(gaps))
            )
        )

    event("project", "created", p["created_at"])
    event("project", "terminal_status_recorded", None)
    if p["flag_verified_at"]:
        event("project", "verification_time_recorded", p["flag_verified_at"])
    for f in s.facts:
        event(_ref("fact", f["id"]), "statement_recorded", f["created_at"])
    edges = [_ref("intent", e["id"]) for e in s.edges]
    for ref, e in zip(edges, s.edges):
        event(ref, "goal_edge_recorded", e["concluded_at"])
    local, platform = [], []
    for sub in s.submissions:
        ref = _ref("submission", sub["id"])
        event(ref, "submission_recorded", sub["created_at"])
        if sub["matches"] and sub["status"] == "verified":
            (platform if sub["platform_claim"] else local).append(ref)
            event(ref, "confirmation_recorded", sub["verified_at"])
    if s.policy == "verified_flag":
        gaps = ([] if edges else ["missing_goal_edge"]) + (
            [] if local else ["missing_matching_local_confirmation"]
        )
        check(
            "local_confirmation",
            "insufficient" if gaps else "supported",
            edges + local,
            gaps,
        )
    elif s.policy == "platform_flags":
        ok, against, partial = [], [], []
        for r in s.receipts:
            ref = _ref("receipt", r["id"])
            event(ref, "platform_submission_recorded", r["submitted_at"])
            if not r["matches"] or r["verdict"] != r["status"]:
                continue
            if r["status"] == "wrong":
                against.append(ref)
            elif r["status"] == "correct":
                (ok if r["complete"] else partial).append(ref)
        if platform:
            check("platform_confirmation_recorded", "supported", platform)
        gaps = (
            ["matching_rejection"]
            if against
            else []
            if ok
            else ["partial_receipt" if partial else "missing_matching_platform_receipt"]
        )
        check(
            "platform_receipt",
            "contradicted" if against else "supported" if ok else "insufficient",
            edges + ok + against + partial,
            gaps,
        )
    elif s.policy == "goals":
        records = {r["id"]: r for r in s.records}
        for r in s.records:
            event(_ref(r["kind"], r["id"]), "record_created", r["created_at"])
        for g in (r for r in s.records if r["kind"] == "goal"):
            ref = _ref("goal", g["id"])
            if g["required"] is False:
                check(ref, "not_applicable", [ref])
                continue
            gaps, refs = set(), [ref]
            if (
                (g["required"] is not None and g["required"] is not True)
                or g["state"] != "proven"
                or g["proof_goal"] != g["id"]
            ):
                gaps.add("missing_goal_proof")
            evidence = _refs(g["evidence_ids"])
            findings = _refs(g["finding_ids"], optional=True)
            if not evidence or findings is None:
                gaps.add("invalid_proof_references")
            evidence = set(evidence or [])
            against = False
            for fid in findings or []:
                f = records.get(fid)
                if not f or f["kind"] != "finding":
                    gaps.add("missing_finding")
                    continue
                refs.append(_ref("finding", fid))
                same_generation = (
                    g["generation"] is None or g["generation"] == f["generation"]
                )
                if not same_generation:
                    gaps.add("generation_mismatch")
                if (
                    same_generation
                    and f["state"] == "rejected"
                    and f["review_outcome"] == "rejected"
                    and g["proof_goal"] == g["id"]
                    and g["state"] == "proven"
                ):
                    against = True
                    gaps.add("finding_rejected")
                if f["state"] != "confirmed":
                    gaps.add("finding_not_confirmed")
                ids = _refs(f["finding_evidence"])
                if not ids:
                    gaps.add("missing_finding_evidence")
                evidence.update(ids or [])
                reviewed = _refs(f["review_evidence"])
                if not reviewed or f["review_outcome"] != f["state"]:
                    gaps.add("missing_finding_evidence")
                evidence.update(reviewed or [])
            for eid in evidence:
                e = records.get(eid)
                if (
                    not e
                    or e["kind"] != "evidence"
                    or not e["has_digest"]
                    or e["state"] != "recorded"
                ):
                    gaps.add("missing_evidence_record")
                    continue
                refs.append(_ref("evidence", eid))
                if g["generation"] is not None and g["generation"] != e["generation"]:
                    gaps.add("generation_mismatch")
            check(
                ref,
                "contradicted" if against else "insufficient" if gaps else "supported",
                refs,
                gaps,
            )
        if not any(c["result"] != "not_applicable" for c in checks):
            check("required_goals", "insufficient", gaps=["no_required_goals"])
    else:
        check("policy", "insufficient", gaps=["unknown_policy"])
    states = {c["result"] for c in checks}
    result = next(
        k
        for k in ("contradicted", "insufficient", "supported", "not_applicable")
        if k in states
    )
    review = dict(
        version=1,
        run_status=p["status"],
        completion_policy=p["completion_policy"]
        if p["completion_policy"] in POLICIES
        else "unknown",
        assessed_policy=s.policy,
        result=result,
        checks=checks,
    )
    if with_events:
        ordered = sorted(events, key=lambda e: (e["ts"] or "", e["ref"], e["kind"]))
        review.update(
            events=[e for e in ordered if e["ts"]],
            unknown_time=[e for e in ordered if not e["ts"]],
        )
    return review


def timeline(review):
    lines = [
        f"v{review['version']} {review['run_status']} | {review['completion_policy']} -> {review['assessed_policy']} | {review['result']}"
    ]
    for c in review["checks"]:
        lines.append(
            f"{c['item']}: {c['result']} | refs={','.join(c['refs'])} | gaps={','.join(c['gaps'])}"
        )
    lines.extend(
        f"[{e['ts'] or 'unknown'}] {e['kind']} {e['ref']}"
        for e in review["events"] + review["unknown_time"]
    )
    return "\n".join(lines) + "\n"
