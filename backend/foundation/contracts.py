"""Build acceptance items for each project kind."""

from __future__ import annotations

import hashlib

from backend.foundation.models import ITEM_FLAG, ITEM_GOAL

FLAG_ITEM = "flag"


def item_key_for_goal(description: str) -> str:
    digest = hashlib.sha1(description.strip().encode()).hexdigest()[:12]
    return f"goal:{digest}"


def flag_items(*, policy: str, external_id: str | None = None) -> list[dict]:
    mode = "platform" if str(policy or "") == "platform_flags" else "local"
    return [
        {
            "key": FLAG_ITEM,
            "kind": ITEM_FLAG,
            "required": True,
            "target": {"external_id": external_id} if external_id else {},
            "criteria": {"mode": mode, "policy": policy},
        }
    ]


def goal_items(goals: list[str]) -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()
    for description in goals:
        text = str(description or "").strip()
        if not text:
            continue
        key = item_key_for_goal(text)
        if key in seen:
            continue
        seen.add(key)
        items.append(
            {
                "key": key,
                "kind": ITEM_GOAL,
                "required": True,
                "target": {"description": text},
                "criteria": {"description": text},
            }
        )
    return items


def work_question(item) -> str:
    description = str((item.criteria or {}).get("description") or (item.target or {}).get("description") or "").strip()
    if description:
        return description
    if item.kind == ITEM_FLAG:
        return "Obtain and submit the flag for this challenge."
    return str(item.key)
