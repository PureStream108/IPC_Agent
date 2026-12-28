import pytest

from backend.ops import dispatch, tools
from backend.ops.dispatch import (
    DispatchError,
    build_preview,
    canonical_digest,
    classify_confirmation,
    dispatch_tool_definitions,
    execute_dispatch_tool,
    validate_items,
)

SESSION = "ops_0123456789abcdef"


def _item(**overrides):
    item = {"title": "Challenge A", "goal": "Solve the challenge"}
    item.update(overrides)
    return item


def test_dispatch_tool_is_exposed_with_strict_schema():
    definitions = tools.tool_definitions()
    names = [entry["name"] for entry in definitions]
    assert names.count("propose_project_dispatch") == 1
    entry = next(item for item in definitions if item["name"] == "propose_project_dispatch")
    parameters = entry["parameters"]
    assert parameters["required"] == ["items"]
    assert parameters["additionalProperties"] is False
    items = parameters["properties"]["items"]
    assert items["minItems"] == 1 and items["maxItems"] == dispatch.MAX_ITEMS
    schema = items["items"]
    assert schema["required"] == ["title", "goal"]
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]["category"]["enum"]) == set(dispatch.CATEGORIES)
    assert "skill_id" in schema["properties"] and "config" in schema["properties"]
    assert dispatch_tool_definitions() == [entry]


@pytest.mark.parametrize(
    "text",
    [
        "确认", "好的，确认开始", "可以，开始吧", "开始吧", "没问题", "没问题，开始", "同意，提交",
        "按这个来", "是的，开始", "好的", "继续", "批准", "yes, go ahead", "OK", "confirm please",
        "no problem", "no problem at all", "LGTM", "go ahead please", "confirmed, go ahead",
    ],
)
def test_confirmation_affirmatives(text):
    assert classify_confirmation(text) == "confirmed"


@pytest.mark.parametrize(
    "text",
    [
        "取消", "算了，取消吧", "先不要开始", "不要确认", "暂不确认", "先别开始", "不确认", "不行",
        "暂停", "驳回", "等一下", "再看看", "修改一下", "重新生成", "好的，但先不要开始", "可以，不过先暂停",
        "no", "No thanks", "don't", "not now", "cancel", "hold on", "stop", "change it", "not yet",
    ],
)
def test_confirmation_rejections(text):
    assert classify_confirmation(text) == "rejected"


@pytest.mark.parametrize(
    "text",
    [
        "", "   ", None, 123, "确认吗？", "可以吗", "能开始吗", "确认一下", "是否开始", "帮我看看这个项目",
        "今天天气不错", "好的，帮我查一下队列", "确认后再说", "ok?", "approve the dispatch",
        "确认" + "啊" * 210, "嗯？好的",
    ],
)
def test_non_confirmations(text):
    assert classify_confirmation(text) == "not_confirmation"


def test_validation_defaults_and_key_aliases():
    items = validate_items([_item()], session_id=SESSION)
    assert items == [{
        "item_key": "item-1",
        "title": "Challenge A",
        "goal": "Solve the challenge",
        "category": "misc",
        "platform": None,
        "external_id": None,
        "origin": f"Dispatched from Ops session {SESSION}: Challenge A",
        "priority": 0,
        "tags": [],
        "skill": None,
        "config": {},
    }]
    explicit = validate_items([_item(item_key="alpha", origin="Local lab")], session_id=SESSION)
    assert explicit[0]["item_key"] == "alpha"
    assert explicit[0]["origin"] == "Local lab"
    alias = validate_items([_item(temp_id="temp-1")], session_id=SESSION)
    assert alias[0]["item_key"] == "temp-1"
    without_session = validate_items([_item()])
    assert without_session[0]["origin"] == "Dispatched from Ops: Challenge A"


@pytest.mark.parametrize(
    "items, message",
    [
        ([], "between 1 and"),
        (None, "items must be a list"),
        (["text"], "must be an object"),
        ([_item(item_key="a"), _item(item_key="a")], "duplicate item_key"),
        ([_item(item_key="A"), _item(item_key="a")], "duplicate item_key"),
        ([_item(extra=1)], "unexpected field"),
        ([_item(item_key="a", temp_id="b")], "must match"),
        ([_item(item_key="bad key")], "invalid item_key"),
        ([_item(title="")], "title"),
        ([_item(title="line1\nline2")], "title"),
        ([_item(goal="   ")], "goal"),
        ([_item(category="unknown")], "category"),
        ([_item(platform="GZCTF")], "platform"),
        ([_item(priority=101)], "priority"),
        ([_item(priority=-101)], "priority"),
        ([_item(priority="5")], "priority"),
        ([_item(config=[])], "config"),
        ([_item(config={"blob": "x" * 17000})], "config is too large"),
        ([_item(skill_id="A")], "skill_id"),
    ],
)
def test_validation_rejections(items, message):
    with pytest.raises(DispatchError) as caught:
        validate_items(items, session_id=SESSION, resolve_skill=lambda sid: {"id": sid, "name": "Demo"})
    assert message in str(caught.value)


