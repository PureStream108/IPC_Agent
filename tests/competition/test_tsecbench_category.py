"""TSecBench category comes from the platform category, never flag_count.

Regression for bctf-2026-09: a 3-flag web challenge was relabelled pentest
simply because flag_count>1, which sent it into pentest orchestration.  Also
covers the platform flag count injected into the member-facing goal.
"""

from __future__ import annotations

from backend.competition.services.runs import RunControlMixin
from backend.members.execution.context import goal_with_platform_flag_count
from backend.platform.mapping import FieldMapping
from backend.platform.tsecbench.adapter import TSECBenchAdapter


def _adapter(**mapping):
    field_mapping = FieldMapping(
        platform="tsecbench",
        list_url="https://tsecbench.example",
        category_field="category",
        **mapping,
    )
    return TSECBenchAdapter(None, field_mapping)


def _raw(**overrides):
    raw = {
        "unique_code": "bctf2026-09",
        "flag_count": 3,
        "category": "web",
        "description": "a web challenge with three flags",
    }
    raw.update(overrides)
    return raw


def test_multiflag_challenge_keeps_platform_category_instead_of_pentest():
    assert _adapter()._category(_raw()) == "web"


def test_category_map_override_still_wins_over_platform_category():
    adapter = _adapter(category_map={"bctf2026-09": "pentest"})
    assert adapter._category(_raw()) == "pentest"


def test_flag_count_does_not_imply_pentest_without_a_platform_category():
    assert _adapter()._category(_raw(category="", description="solve me")) == "misc"


def test_challenge_metadata_records_platform_flag_count():
    item = _adapter()._normalise(_raw())
    assert item.category == "web"
    metadata = RunControlMixin._challenge_metadata(item)
    assert metadata["category"] == "web"
    assert metadata["flag_count"] == 3


def test_challenge_metadata_omits_missing_flag_count():
    item = _adapter()._normalise(_raw(flag_count=0))
    assert "flag_count" not in RunControlMixin._challenge_metadata(item)


def test_goal_includes_platform_flag_count_when_present():
    assert goal_with_platform_flag_count("capture the flag", {"flag_count": 3}) == (
        "capture the flag (platform flag count: 3; submit all flags)"
    )


def test_goal_is_unchanged_without_platform_flag_count():
    assert goal_with_platform_flag_count("capture the flag", {}) == "capture the flag"
    assert goal_with_platform_flag_count("capture the flag", {"flag_count": 0}) == "capture the flag"
    assert goal_with_platform_flag_count("capture the flag", None) == "capture the flag"
