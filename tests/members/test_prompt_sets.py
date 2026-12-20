"""The CTF / Pentest prompt split.

The CTF text is pinned by a golden file captured before the split, so a change
to that branch has to be deliberate rather than a side effect of editing the
Pentest wording.
"""

from __future__ import annotations

from pathlib import Path

from backend.members.execution.support import build_native_system_prompt, render_skills_block
from backend.members.prompt_sets import (
    PENTEST_STRATEGY,
    pentest_native_prompt,
    render_intent_playbook,
)

GOLDEN = Path(__file__).with_name("data") / "ctf_native_prompt.golden.txt"


def _golden() -> str:
    return GOLDEN.read_text(encoding="utf-8")


def test_ctf_prompt_is_byte_identical_to_the_pre_split_prompt():
    assert build_native_system_prompt("jade", "a versatile CTF solver") == _golden()


def test_ctf_prompt_keeps_the_skills_block():
    entries = [{"name": "web", "description": "web skills", "path": "/skills/web"}]
    prompt = build_native_system_prompt("jade", "a versatile CTF solver", entries, "web")
    assert prompt == _golden() + "\n\n" + render_skills_block(entries, "web")


def test_pentest_prompt_is_slimmer_and_carries_the_route():
    ctf = build_native_system_prompt("jade", "a versatile CTF solver")
    pentest = build_native_system_prompt("jade", "a versatile CTF solver", None, "pentest")
    assert len(pentest) < len(ctf)
    assert PENTEST_STRATEGY in pentest
    assert "Continue until the challenge is solved" not in pentest
    assert "for p in 'id' 'ls'" not in pentest
    assert pentest.startswith("You are Member jade, a persistent pentest member.")


def test_pentest_route_is_verbatim():
    assert PENTEST_STRATEGY == (
        "如果可以联网，可以先识别组件/系统等版本号，查阅是否有对应的CVE编号，"
        "如果没有再查看是否能下载到历史源码分析，如果无法联网/没有CVE编号/没有源码，"
        "就从网站动态分析漏洞点"
    )


def test_pentest_intent_playbook_is_opt_in():
    plain = pentest_native_prompt("jade")
    with_intent = pentest_native_prompt("jade", intent="explore")
    playbook = render_intent_playbook("explore")
    assert playbook
    assert playbook not in plain
    assert playbook in with_intent
    assert with_intent.startswith(plain)
    assert len(with_intent) - len(plain) <= 400
    assert render_intent_playbook("nonsense") == ""
    assert render_intent_playbook(None) == ""


def test_pentest_skills_block_uses_its_own_header():
    entries = [{"name": "web", "description": "d", "path": "/p"}]
    prompt = build_native_system_prompt("jade", "x", entries, "pentest")
    assert "Skills assigned to this pentest task:" in prompt
