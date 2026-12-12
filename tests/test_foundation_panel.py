"""The contract / acceptance panel only renders once the backend sends a foundation contract."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_foundation_panel_renders_only_with_a_contract():
    result = subprocess.run(
        ["node", str(REPO_ROOT / "tests/js/foundation_panel_checks.mjs"), str(REPO_ROOT)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert result.stdout.strip().endswith("foundation panel checks passed")
