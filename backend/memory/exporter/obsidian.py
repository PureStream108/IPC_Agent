"""
Export memory as an Obsidian Vault.

Layout:
    vault/
      knowledge/<id>.md
      tool_usage/<id>.md
      exploit/<id>.md
      lessons/<id>.md
      _index.md          (MOC with [[wiki links]])
Each note carries YAML frontmatter and #tags so Obsidian's graph view works.
"""

from __future__ import annotations


import hashlib
import json
from pathlib import Path

from backend.memory.memory_store import CATEGORIES, Memory, MemoryStore, note_markdown


def _note_filename(mem: Memory) -> str:
    safe = "".join(c if c.isalnum() or c in " -_" else "_" for c in mem.title).strip()
    safe = safe[:60] or mem.id
    return f"{mem.id}-{safe}"


def _note_body(mem: Memory) -> str:
    tag_line = " ".join(f"#{t.replace(' ', '_')}" for t in mem.tags)
    fm = [note_markdown(mem), "<!-- ipc:footer -->"]
    if tag_line:
        fm.append(tag_line)
        fm.append("")
    fm.append(f"_category: [[_index#{mem.category}]]_")
    return "\n".join(fm)


def export_obsidian(store: MemoryStore, vault_dir: str | Path) -> Path:
    vault = Path(vault_dir)
    vault.mkdir(parents=True, exist_ok=True)
    manifest = vault / ".ipc-notes.json"
    prior = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
    current = {}
    index_lines = ["# Memory Vault (MOC)", ""]
    for category in CATEGORIES:
        mems = store.list(category)
        folder = vault / category
        folder.mkdir(parents=True, exist_ok=True)
        index_lines.append(f"## {category}")
        index_lines.append("")
        for mem in mems:
            fname = _note_filename(mem)
            path = folder / f"{fname}.md"
            data = _note_body(mem).encode("utf-8")
            path.write_bytes(data)
            current[path.relative_to(vault).as_posix()] = hashlib.sha256(data).hexdigest()
            index_lines.append(f"- [[{fname}|{mem.title}]]")
        index_lines.append("")
    (vault / "_index.md").write_text("\n".join(index_lines), encoding="utf-8")
    for key in prior.keys() - current.keys():
        stale = vault / key
        if (stale.parent.name in CATEGORIES and stale.resolve().parent.parent == vault.resolve()
                and not stale.is_symlink() and stale.suffix == ".md" and stale.is_file()
                and hashlib.sha256(stale.read_bytes()).hexdigest() == prior[key]):
            stale.unlink()
    manifest.write_text(json.dumps(current, ensure_ascii=False), encoding="utf-8")
    return vault
