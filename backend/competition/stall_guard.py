"""Deterministic stall helpers."""
from __future__ import annotations

from collections.abc import Sequence

NO_PROGRESS_NUDGE = (
    "【无进展 · 催换方向】已连续 {idle} 个任务没有新增观测、完成工作或 flag。"
    "不要再把同一路径换个说法重跑：停下来回看已有证据，换一个假设/攻击面/验证通道，"
    "并给出与上一轮不同的可证伪下一步。若仍无进展，将按 graph_idle 判死。"
)


def is_empty_turn(
    *,
    status: str,
    steps: int,
    text: str,
    graph_actions: Sequence | None = None,
) -> bool:
    """An idle turn with no action and blank text.

    An idle reply carrying text is a legitimate conclude path, so only a
    truly blank reply counts as empty.
    """
    return (
        str(status or "") == "idle"
        and int(steps or 0) == 0
        and not (graph_actions or ())
        and not str(text or "").strip()
    )


def next_streak(previous: int, *, limit: int) -> tuple[int, bool]:
    """Increment one consecutive stall streak and report whether it reached the limit."""
    count = int(previous or 0) + 1
    reached = bool(int(limit or 0) > 0 and count >= int(limit))
    return count, reached


def no_progress_directions(idle_plans: int, recalled: Sequence[str] | None = None) -> list[str]:
    """One deterministic direction-change order plus any recalled methods."""
    text = NO_PROGRESS_NUDGE.format(idle=int(idle_plans or 0))
    directions = [text]
    for method in recalled or ():
        line = str(method or "").strip()
        if line and line not in directions:
            directions.append(line)
        if len(directions) >= 4:
            break
    return directions
