"""Pure judgment functions: contract + observations in, per-item verdict out."""

from __future__ import annotations

from backend.foundation.models import (
    CONTRADICTED,
    INSUFFICIENT,
    ITEM_FLAG,
    ITEM_GOAL,
    ITEM_OBJECTIVE,
    NOT_APPLICABLE,
    OBS_EVIDENCE_RECORDED,
    OBS_FINDING_RECORDED,
    OBS_FINDING_REJECTED,
    OBS_FLAG_ACCEPTED,
    OBS_FLAG_REJECTED,
    OBS_GOAL_PROVEN,
    OBS_OPERATOR_VERDICT,
    OBS_PLATFORM_RECEIPT,
    SUPPORTED,
    Contract,
    Item,
    Judgment,
    Observation,
)


def _watermark(observations) -> int:
    return max((int(o.id or 0) for o in observations), default=0)


def _flag(item: Item, observations: list[Observation]) -> Judgment:
    accepted = [o for o in observations if o.kind == OBS_FLAG_ACCEPTED]
    rejected = [o for o in observations if o.kind == OBS_FLAG_REJECTED]
    receipts = [o for o in observations if o.kind == OBS_PLATFORM_RECEIPT]
    mode = str((item.criteria or {}).get("mode") or "local")
    if mode != "platform":
        if accepted:
            return Judgment(
                item.key, SUPPORTED, tuple(o.ref for o in accepted), (), _watermark(observations)
            )
        gaps = ("missing_local_confirmation",) + (
            ("rejected_candidates_only",) if rejected else ()
        )
        return Judgment(
            item.key, INSUFFICIENT, tuple(o.ref for o in rejected), gaps, _watermark(observations)
        )
    correct = [o for o in receipts if (o.payload or {}).get("status") == "correct"]
    complete = [o for o in correct if (o.payload or {}).get("complete", True)]
    partial = [o for o in correct if not (o.payload or {}).get("complete", True)]
    conflict = [o for o in rejected if (o.payload or {}).get("matches_project")]
    refs = tuple(o.ref for o in complete + accepted)
    if complete:
        return Judgment(item.key, SUPPORTED, refs, (), _watermark(observations))
    if conflict:
        return Judgment(
            item.key,
            CONTRADICTED,
            tuple(o.ref for o in conflict),
            ("matching_rejection",),
            _watermark(observations),
        )
    if partial:
        return Judgment(
            item.key,
            INSUFFICIENT,
            tuple(o.ref for o in partial),
            ("partial_receipt",),
            _watermark(observations),
        )
    return Judgment(
        item.key,
        INSUFFICIENT,
        tuple(o.ref for o in accepted),
        ("missing_matching_platform_receipt",),
        _watermark(observations),
    )


def _goal(item: Item, observations: list[Observation], pool=None) -> Judgment:
    project_observations = list(observations) if pool is None else list(pool)
    proven = [o for o in observations if o.kind == OBS_GOAL_PROVEN]
    if not proven:
        return Judgment(
            item.key,
            INSUFFICIENT,
            (),
            ("missing_goal_proof",),
            _watermark(observations),
        )
    latest = max(proven, key=lambda o: int(o.id or 0))
    payload = latest.payload or {}
    refs: list[str] = [latest.ref]
    gaps: set[str] = set()
    generation = payload.get("generation")
    evidence = payload.get("evidence") or []
    recorded = {
        (o.payload or {}).get("key"): o
        for o in project_observations
        if o.kind == OBS_EVIDENCE_RECORDED
    }
    for entry in evidence:
        key = (entry or {}).get("key") if isinstance(entry, dict) else None
        observation = recorded.get(key)
        if observation is None or not (observation.digest or (observation.payload or {}).get("digest")):
            gaps.add("missing_evidence_record")
            continue
        refs.append(observation.ref)
        if generation is not None and (observation.payload or {}).get("generation") not in (None, generation):
            gaps.add("generation_mismatch")
    findings = [f for f in (payload.get("findings") or []) if isinstance(f, dict)]
    if not findings:
        gaps.add("missing_finding")
    recorded_findings = {
        (o.payload or {}).get("key"): o
        for o in project_observations
        if o.kind == OBS_FINDING_RECORDED
    }
    rejected = [o for o in project_observations if o.kind == OBS_FINDING_REJECTED]
    contradicted = False
    for finding in findings:
        key = finding.get("key")
        state = finding.get("state")
        observation = recorded_findings.get(key)
        if observation is not None:
            refs.append(observation.ref)
            state = state or (observation.payload or {}).get("state")
        if generation is not None and finding.get("generation") not in (None, generation):
            gaps.add("generation_mismatch")
        if state != "confirmed":
            gaps.add("finding_not_confirmed")
        for observation in rejected:
            data = observation.payload or {}
            if data.get("key") != key:
                continue
            refs.append(observation.ref)
            if generation is not None and data.get("generation") not in (None, generation):
                gaps.add("generation_mismatch")
                continue
            contradicted = True
            gaps.add("finding_rejected")
    if contradicted:
        return Judgment(item.key, CONTRADICTED, tuple(refs), tuple(sorted(gaps)), _watermark(observations))
    if gaps:
        return Judgment(item.key, INSUFFICIENT, tuple(refs), tuple(sorted(gaps)), _watermark(observations))
    return Judgment(item.key, SUPPORTED, tuple(refs), (), _watermark(observations))


