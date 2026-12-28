from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from backend.core.orchestration.members import MemberCoordinationMixin


class _FakeMember:
    def __init__(self, name: str, *, fail: bool = False) -> None:
        self.name = name
        self._fail = fail
        self.deps = SimpleNamespace(competition_assignment=None)
        self.stopped = False

    async def solve_async(self, *args, **kwargs):
        if self._fail:
            raise RuntimeError("simulated shadow crash")
        return {"status": "done"}

    def stop(self) -> None:
        self.stopped = True


class _FakeLogger:
    def project(self, *args, **kwargs) -> None:
        return None


def _stub_coordinator(members_map):
    return SimpleNamespace(
        _lock=threading.Lock(),
        _members={"proj_158": members_map},
        state=SimpleNamespace(logger=_FakeLogger()),
    )


def test_run_member_finally_does_not_evict_live_same_name_member():
    healthy = _FakeMember("agate")
    shadow = _FakeMember("agate", fail=True)
    coord = _stub_coordinator({"agate": healthy})

    MemberCoordinationMixin._run_member(coord, "proj_158", shadow, "48446", "web", True)

    assert coord._members["proj_158"]["agate"] is healthy
    assert shadow.stopped is True


def test_run_member_finally_removes_own_registration():
    shadow = _FakeMember("agate", fail=True)
    coord = _stub_coordinator({"agate": shadow})

    MemberCoordinationMixin._run_member(coord, "proj_158", shadow, "48446", "web", True)

    assert "agate" not in coord._members["proj_158"]
