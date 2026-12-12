"""Unit tests for Diamond's LLM planning round (planner + goals merged)."""

from __future__ import annotations

import json
from types import SimpleNamespace

from backend.core.config import LLMConfig
from backend.core.diamond import Diamond
from backend.core.diamond_planner import (
    ACTION_KINDS,
    MAX_PLAN_ACTIONS,
    DiamondPlanner,
    parse_plan,
    render_snapshot,
)


class FakeAdapter:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def chat(self, messages, system_prompt=None, temperature=None, max_tokens=None):
        self.calls.append({"messages": messages, "system": system_prompt, "max_tokens": max_tokens})
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _config():
    return SimpleNamespace(
        diamond=LLMConfig(api_format="mock"),
        runtime=SimpleNamespace(max_output_tokens=2048),
    )


def test_parse_plan_accepts_fenced_json_with_prose():
    raw = 'Here is the plan:\n' + chr(96) * 3 + 'json\n{"reason":"r","actions":[{"kind":"add_goal","description":"拿到后台"}]}\n' + chr(96) * 3 + '\nDone.'
    result = parse_plan(raw)
    assert result.ok and result.reason == "r"
    assert result.actions == [{"kind": "add_goal", "description": "拿到后台"}]


def test_parse_plan_drops_unknown_and_noop_kinds():
    raw = json.dumps(
        {
            "actions": [
                {"kind": "noop"},
                {"kind": "exploit_everything"},
                {"kind": "dispatch_member", "member": "jade"},
            ]
        }
    )
    assert parse_plan(raw).actions == [{"kind": "dispatch_member", "member": "jade"}]


def test_parse_plan_caps_action_count():
    raw = json.dumps(
        {"actions": [{"kind": "add_goal", "description": f"g{i}"} for i in range(MAX_PLAN_ACTIONS + 5)]}
    )
    assert len(parse_plan(raw).actions) == MAX_PLAN_ACTIONS


def test_parse_plan_reports_errors_without_raising():
    assert parse_plan("").error == "empty-response"
    assert parse_plan("no json here").error == "no-json-object"
    assert parse_plan("{broken").error == "no-json-object"
    assert parse_plan('{"a": }').error.startswith("bad-json")
    assert set(parse_plan('{"a": }').actions) == set()


def test_render_snapshot_is_deterministic():
    snapshot = {"project": {"id": "p1"}, "goals": [{"id": "g1", "text": "目标"}]}
    reordered = {"goals": [{"text": "目标", "id": "g1"}], "project": {"id": "p1"}}
    assert render_snapshot(snapshot) == render_snapshot(reordered)
    assert "目标" in render_snapshot(snapshot)


def test_planner_uses_the_injected_adapter_and_bounds_tokens():
    adapter = FakeAdapter(json.dumps({"reason": "ok", "actions": [{"kind": "add_intent", "direction": "试上传"}]}))
    planner = DiamondPlanner(_config, adapter=adapter)
    assert planner.available()
    result = planner.plan({"project": {"id": "p1"}})
    assert result.ok and result.actions[0]["direction"] == "试上传"
    assert adapter.calls and adapter.calls[0]["max_tokens"] == 2048
    assert "You are Diamond" in adapter.calls[0]["system"]


def test_planner_surfaces_the_model_failure_as_data():
    planner = DiamondPlanner(_config, adapter=FakeAdapter(RuntimeError("401 unauthorized")))
    result = planner.plan({"project": {"id": "p1"}})
    assert not result.ok and "401" in result.error and result.actions == []


def test_planner_reports_unconfigured_config():
    config = SimpleNamespace(diamond=LLMConfig(), runtime=SimpleNamespace(max_output_tokens=1))
    planner = DiamondPlanner(config)
    assert not planner.available()
    assert planner.plan({}).error == "planner-unconfigured"


def _diamond_with_plan(plan):
    diamond = Diamond(SimpleNamespace(), _config(), SimpleNamespace(project=lambda *a, **k: None))
    diamond.planner._adapter = FakeAdapter(json.dumps(plan))
    return diamond


def test_diamond_converts_plan_kinds_into_pentest_actions():
    diamond = _diamond_with_plan(
        {
            "reason": "登记目标并派发",
            "actions": [
                {"kind": "add_goal", "description": "证明越权读取"},
                {"kind": "plan_work", "goal_id": "goal:1", "description": "枚举接口", "deliverable": "接口清单"},
                {"kind": "dispatch_member", "member": "aventurine"},
                {"kind": "stop_member", "member": "pearl"},
            ],
        }
    )
    result = diamond.plan_pentest_round({"project": {"id": "p1"}})
    assert result.ok
    assert [action.kind for action in result.actions] == ["add_goal", "plan_work", "dispatch", "stop"]
    assert all(action.project_id == "p1" for action in result.actions)
    assert result.actions[2].member == "aventurine"
    assert result.actions[2].payload == {"member": "aventurine"}
    assert result.actions[3].member == "pearl"


def test_diamond_returns_the_error_round_unchanged():
    diamond = _diamond_with_plan({})
    diamond.planner._adapter = FakeAdapter("not json")
    result = diamond.plan_pentest_round({"project": {"id": "p1"}})
    assert not result.ok and result.actions == []


def test_assign_initial_is_gone():
    """C3: the code-level bootstrap hand-off was removed, not renamed at the call site."""

    assert not hasattr(Diamond, "assign_initial")


def test_parse_plan_kind_vocabulary_matches_the_prompt():
    assert ACTION_KINDS == {"add_goal", "plan_work", "add_intent", "dispatch_member", "stop_member", "noop"}
