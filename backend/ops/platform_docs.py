from __future__ import annotations

import re
from pathlib import Path

from backend.skills.store import skill_frontmatter, skill_summary

_MOUNT = Path("/app/platform-docs")
_ROOT = _MOUNT if _MOUNT.is_dir() else Path(__file__).resolve().parents[1] / "platform"


def platform_document(key: str) -> dict[str, str]:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", key):
        raise KeyError(key)
    path = _ROOT / key / "SKILL.md"
    try:
        if path.resolve() != path or not path.is_file() or path.stat().st_size > 256 * 1024:
            raise KeyError(key)
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise KeyError(key) from exc
    meta = skill_frontmatter(text)
    if meta:
        text = re.sub(r"\A---[ \t]*\n.*?^(?:---|\.\.\.)[ \t]*(?:\n|$)", "", text, count=1, flags=re.M | re.S)
    return {
        "id": key,
        "name": meta.get("name") or key,
        "description": meta.get("description") or skill_summary(text),
        "content": text.strip(),
    }


def platform_documents() -> list[dict[str, str]]:
    items = []
    for entry in sorted(_ROOT.glob("*/SKILL.md")):
        try:
            item = platform_document(entry.parent.name)
        except KeyError:
            continue
        item.pop("content")
        items.append(item)
    return items
