import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.api.config import (
    ConfigUpdate,
    LLMUpdate,
    RuntimeUpdate,
    get_config,
    health_check,
    update_config,
)
from backend.core.config import (
    MEMBER_NAMES,
    AppConfig,
    LLMConfig,
    MemberConfig,
    load_config,
    save_config,
)


def _fake_state(config: AppConfig) -> SimpleNamespace:
    state = SimpleNamespace(config=config, config_lock=threading.RLock())
    state.save_config = lambda candidate: setattr(state, "config", candidate)
    return state


def test_conflicting_legacy_endpoints_require_explicit_selection(tmp_path):
    config = AppConfig(diamond=LLMConfig(api_format="mock"), members=[
        MemberConfig(name="aventurine", api_format="mock", model="one"),
        MemberConfig(name="pearl", api_format="mock", model="two"),
    ])
    assert config.member_config_conflict
    assert config.available_members() == []
    save_config(config, tmp_path)
    config = load_config(tmp_path)
    assert config.member_config_conflict
    state = _fake_state(config)
    update_config(ConfigUpdate(use_legacy_member="pearl"), state)
    assert not state.config.member_config_conflict
    assert [m.name for m in state.config.members] == list(MEMBER_NAMES)
    assert {m.model for m in state.config.members} == {"two"}


def test_update_all_member_fields_once_and_preserve_key():
    state = _fake_state(
        AppConfig(member=LLMConfig(api_key="secret", base_url="https://api.example"))
    )
    view = update_config(ConfigUpdate(member=LLMUpdate(model="new", reasoning_effort="max")), state)
    assert all(m.api_key == "secret" and m.model == "new" and m.reasoning_effort == "max" for m in state.config.members)
    assert "secret" not in str(view)
    with pytest.raises(HTTPException):
        update_config(ConfigUpdate(members={"amber": LLMUpdate(model="other")}), state)
    assert state.config.member.model == "new"


def test_legacy_removed_field_is_consumed_only_on_load(tmp_path):
    (tmp_path / "config.yaml").write_text("runtime:\n  zap_enabled: true\n", encoding="utf-8")
    config = load_config(tmp_path)
    save_config(config, tmp_path)
    assert "zap_enabled" not in (tmp_path / "config.yaml").read_text(encoding="utf-8")


def test_new_reasoning_api_disallows_removed_values():
    for value in ("auto", "none", "minimal"):
        with pytest.raises(ValueError):
            LLMUpdate(reasoning_effort=value)


def test_removed_browser_runtime_update_is_rejected():
    with pytest.raises(ValueError):
        RuntimeUpdate(browser_allowed_origins=["https://legacy.test"])
    with pytest.raises(ValueError):
        ConfigUpdate(runtime={"browser_response_preview_bytes": 8192})


def test_removed_runtime_setting_is_rejected_by_new_api():
    with pytest.raises(ValueError):
        ConfigUpdate(runtime={"zap_enabled": True})
    with pytest.raises(ValueError):
        ConfigUpdate(zap_enabled=True)


PRIMARY = {
    "api_format": "openai",
    "api_key": "primary-key",
    "base_url": "https://primary.example/v1",
    "model": "deepseek-v4.1-flash",
    "reasoning_effort": "max",
}
BACKUP = {
    "api_format": "openai",
    "api_key": "backup-key",
    "base_url": "https://backup.example/v1",
    "model": "deepseek-v4.1-flash",
    "reasoning_effort": "max",
}


def _state() -> SimpleNamespace:
    config = AppConfig(diamond=LLMConfig(api_format="mock"), member=LLMConfig(**PRIMARY))
    return _fake_state(config)


def test_view_reports_a_null_backup_and_all_primary_slots():
    view = get_config(state=_state())
    assert view["member_backup"] is None
    assert view["member_key_slots"] == {name: "primary" for name in MEMBER_NAMES}
    assert "primary-key" not in str(view)


def test_update_sets_the_backup_and_returns_a_redacted_view():
    state = _state()
    view = update_config(ConfigUpdate(member_backup=LLMUpdate(**BACKUP)), state)
    assert view["member_backup"]["api_key_set"] is True
    assert view["member_backup"]["configured"] is True
    assert view["member_backup"]["api_key_preview"] == "bac***"
    assert "backup-key" not in str(view)
    assert view["member_key_slots"]["amber"] == "primary"
    assert view["member_key_slots"]["agate"] == "backup"
    assert sum(slot == "backup" for slot in view["member_key_slots"].values()) == 5
    assert [member.api_key for member in state.config.members][0::2] == ["primary-key"] * 5
    assert [member.api_key for member in state.config.members][1::2] == ["backup-key"] * 5


def test_update_clear_drops_the_backup_and_restores_ten_primary_seats():
    state = _state()
    update_config(ConfigUpdate(member_backup=LLMUpdate(**BACKUP)), state)
    assert state.config.member_backup is not None

    view = update_config(ConfigUpdate(clear_member_backup=True), state)

    assert state.config.member_backup is None
    assert view["member_backup"] is None
    assert set(view["member_key_slots"].values()) == {"primary"}
    assert {member.api_key for member in state.config.members} == {"primary-key"}


def test_update_rejects_setting_and_clearing_the_backup_together():
    state = _state()
    with pytest.raises(HTTPException) as excinfo:
        update_config(
            ConfigUpdate(member_backup=LLMUpdate(**BACKUP), clear_member_backup=True),
            state,
        )
    assert excinfo.value.status_code == 400
    assert state.config.member_backup is None


def test_update_rejects_an_unknown_backup_format():
    with pytest.raises(ValueError):
        ConfigUpdate(member_backup={"api_format": "claudecode"})


def test_health_reports_a_skipped_backup_slot():
    state = _fake_state(
        AppConfig(diamond=LLMConfig(api_format="mock"), member=LLMConfig(api_format="mock"))
    )
    result = health_check(state=state)["results"]
    assert result["member_backup"]["skipped"] is True