from __future__ import annotations

import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from backend.api.wp import _completed_writeups
from backend.core import wp_writer
from backend.core.logging_util import IPCLogger
from backend.core.project_cache import BoundedCache
from backend.memory.exporter.obsidian import export_obsidian
from backend.memory.memory_store import Memory
from backend.persistence.startup import migration_heads
from scripts.migrate_legacy_data import _parse_memory_markdown


def test_writeup_paths_survive_secondary_collision(tmp_path):
    paths = {}
    db = SimpleNamespace(connect=lambda: nullcontext(None))

    def save(_, project_id, path):
        paths[project_id] = path

    with patch.object(wp_writer.project_store, "set_wp_path", save):
        for pid, title in [("p1", "A"), ("p2", "A_p3"), ("p3", "A"), ("p4", "文" * 120)]:
            wp_writer._persist_content(db, pid, tmp_path, title, None, pid)
    assert len(set(paths.values())) == 4
    for pid, path in paths.items():
        assert (tmp_path / path).read_text().strip() == pid
    bad = tmp_path / "bad.md"
    bad.write_bytes(b"\xff")
    rows = [dict(id=str(i), wp_path=path, title="title", created_at="1", updated_at="1")
            for i, path in enumerate(["", bad, paths["p1"]])]
    conn = SimpleNamespace(execute=lambda _: SimpleNamespace(fetchall=lambda: rows))
    state = SimpleNamespace(db=SimpleNamespace(connect=lambda: nullcontext(conn)), log_export_dir=tmp_path)
    errors = []
    assert len(_completed_writeups(state, errors)) == 1
    assert len(errors) == 2


def test_log_projection_consistency_and_rewrite(tmp_path):
    logger = IPCLogger(tmp_path)
    file = tmp_path / "sample.jsonl"
    file.write_text(json.dumps({"text": "a\u2028b"}, ensure_ascii=False) + "\nnull\n1\n", encoding="utf-8")
    first = logger.read_file_tail_page(file)
    assert first["entries"] == logger.read_file_since(file)["entries"] == [{"text": "a\u2028b"}]
    assert logger.count_file(file) == 1
    file.write_bytes(b'{"message":"replaced with a much longer record"}\n{"i":2}\n')
    delta = logger.read_file_since(file, after=first["next_offset"], file_id=first["file_id"],
                                   fingerprint=first["fingerprint"])
    assert delta["reset"] and len(delta["entries"]) == logger.count_file(file) == 2
    file.write_bytes(b'{"i":1}\n{"i":')
    page = logger.read_file_since(file, limit=1)
    assert not page["has_more"]
    with file.open("ab") as handle:
        handle.write(b'2}\n')
    assert logger.read_file_since(file, after=page["next_offset"])["entries"] == [{"i": 2}]


def test_log_resolver_recovers_without_splitting_files(tmp_path):
    attempts = iter([None, "title.jsonl"])

    def resolve(_):
        name = next(attempts)
        if name is None:
            raise RuntimeError("database offline")
        return name

    logger = IPCLogger(tmp_path, project_filename_resolver=resolve)
    logger.project("before", "p")
    logger.project("after", "p")
    assert [row["event"] for row in logger.read_log("project", "p")] == ["before", "after"]
    assert not (tmp_path / "project_logs" / "p.jsonl").exists()


def test_export_roundtrip_preserves_tags_and_user_notes(tmp_path):
    note = Memory(id="mem_1", category="knowledge", title="Title", content="\n正文\n",
                  tags=["#tag", "a,b", "[text]", "false"], created_at="2026-12-17")
    entries = [note]
    store = SimpleNamespace(list=lambda key: entries if key == "knowledge" else [])
    vault = export_obsidian(store, tmp_path)
    file = next((vault / "knowledge").glob("*.md"))
    parsed = _parse_memory_markdown(file)
    assert parsed["content"] == note.content and json.loads(parsed["tags"]) == note.tags
    assert _parse_memory_markdown(vault / "_index.md") is None
    manual = file.with_name("manual.md")
    manual.write_text("manual", encoding="utf-8")
    entries.clear()
    export_obsidian(store, tmp_path)
    assert manual.is_file() and not file.exists()


def test_old_project_cache_is_not_served_forever():
    cache = BoundedCache()
    with patch("backend.core.project_cache.time.monotonic", side_effect=[0, 1, 60]):
        cache.put("p", "snapshot")
        assert cache.get("p") == "snapshot"
        assert cache.get("p") is None


def test_invalid_migration_cannot_hide_an_upgrade(tmp_path):
    (tmp_path / "a.py").write_text('revision="a"\ndown_revision=None\n')
    next_version = tmp_path / "b.py"
    for text in ['revision="b"\nif', 'revision="b"\ndown_revision="missing"']:
        next_version.write_text(text)
        try:
            migration_heads(tmp_path)
        except ValueError:
            continue
        raise AssertionError("Invalid successor was silently ignored")
