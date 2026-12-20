"""Stall guard: empty turns, hang streaks and direction nudges."""
from __future__ import annotations

from types import SimpleNamespace

from backend.agent.watchdog import Verdict
from backend.competition.plans import progress_metadata
from backend.competition.service import CompetitionService
from backend.competition.stall_guard import (
    is_empty_turn,
    next_streak,
    no_progress_directions,
)


def test_is_empty_turn_requires_idle_without_action_and_blank_text():
    assert is_empty_turn(status="idle", steps=0, text="  ", graph_actions=[])
    assert is_empty_turn(status="idle", steps=0, text="")
    # Localization: an idle reply carrying text is the legitimate conclude path.
    assert not is_empty_turn(status="idle", steps=0, text="done")
    assert not is_empty_turn(status="idle", steps=1, text="")
    assert not is_empty_turn(status="idle", steps=0, text="", graph_actions=["fact"])
    assert not is_empty_turn(status="completed", steps=0, text="")


def test_next_streak_stops_at_the_configured_limit():
    assert next_streak(0, limit=5) == (1, False)
    assert next_streak(4, limit=5) == (5, True)
    assert next_streak(1, limit=0) == (2, False)


def test_no_progress_directions_keep_the_nudge_first_and_cap_recall():
    directions = no_progress_directions(3, ["method a", "method a", "method b", "c", "d"])
    assert "催换方向" in directions[0] and "graph_idle" in directions[0]
    assert directions[1:] == ["method a", "method b", "c"]
    assert len(directions) == 4


def test_watchdog_second_cancel_escalates_to_rotation(monkeypatch):
    import backend.agent.watchdog as wd

    row = {
        "session_id": "s1", "assignment_id": "a1", "challenge_id": "c1",
        "member": "amber", "role": "primary", "quiet_seconds": 1000,
    }
    events: list[tuple[str, dict]] = []
    rotations: list[tuple[str, str, str]] = []
    canceled: list[str] = []
    streak = {"value": 0}

    class Store:
        def run_session_health(self, _run_id):
            return [row]

        def append_run_event(self, _run_id, kind, payload):
            events.append((kind, payload))

    service = object.__new__(CompetitionService)
    service.store = Store()
    service.state = SimpleNamespace(
        config=SimpleNamespace(runtime=SimpleNamespace(hang_streak_limit=2)),
    )
    service._watchdog_actions = set()
    service._bump_hang_streak = lambda _run, _row: (
        streak.update(value=streak["value"] + 1) or streak["value"]
    )
    service._clear_hang_streak = lambda _cid: streak.update(value=0)
    service._cancel_stalled_member = lambda _run, _row: canceled.append(_row["assignment_id"])
    service._handoff_stalled_seat = lambda _run, _row: None

    def rotate(run_id, challenge_id, assignment_id, *, reason=""):
        rotations.append((challenge_id, assignment_id, reason))
        return True

    service.rotate_stalled_seat = rotate
    monkeypatch.setattr(wd, "diagnosis", lambda row: {"session_id": row["session_id"]})
    monkeypatch.setattr(wd, "classify", lambda row: Verdict("s1", "cancel", 1000, "no progress"))

    service._run_session_watchdog({"id": "run-1"})
    assert canceled == ["a1"] and rotations == [] and streak["value"] == 1

    monkeypatch.setattr(wd, "classify", lambda row: Verdict("s1", "ok", 1, "progressing"))
    service._run_session_watchdog({"id": "run-1"})
    assert not service._watchdog_actions

    monkeypatch.setattr(wd, "classify", lambda row: Verdict("s1", "cancel", 1000, "no progress"))
    service._run_session_watchdog({"id": "run-1"})
    assert canceled == ["a1"]
    assert rotations == [("c1", "a1", "hang_streak")]
    assert "session.hang_streak_limit" in [kind for kind, _ in events]
    assert streak["value"] == 0


def test_progress_metadata_resets_hang_and_nudge_flag_when_signal_grows():
    meta = {
        "progress_sig": {"observations": 2, "work": 1, "flags": 0},
        "idle_plans": 4,
        "hang_streak": 2,
        "no_progress_nudged": True,
    }
    out = progress_metadata(
        meta,
        {"observations": 3, "work": 1, "flags": 0},
        now="2026-12-17T00:00:00+00:00",
        task_id="task-next",
    )
    assert out["idle_plans"] == 0
    assert out["hang_streak"] == 0
    assert out["no_progress_nudged"] is False
