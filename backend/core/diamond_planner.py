"""Diamond's LLM planning round for Pentest mode.

ARTEX keeps a separate "planner" role and a "goals" role.  This module merges
both into Diamond so a Pentest project keeps one decision maker: the round reads
a bounded board snapshot, asks the configured Diamond model for a strict JSON
action list, and hands the validated actions back to the orchestrator.

Three deliberate boundaries:

* nothing here touches the database, the scheduler or a Member session - the
  orchestrator applies the actions through PentestHooks, so a plan can be
  replayed from a log and the tests need no Postgres or Docker;
* the model never executes anything.  It plans goals, work items, intents and
  dispatch decisions; execution stays with Members;
* a failure is data, not an exception: the caller decides between the
  deterministic ladder fallback and a retry.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

MAX_PLAN_ACTIONS = 12
MAX_SNAPSHOT_CHARS = 24000

ACTION_KINDS = frozenset(
    {
        "add_goal",
        "plan_work",
        "add_intent",
        "dispatch_member",
        "stop_member",
        "noop",
    }
)

SYSTEM_PROMPT = """You are Diamond, the planner of an authorized penetration-testing platform.
You own the goals, the work items and the Member dispatch of ONE pentest project.
You are a planner, not an executor: never run scans, exploits or commands yourself.

You receive one JSON snapshot of the project and return ONE JSON object, nothing else:
{"reason": "<one sentence>", "actions": [ ... ]}

Action kinds (each object needs a "kind"):
- {"kind":"add_goal","description":"<verifiable end result>"}
- {"kind":"plan_work","goal_id":"<goal id>","description":"<subtask>","deliverable":"<concrete deliverable>","depends_on":["<work id>"],"priority":0-10,"asset_id":"<asset id or omit>"}
- {"kind":"add_intent","direction":"<one-sentence exploration direction>","source_fact_id":"<fact id or omit>"}
- {"kind":"dispatch_member","member":"<member name>","intent_id":"<intent id or omit>"}
- {"kind":"stop_member","member":"<member name>"}
- {"kind":"noop"}

Rules, in priority order:
1. HARD FLOOR: when hard_floor is true (goal unmet, no open/running intent) you MUST emit at
   least one intent or work item plus a dispatch, otherwise the project stalls with nothing running.
2. Never exceed caps.free_seats new dispatches in one round, and never dispatch more than
   caps.max_members Members total. Each dispatch must name a member from available_members.
3. Do not repeat work already open/running: compare the new description against goals, work,
   open_intents and recent_facts before emitting.
4. Serial chains go step by step: dependent subtasks use depends_on with existing work ids;
   do not dispatch a downstream step before its prerequisites are done.
5. add_intent may anchor only on an existing fact id from recent_facts; omit source_fact_id for
   a brand-new direction.
6. Dispatch is yours: choose the member that fits the direction (avoid two members on the same
   angle). When you emit plan_work, you may also emit dispatch_member without intent_id - the
   scheduler materializes intents from pending work.
7. Respect scope and constraints: never plan anything outside them, and never probe the
   evaluation platform or search for writeups/flags.
8. Write every record text (goal/work/direction) in Simplified Chinese; keep URLs, commands,
   CVEs, header names and hashes verbatim.
9. Returning zero actions is legitimate ONLY when the work is genuinely covered; say why in
   "reason". The hard floor overrides rule 9.
10. At most 12 actions per round, ordered: goals, work, intents, dispatch, stop.
"""

@dataclass(frozen=True)
class PlanRound:
    """One planning round's outcome."""

    actions: list = field(default_factory=list)
    reason: str = ""
    error: str = ""
    raw: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


class DiamondPlanner:
    """Render a snapshot, call the Diamond model, parse its JSON plan."""

    def __init__(self, config_provider, logger=None, adapter=None, max_chars: int = MAX_SNAPSHOT_CHARS):
        self._config_provider = config_provider
        self.logger = logger
        self._adapter = adapter
        self.max_chars = max_chars

    # -- adapter -----------------------------------------------------------
    def adapter(self):
        if self._adapter is not None:
            return self._adapter
        config = self._config_provider() if callable(self._config_provider) else self._config_provider
        llm = getattr(config, "diamond", None)
        if llm is None or not getattr(llm, "configured", False):
            return None
        from backend.members.adapters import make_adapter

        self._adapter = make_adapter(llm, name="diamond")
        return self._adapter

    def available(self) -> bool:
        try:
            return self.adapter() is not None
        except Exception:  # pragma: no cover - a bad config must not kill the tick
            return False

    def max_tokens(self) -> int:
        config = self._config_provider() if callable(self._config_provider) else self._config_provider
        runtime = getattr(config, "runtime", None)
        return max(512, min(8192, int(getattr(runtime, "max_output_tokens", 4096) or 4096)))

    # -- planning ----------------------------------------------------------
    def plan(self, snapshot: dict) -> PlanRound:
        adapter = self.adapter()
        if adapter is None:
            return PlanRound(error="planner-unconfigured")
        prompt = render_snapshot(snapshot)
        if len(prompt) > self.max_chars:
            prompt = prompt[: self.max_chars] + "\n...(snapshot truncated)"
        try:
            raw = adapter.chat(
                [{"role": "user", "content": prompt}],
                system_prompt=SYSTEM_PROMPT,
                temperature=0.2,
                max_tokens=self.max_tokens(),
            )
        except Exception as exc:
            return PlanRound(error=f"{type(exc).__name__}: {exc}"[:800])
        return parse_plan(raw)


def render_snapshot(snapshot: dict) -> str:
    """Compact, deterministic JSON so the same board always produces the same prompt."""

    return json.dumps(snapshot, ensure_ascii=False, sort_keys=True, default=str)


_TICK = chr(96) * 3
_FENCE = re.compile(_TICK + r"(?:json)?\s*(.*?)" + _TICK, re.S)


def parse_plan(raw: str) -> PlanRound:
    """Parse a model reply into validated action dictionaries.

    Tolerant on framing (code fences, prose before/after the object), strict on
    the action vocabulary: an unknown kind is dropped, a malformed object is
    dropped, and the caller still gets whatever survived.
    """

    text = (raw or "").strip()
    if not text:
        return PlanRound(error="empty-response")
    fenced = _FENCE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return PlanRound(error="no-json-object", raw=text[:2000])
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        return PlanRound(error=f"bad-json: {exc}"[:300], raw=text[:2000])
    if not isinstance(payload, dict):
        return PlanRound(error="json-not-object", raw=text[:2000])
    reason = str(payload.get("reason") or "").strip()[:500]
    items = payload.get("actions")
    if items is None:
        items = []
    if not isinstance(items, list):
        return PlanRound(reason=reason, error="actions-not-list", raw=text[:2000])
    actions: list = []
    for item in items[:MAX_PLAN_ACTIONS]:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or item.get("action") or "").strip().lower()
        if kind not in ACTION_KINDS or kind == "noop":
            continue
        clean = {"kind": kind}
        for key, value in item.items():
            if key in {"kind", "action"}:
                continue
            clean[str(key)] = value
        actions.append(clean)
    return PlanRound(actions=actions, reason=reason, raw=text[:2000])
