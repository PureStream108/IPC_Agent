"""Dispatch profile chosen by the app's START_MODE."""

from __future__ import annotations

from typing import Any

from backend.core.start_mode import current_start_mode

CTF_DISPATCH = "ctf"
PENTEST_DISPATCH = "pentest"


def dispatch_mode_for_start(mode: str | None = None) -> str:
    """Map the deployment START_MODE to a challenge dispatch profile.

    Pentest-started deployments dispatch TSecBench challenges through the
    Pentest pipeline (goal, evidence and review); CTF (and ALL, which keeps
    the historical mixed behaviour) keep the CompetitionRun seat defaults.
    """
    selected = (mode if mode is not None else current_start_mode()).strip().lower()
    return PENTEST_DISPATCH if selected == "pentest" else CTF_DISPATCH


def run_dispatch_mode(run: dict[str, Any] | None) -> str:
    """Read the dispatch profile recorded on a competition run snapshot."""
    snapshot = (run or {}).get("config_snapshot") or {}
    raw = str(snapshot.get("dispatch_mode") or CTF_DISPATCH).strip().lower()
    return PENTEST_DISPATCH if raw == PENTEST_DISPATCH else CTF_DISPATCH
