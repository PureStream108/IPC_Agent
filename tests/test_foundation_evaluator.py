from __future__ import annotations

from backend.foundation.evaluator import aggregate, evaluate, open_required_items
from backend.foundation.models import (
    CONTRADICTED,
    INSUFFICIENT,
    NOT_APPLICABLE,
    SUPPORTED,
    Contract,
    Item,
    Observation,
)


def contract() -> Contract:
    return Contract(project_id="p", version=1, objective="solve", policy="verified_flag")


def item(key="flag", kind="flag", required=True, criteria=None) -> Item:
    return Item(project_id="p", contract_version=1, key=key, kind=kind, required=required, criteria=criteria or {})


def obs(oid, kind, *, item_key="flag", payload=None, digest=None, source_ref="ref") -> Observation:
    return Observation(
        id=oid,
        project_id="p",
        kind=kind,
        source_kind="member",
        source_ref=source_ref,
        item_key=item_key,
        payload=payload or {},
        digest=digest,
    )


def judge(items, observations):
    return {j.item_key: j for j in evaluate(contract(), items, observations)}


def test_flag_local_requires_a_recorded_confirmation():
    out = judge([item()], [])
    assert out["flag"].result == INSUFFICIENT
    assert "missing_local_confirmation" in out["flag"].gaps


def test_flag_local_is_supported_by_acceptance():
    out = judge([item()], [obs(1, "flag_accepted")])
    assert out["flag"].result == SUPPORTED
    assert out["flag"].refs == ("flag_accepted/1",)


def test_rejected_candidate_is_a_gap_not_a_refutation():
    out = judge([item()], [obs(1, "flag_rejected", payload={"matches_project": False})])
    assert out["flag"].result == INSUFFICIENT
    assert "rejected_candidates_only" in out["flag"].gaps


def test_platform_flag_needs_a_complete_receipt():
    items = [item(criteria={"mode": "platform"})]
    out = judge(items, [obs(1, "platform_receipt", payload={"status": "correct", "complete": True})])
    assert out["flag"].result == SUPPORTED

    out = judge(items, [obs(1, "platform_receipt", payload={"status": "correct", "complete": False})])
    assert out["flag"].result == INSUFFICIENT
    assert "partial_receipt" in out["flag"].gaps

    out = judge(items, [])
    assert out["flag"].result == INSUFFICIENT
    assert "missing_matching_platform_receipt" in out["flag"].gaps


def test_matching_rejection_is_a_refutation():
    items = [item(criteria={"mode": "platform"})]
    out = judge(items, [obs(1, "flag_rejected", payload={"matches_project": True})])
    assert out["flag"].result == CONTRADICTED
    assert "matching_rejection" in out["flag"].gaps

    out = judge(
        items,
        [
            obs(1, "platform_receipt", payload={"status": "correct", "complete": True}),
            obs(2, "flag_rejected", payload={"matches_project": True}),
        ],
    )
    assert out["flag"].result == SUPPORTED


def _proven(**payload):
    base = {
        "evidence": [{"key": "ev1"}],
        "findings": [{"key": "f1", "state": "confirmed", "generation": 3}],
        "generation": 3,
    }
    base.update(payload)
    return obs(9, "goal_proven", item_key="goal:abc", payload=base)


def _goal_evidence():
    return [
        obs(1, "evidence_recorded", item_key="goal:abc", payload={"key": "ev1", "generation": 3}, digest="d" * 64),
        obs(2, "finding_recorded", item_key="goal:abc", payload={"key": "f1", "state": "confirmed", "generation": 3}),
    ]


def test_goal_is_supported_by_proof_with_located_evidence():
    items = [item("goal:abc", "goal")]
    out = judge(items, [*_goal_evidence(), _proven()])
    assert out["goal:abc"].result == SUPPORTED


def test_goal_without_proof_is_insufficient():
    items = [item("goal:abc", "goal")]
    out = judge(items, _goal_evidence())
    assert out["goal:abc"].result == INSUFFICIENT
    assert "missing_goal_proof" in out["goal:abc"].gaps


def test_goal_with_unrecorded_evidence_is_insufficient():
    items = [item("goal:abc", "goal")]
    out = judge(items, [_proven()])
    assert out["goal:abc"].result == INSUFFICIENT
    assert "missing_evidence_record" in out["goal:abc"].gaps


def test_rejected_finding_refutes_the_goal():
    items = [item("goal:abc", "goal")]
    out = judge(
        items,
        [*_goal_evidence(), _proven(), obs(10, "finding_rejected", item_key="goal:abc", payload={"key": "f1", "generation": 3})],
    )
    assert out["goal:abc"].result == CONTRADICTED
    assert "finding_rejected" in out["goal:abc"].gaps


def test_rejection_from_another_generation_does_not_refute():
    items = [item("goal:abc", "goal")]
    out = judge(
        items,
        [*_goal_evidence(), _proven(), obs(10, "finding_rejected", item_key="goal:abc", payload={"key": "f1", "generation": 2})],
    )
    assert out["goal:abc"].result == INSUFFICIENT
    assert "generation_mismatch" in out["goal:abc"].gaps


def test_objective_item_needs_an_operator_verdict():
    items = [item("objective", "objective")]
    out = judge(items, [])
    assert out["objective"].result == INSUFFICIENT
    assert out["objective"].gaps == ("missing_operator_verdict",)

    out = judge(items, [obs(1, "operator_verdict", item_key="objective", payload={"accepted": True})])
    assert out["objective"].result == SUPPORTED

    out = judge(items, [obs(1, "operator_verdict", item_key="objective", payload={"accepted": False})])
    assert out["objective"].result == CONTRADICTED


def test_optional_item_is_not_applicable_but_never_hides_a_refutation():
    items = [item("goal:abc", "goal", required=False)]
    out = judge(items, [])
    assert out["goal:abc"].result == NOT_APPLICABLE


def test_aggregate_refutation_outranks_missing_evidence():
    items = [item("a"), item("b")]
    judgments = evaluate(
        contract(),
        items,
        [
            obs(1, "flag_accepted", item_key="a"),
            obs(2, "flag_rejected", item_key="b", payload={"matches_project": True}),
            obs(3, "platform_receipt", item_key="b", payload={"status": "wrong"}),
        ],
    )
    by_key = {j.item_key: j for j in judgments}
    assert by_key["b"].result in (INSUFFICIENT, CONTRADICTED)
    decided = [
        j for j in judgments if j.item_key == "a"
    ]
    assert decided[0].result == SUPPORTED
    assert aggregate(items, judgments) in (CONTRADICTED, INSUFFICIENT)


def test_aggregate_supported_only_when_every_required_item_is_supported():
    items = [item("a")]
    supported = [obs(1, "flag_accepted", item_key="a")]
    judgments = evaluate(contract(), items, supported)
    assert aggregate(items, judgments) == SUPPORTED
    judgments = evaluate(contract(), items, [])
    assert aggregate(items, judgments) == INSUFFICIENT
    assert open_required_items(items, judgments) == items


def test_aggregate_without_required_items_is_insufficient():
    items = [item("a", required=False)]
    judgments = evaluate(contract(), items, [])
    assert aggregate(items, judgments) == INSUFFICIENT