def _objective(item: Item, observations: list[Observation]) -> Judgment:
    verdicts = [o for o in observations if o.kind == OBS_OPERATOR_VERDICT]
    if not verdicts:
        return Judgment(
            item.key,
            INSUFFICIENT,
            (),
            ("missing_operator_verdict",),
            _watermark(observations),
        )
    latest = max(verdicts, key=lambda o: int(o.id or 0))
    out = SUPPORTED if (latest.payload or {}).get("accepted") else CONTRADICTED
    gaps = () if out == SUPPORTED else ("operator_rejected",)
    return Judgment(item.key, out, (latest.ref,), gaps, _watermark(observations))


_HANDLERS = {ITEM_FLAG: _flag, ITEM_GOAL: _goal, ITEM_OBJECTIVE: _objective}


def evaluate(
    contract: Contract | None, items: list[Item], observations: list[Observation]
) -> list[Judgment]:
    """Judge every item against the evidence that exists right now."""

    del contract
    by_item: dict[str, list[Observation]] = {}
    for observation in observations:
        if observation.item_key:
            by_item.setdefault(observation.item_key, []).append(observation)
    judgments: list[Judgment] = []
    for item in items:
        related = by_item.get(item.key, [])
        handler = _HANDLERS.get(item.kind)
        if handler is None:
            judgments.append(
                Judgment(
                    item.key,
                    INSUFFICIENT,
                    (),
                    ("unknown_item_kind",),
                    _watermark(related),
                )
            )
            continue
        judgment = (
            handler(item, related, observations)
            if handler is _goal
            else handler(item, related)
        )
        if not item.required and judgment.result != CONTRADICTED:
            judgment = Judgment(
                item.key,
                NOT_APPLICABLE,
                judgment.refs,
                judgment.gaps,
                judgment.watermark,
            )
        judgments.append(judgment)
    if not any(item.required for item in items):
        judgments.append(Judgment("required_items", INSUFFICIENT, (), ("no_required_items",), 0))
    return judgments


def aggregate(items: list[Item], judgments: list[Judgment]) -> str:
    """One verdict for the whole contract; a refutation outranks a gap."""

    by_key = {judgment.item_key: judgment for judgment in judgments}
    required = [item for item in items if item.required]
    if not required:
        return INSUFFICIENT
    seen = [by_key.get(item.key) for item in required]
    if any(judgment is not None and judgment.result == CONTRADICTED for judgment in seen):
        return CONTRADICTED
    if any(judgment is None or judgment.result != SUPPORTED for judgment in seen):
        return INSUFFICIENT
    return SUPPORTED


def supported_items(items: list[Item], judgments: list[Judgment]) -> list[str]:
    """Keys of required items backed by an explicit SUPPORTED judgment.

    A missing judgment is an open gap, never support: this helper and
    ``open_required_items`` must agree so the same item cannot be queued for
    work and reported as proven at the same time.
    """

    by_key = {judgment.item_key: judgment for judgment in judgments}
    supported: list[str] = []
    for item in items:
        judgment = by_key.get(item.key)
        if item.required and judgment is not None and judgment.result == SUPPORTED:
            supported.append(item.key)
    return supported


def open_required_items(items: list[Item], judgments: list[Judgment]) -> list[Item]:
    by_key = {judgment.item_key: judgment for judgment in judgments}
    open_items: list[Item] = []
    for item in items:
        judgment = by_key.get(item.key)
        if not item.required:
            continue
        if judgment is None or judgment.result != SUPPORTED:
            open_items.append(item)
    return open_items
