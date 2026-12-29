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
import os
import tempfile
import uuid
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


def _atomic_write(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def export_obsidian(store: MemoryStore, vault_dir: str | Path, *, conflicts=None) -> Path:
    vault = Path(vault_dir)
    vault.mkdir(parents=True, exist_ok=True)
    manifest = vault / ".ipc-notes.json"
    conflicts = conflicts if conflicts is not None else []
    try:
        prior = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
        if not isinstance(prior, dict) or not all(isinstance(v, str) for v in prior.values()):
            raise ValueError("invalid note index")
    except ValueError:
        manifest.rename(vault / f".ipc-notes-{uuid.uuid4().hex}.broken")
        conflicts.append(manifest.name)
        prior = {}
    current = {}

    def publish(path: Path, text: str) -> Path:
        data = text.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        target = path
        n = 0
        while True:
            key = target.relative_to(vault).as_posix()
            if not target.is_symlink() and not target.exists():
                _atomic_write(target, data)
                break
            if not target.is_symlink() and target.is_file() and key in prior:
                actual = hashlib.sha256(target.read_bytes()).hexdigest()
                if actual == prior[key]:
                    if digest != actual:
                        _atomic_write(target, data)
                    break
            if not n:
                conflicts.append(key)
            n += 1
            target = path.with_name(f"{path.stem}.ipc-{n}.md")
        current[key] = digest
        return target

    index_lines = ["# Memory Vault (MOC)", ""]
    for category in CATEGORIES:
        folder = vault / category
        folder.mkdir(parents=True, exist_ok=True)
        index_lines.extend([f"## {category}", ""])
        for mem in store.list(category):
            target = publish(folder / f"{_note_filename(mem)}.md", _note_body(mem))
            index_lines.append(f"- [[{target.stem}|{mem.title}]]")
        index_lines.append("")
    publish(vault / "_index.md", "\n".join(index_lines))
    for key in prior.keys() - current.keys():
        stale = vault / key
        if (stale.parent.name in CATEGORIES and stale.resolve().parent.parent == vault.resolve()
                and not stale.is_symlink() and stale.suffix == ".md" and stale.is_file()
                and hashlib.sha256(stale.read_bytes()).hexdigest() == prior[key]):
            stale.unlink()
    _atomic_write(manifest, json.dumps(current, ensure_ascii=False).encode("utf-8"))
    return vault