def test_validation_requires_resolvable_skill():
    with pytest.raises(DispatchError) as caught:
        validate_items([_item(skill_id="demo")], session_id=SESSION)
    assert "resolution is unavailable" in str(caught.value)
    with pytest.raises(DispatchError) as caught:
        validate_items([_item(skill_id="demo")], session_id=SESSION, resolve_skill=lambda sid: (_ for _ in ()).throw(ValueError("nope")))
    assert "unknown platform skill" in str(caught.value)
    with pytest.raises(DispatchError) as caught:
        validate_items([_item(skill_id="demo")], session_id=SESSION, resolve_skill=lambda sid: {"id": "other", "name": "Demo"})
    assert "unknown platform skill" in str(caught.value)


def test_skill_and_config_are_captured():
    calls = []

    def resolver(skill_id):
        calls.append(skill_id)
        return {"id": skill_id, "name": "Demo", "description": "Guide", "content": "steps"}

    items = validate_items(
        [_item(skill_id="demo", config={"target": "https://example.test", "count": 2}, tags=["Web", "web"], priority=7, platform="gzctf", category="web", external_id="C-1")],
        session_id=SESSION,
        resolve_skill=resolver,
    )
    assert calls == ["demo"]
    got = items[0]
    assert got["skill"] == {"id": "demo", "name": "Demo", "description": "Guide"}
    assert got["config"] == {"target": "https://example.test", "count": 2}
    assert got["priority"] == 7 and got["platform"] == "gzctf" and got["category"] == "web"
    assert got["external_id"] == "C-1" and got["tags"] == ["Web"]
    too_many = [_item(item_key=f"k{index}") for index in range(dispatch.MAX_ITEMS + 1)]
    with pytest.raises(DispatchError):
        validate_items(too_many)


def test_preview_digest_is_deterministic_and_covers_content():
    items = validate_items([
        _item(title="Low", item_key="low", priority=0),
        _item(title="High", item_key="high", priority=10),
        _item(title="Mid", item_key="mid", priority=5),
    ], session_id=SESSION)
    preview, digest = build_preview(items)
    assert preview["queue_order"] == ["high", "mid", "low"]
    assert preview["mode"] == "queue" and preview["schema_version"] == 1
    assert [entry["item_key"] for entry in preview["items"]] == ["low", "high", "mid"]
    again, second = build_preview(items)
    assert again == preview and second == digest
    changed = validate_items([
        _item(title="Low", item_key="low", priority=0),
        _item(title="High", item_key="high", priority=11),
        _item(title="Mid", item_key="mid", priority=5),
    ], session_id=SESSION)
    _, changed_digest = build_preview(changed)
    assert changed_digest != digest
    draft, draft_digest = build_preview(items, mode="draft")
    assert draft["mode"] == "draft" and draft_digest != digest
    with pytest.raises(DispatchError):
        build_preview(items, mode="run")
    assert canonical_digest({"b": 1, "a": 2}) == canonical_digest({"a": 2, "b": 1})
    assert canonical_digest({"a": 1}) != canonical_digest({"a": 2})


def test_message_id_parsing():
    assert dispatch._as_message_id(5) == 5
    assert dispatch._as_message_id("12") == 12
    for value in (None, True, False, 0, -1, 1.5, "0", "x", "", []):
        assert dispatch._as_message_id(value) is None


def test_execute_dispatch_tool_guards_arguments_before_storage():
    assert execute_dispatch_tool("unknown_tool", {}, state=None) is None
    with pytest.raises(DispatchError):
        execute_dispatch_tool("propose_project_dispatch", {"items": [], "extra": 1}, state=None, session_id=SESSION)
    with pytest.raises(DispatchError):
        execute_dispatch_tool("propose_project_dispatch", [], state=None, session_id=SESSION)
    with pytest.raises(DispatchError):
        execute_dispatch_tool("propose_project_dispatch", {}, state=None, session_id=SESSION)
    with pytest.raises(DispatchError):
        execute_dispatch_tool("propose_project_dispatch", {"items": []}, state=None, session_id="bad")
    with pytest.raises(DispatchError):
        execute_dispatch_tool("propose_project_dispatch", {"items": [], "refresh": "yes"}, state=None, session_id=SESSION)
    with pytest.raises(DispatchError):
        execute_dispatch_tool("propose_project_dispatch", {"items": []}, state=None, session_id=SESSION)
    with pytest.raises(DispatchError):
        execute_dispatch_tool("propose_project_dispatch", {"items": [_item()], "mode": "run"}, state=None, session_id=SESSION)


def test_dispatch_ids_and_session_validation():
    service = dispatch.DispatchService(state=None)
    with pytest.raises(DispatchError):
        service.propose("bad", "", [_item()])
    with pytest.raises(DispatchError):
        service.get("dsp_short")
    assert dispatch.prepare_confirmation(None, "你好", SESSION)["decision"] == "not_confirmation"
