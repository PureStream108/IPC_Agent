from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.ops import management


def test_management_tool_definitions_are_strict_and_omitted_legacy_tools():
    definitions = management.management_tool_definitions()
    names = {entry["name"] for entry in definitions}
    required = {
        "project_create", "project_list", "project_get", "project_set_tags", "project_set_priority",
        "project_enqueue", "project_requeue", "project_pause", "project_resume", "project_stop",
        "project_queue", "project_members", "project_logs", "project_artifacts",
        "settings_get", "settings_update", "ops_workspace",
    }
    assert required <= names
    assert "adapter_preview" not in names
    assert "personal_skills" not in names
    for entry in definitions:
        assert entry["parameters"]["type"] == "object"
        assert entry["parameters"].get("additionalProperties") is False
    create = next(entry for entry in definitions if entry["name"] == "project_create")
    assert set(create["parameters"]["required"]) == {"title", "origin", "goal"}


def test_management_has_no_legacy_platform_preview_layer():
    source = Path(management.__file__).read_text(encoding="utf-8")
    assert "adapter_preview" not in source
    assert "platform.presets" not in source
    assert "personal_skills" not in source
    assert "_platform_manifests" not in source
    assert not hasattr(management, "adapter_preview")
    assert not hasattr(management, "personal_skills")


def test_management_dispatch_returns_none_for_unknown_or_removed_tools():
    assert management.execute_management_tool("missing_tool", {}, state=None) is None
    assert management.execute_management_tool("adapter_preview", {}, state=None) is None
    assert management.execute_management_tool("personal_skills", {}, state=None) is None
    with pytest.raises(management.ManagementError):
        management.execute_management_tool("project_get", [], state=None)
    with pytest.raises(management.ManagementError):
        management.execute_management_tool("project_create", {"title": "x"}, state=None)
    with pytest.raises(management.ManagementError):
        management.execute_management_tool("missing_tool", [], state=None)


def test_ops_workspace_requires_owner_and_valid_session():
    with pytest.raises(management.ManagementError) as caught:
        management.ops_workspace(SimpleNamespace(), {}, session_id="ops_0123456789abcdef", owner="")
    assert caught.value.status_code == 400
    with pytest.raises(management.ManagementError) as caught:
        management.ops_workspace(SimpleNamespace(), {}, session_id="bad", owner="someone")
    assert "invalid workspace session_id" in str(caught.value)


def test_management_argument_helpers():
    assert management._require_text("  hi  ", "title", max_length=10) == "hi"
    with pytest.raises(management.ManagementError):
        management._require_text("a\nb", "title", max_length=10, single_line=True)
    with pytest.raises(management.ManagementError):
        management._require_text("", "title", max_length=10)
    with pytest.raises(management.ManagementError):
        management._require_int(True, "limit", minimum=1)
    with pytest.raises(management.ManagementError):
        management._require_int(11, "limit", minimum=1, maximum=10)
    assert management._tags(["Web", "web", " pwn "], field="tags") == ["Web", "pwn"]
    for bad in ("x", [""], ["x" * 41], [1], ["x"] * 25):
        with pytest.raises(management.ManagementError):
            management._tags(bad, field="tags")
    assert management._accept({"a": 1}, allowed=("a",)) == {"a": 1}
    with pytest.raises(management.ManagementError):
        management._accept({"a": 1, "b": 2}, allowed=("a",))
    with pytest.raises(management.ManagementError):
        management._accept({}, allowed=("a",), required=("a",))
