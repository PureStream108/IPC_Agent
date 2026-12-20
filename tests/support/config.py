from __future__ import annotations

import shutil
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parents[2] / "backend" / "config"

_COPIED_CONFIG_FILES = ("models.yaml", "limits.yaml")

_MOCK_CONFIG = """\
log_enabled: true
diamond:
  api_format: mock
  api_key: ''
  base_url: ''
  model: ''
members:
- name: aventurine
  api_format: mock
  api_key: ''
  base_url: ''
  model: ''
- name: pearl
  api_format: mock
  api_key: ''
  base_url: ''
  model: ''
- name: jade
  api_format: mock
  api_key: ''
  base_url: ''
  model: ''
- name: topaz
  api_format: mock
  api_key: ''
  base_url: ''
  model: ''
runtime:
  interval: 2
  intent_timeout: 30
  reason_timeout: 30
  max_members_per_challenge: 4
  sandbox_backend: local
  max_turns: 40
  member_settle_turns: 2
"""


def write_mock_config(config_dir: Path) -> Path:
    """Create a hermetic all-mock config directory for tests."""
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_text(_MOCK_CONFIG, encoding="utf-8")
    for name in _COPIED_CONFIG_FILES:
        shutil.copy(CONFIG_DIR / name, config_dir / name)
    return config_dir
