from __future__ import annotations

import os

START_MODE_ENV = "START_MODE"
DEFAULT_START_MODE = "pentest"
WORKSPACE_MODES: tuple[str, ...] = ("ctf", "pentest")


def normalize_start_mode(value: str | None = None) -> str:
    """Return the canonical deployment mode; an unset value means Pentest."""
    raw = os.environ.get(START_MODE_ENV, "") if value is None else value
    mode = (raw or "").strip().lower()
    if not mode:
        return DEFAULT_START_MODE
    if mode not in ("all", *WORKSPACE_MODES):
        raise ValueError(f"START_MODE must be ALL, CTF, or Pentest (got {raw!r})")
    return mode


def current_start_mode() -> str:
    return normalize_start_mode()


def workspace_modes(mode: str | None = None) -> tuple[str, ...]:
    selected = current_start_mode() if mode is None else normalize_start_mode(mode)
    return WORKSPACE_MODES if selected == "all" else (selected,)
