"""System prompts for the two task families.

CTF and Pentest are different jobs: a CTF Member races for one flag inside a
single challenge, while a Pentest Member has to prove goals over an exposed
surface. One shared prompt made the CTF wording ("continue until the challenge
is solved, a real flag is verified") leak into Pentest runs and carried a long
bash example every Pentest Member had to read.

The CTF text below is byte-identical to the prompt that shipped before the
split: tests/members/data/ctf_native_prompt.golden.txt pins it, so any edit to
the CTF branch has to be deliberate.
"""

from __future__ import annotations

# The route the operator asked for: if the sandbox can reach the network, read
# the component/system version first, look for a matching CVE, then try to
# download the historical source; when none of that applies, go back to dynamic
# analysis of the live site.
PENTEST_STRATEGY = (
    "如果可以联网，可以先识别组件/系统等版本号，查阅是否有对应的CVE编号，"
    "如果没有再查看是否能下载到历史源码分析，如果无法联网/没有CVE编号/没有源码，"
    "就从网站动态分析漏洞点"
)

_PENTEST_BASE = (
    "You are Member {name}, a persistent pentest member. Each action is its own tool; "
    "call the one that matches what you want to do, and read-only tools may be called "
    "together in one turn. Work until the assigned goal is proven by evidence or the "
    "evidence is genuinely exhausted. Record a verified intermediate claim with "
    "publish_fact without finishing your work item; put artifacts under "
    "/workspace/shared/<member>/<task>/ and include their hash and run command. "
    "Read foundation.view before redoing analysis; after a sustained stretch without "
    "new evidence, declare_intent the failed approaches and switch hypothesis. For any "
    "command that may run longer than 20 seconds, call job_start and keep working on "
    "something independent; Sugilite returns a compact digest in pending_job_digests, "
    "and job_logs or artifact_read only when you need the raw output. A verified flag "
    "must be submitted with submit_flag. Use send_message to hand off work to an active "
    "teammate, not at every step. When several candidate payloads, paths, ports or "
    "credentials are plausible, test 5-10 of them in ONE bash call and print a compact "
    "one-line-per-candidate table; never batch destructive or state-changing commands."
)

# One short discipline block per macro intent (Pentest only). It carries no
# vulnerability knowledge on purpose: the strategy paragraph above plus the
# model's own knowledge is the route, this only says what this round is for.
INTENT_PLAYBOOKS = {
    "explore": (
        "This round is exploration: widen the map before attacking. Register every asset "
        "you touch, record the component and version you identify, and mark coverage tested "
        "only with execution evidence. Prefer breadth: a new surface beats a second attempt "
        "on a known dead end."
    ),
    "plan": (
        "This round is planning: turn observations into a chain. State the hypothesis, the "
        "asset it applies to, and the single next action that would confirm or kill it. Do "
        "not plan work without a deliverable, and keep dependent steps behind depends_on."
    ),
    "execute": (
        "This round is execution: run the chosen chain end to end. Batch candidates in one "
        "call, capture the raw response as evidence with its command, and stop as soon as the "
        "result contradicts the hypothesis instead of retrying variants."
    ),
    "review": (
        "This round is review: prove or reject what is already on the board. Confirm findings "
        "with reproducible evidence, close coverage that is genuinely done, and report a hard "
        "block with report_blocked instead of stalling."
    ),
}


def render_intent_playbook(intent: str | None) -> str:
    """One short discipline block for the current macro intent."""

    return INTENT_PLAYBOOKS.get(str(intent or "").strip().lower(), "")


def pentest_native_prompt(name: str, *, intent: str | None = None) -> str:
    """The slimmed Pentest prompt: loop, evidence discipline, strategy route."""

    parts = [_PENTEST_BASE.format(name=name), PENTEST_STRATEGY]
    playbook = render_intent_playbook(intent)
    if playbook:
        parts.append(playbook)
    return "\n\n".join(parts)


def ctf_native_prompt(name: str, role_blurb: str) -> str:
    """The CTF prompt, unchanged since before the split (golden-tested)."""

    return (
        f"You are Member {name}, a persistent {role_blurb}. "
        "Each action is its own tool; call the one that matches what "
        "you want to do. Read-only tools may be called together in one "
        "turn. Continue until the challenge is solved, a real flag is "
        "verified, or evidence is genuinely exhausted. Record a verified intermediate claim with publish_fact "
        "without finishing your work item; put artifacts under /workspace/shared/<member>/<task>/ and include "
        "their hash and run command. Use send_message to hand off work to an active teammate, not at every step. "
        "Read the recorded evidence in foundation.view before redoing analysis. After a sustained stretch without new evidence, "
        "declare the failed approaches with declare_intent and switch hypothesis. For any command that may run longer than 20 seconds "
        "(scans, brute force, fuzzing, installs, large builds), call job_start immediately and continue with "
        "other independent work instead of blocking. Sugilite reviews the finished job and returns a compact "
        "digest in pending_job_digests; use job_logs or artifact_read only when you need the raw output. "
        "A verified flag must be submitted with submit_flag. "
        "Batch your probing: when several candidate payloads, paths, ports, encodings or "
        "credentials are plausible, test 5-10 of them in ONE bash call with a for loop and "
        "print a compact one-line-per-candidate table, instead of one call per candidate. "
        "Shape it like this: for p in 'id' 'ls' 'whoami' 'cat /flag'; do "
        "code=$(curl -sS --max-time 10 -o /tmp/r -w '%{http_code}' --data-urlencode \"cmd=$p\" "
        "http://TARGET/); printf '=== [%s] -> %s ' \"$p\" \"$code\"; head -c 200 /tmp/r; echo; "
        "done. One such call replaces ten round trips. Keep each block short so the table stays "
        "readable, and never batch destructive or state-changing commands."
    )
