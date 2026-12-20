from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from backend.core.log_import import migrate_logs
from backend.core.logging_util import IPCLogger
from backend.filename_util import safe_stem
from backend.persistence.database import Database
from backend.projects.ids import next_project_id
from scripts import migrate_legacy_data as migration


def test_nested_documents_and_renamed_attachment(tmp_path):
    source = tmp_path / "src"
    dest = tmp_path / "dst"
    for group in ("a", "b"):
        folder = source / group
        folder.mkdir(parents=True)
        (folder / "notes.md").write_text(group)
    stats = migration.ImportStats()
    paths = migration._copy_tree(source, dest, stats, "docs")
    ctx = {"writeup_paths": paths}
    for group in ("a", "b"):
        row = migration._project_row({"id": group, "wp_path": f"old/{group}/notes.md"}, ctx)
        assert Path(row["wp_path"]).read_text() == group
    with pytest.raises(migration.LegacyRowError, match="Ambiguous"):
        migration._project_row({"id": "unknown", "wp_path": "notes.md"}, ctx)
    rel = Path("p/attachments/memo.txt")
    for root, text in ((source, "new"), (dest, "old")):
        (root / rel).parent.mkdir(parents=True)
        (root / rel).write_text(text)
    ctx["project_paths"] = migration._copy_tree(source, dest, stats, "projects")
    attached = migration._attachment_row({"project_id": "p", "filename": "memo.txt"}, ctx)
    assert Path(attached["path"]).read_text() == "new"
    assert (dest / rel).read_text() == "old"


def test_reserved_stems_and_sqlite_fragment(tmp_path):
    for name in ("AUX", "prn.txt", "NUL", "COM1", "lpt9.md"):
        assert safe_stem(name).startswith("_")
    source = tmp_path / "a#1 %中文.db"
    conn = sqlite3.connect(source)
    conn.execute("CREATE TABLE sample (id int)")
    conn.close()
    opened = migration._open_legacy(source)
    try:
        assert migration._table_exists(opened, "sample")
    finally:
        opened.close()
    assert list(tmp_path.iterdir()) == [source]


def test_pending_records_survive_second_failure(tmp_path, monkeypatch):
    def resolve(_):
        if not available:
            raise OSError("offline")
        return "test.jsonl"

    available = False
    logger = IPCLogger(tmp_path, project_filename_resolver=resolve)
    logger.project("a", "p")
    logger.project("b", "p")
    available = True
    original = logger._append

    def fail(path, payload):
        if json.loads(payload)["event"] == "b":
            raise OSError("disk")
        original(path, payload)

    with monkeypatch.context() as mock:
        mock.setattr(logger, "_append", fail)
        logger.project("c", "p")
    logger.project("d", "p")
    assert [item["event"] for item in logger.read_log("project", "p")] == list("abcd")
    assert logger._pending_bytes == 0


@pytest.mark.postgres
def test_counter_and_parent_conflict(tmp_path):
    db = Database()
    ctx = {"artifact_root": tmp_path, "project_ids": {"proj_001"}}
    with db.connect() as conn:
        conn.execute("INSERT INTO projects (id,title,created_at,updated_at) VALUES ('proj_001','old',now(),now())")
        assert migration._import_rows(conn, "projects", [{"id": "proj_001", "title": "new"}], ctx) == (0, 1)
        assert migration._import_rows(conn, "attachments", [{"id": "a1", "project_id": "proj_001"}], ctx) == (0, 1)
        migration._import_rows(conn, "counters", [{"name": "project", "value": 9}], ctx)
    migration._reset_sequences(db)
    with db.connect() as conn:
        assert next_project_id(conn) == "proj_010"
        conn.execute("UPDATE counters SET value=0 WHERE name='project'")
    migration._reset_sequences(db)
    with db.connect() as conn:
        assert next_project_id(conn) == "proj_002"


@pytest.mark.postgres
def test_saved_even_if_log_sink_raises(client, monkeypatch):
    state = client.app.state.ipc

    def fail(*args, **kwargs):
        raise OSError("test sink unavailable")

    monkeypatch.setattr(state.logger, "project", fail)
    response = client.post("/projects", json={"title": "test", "category": "misc", "origin": "o", "goal": "g"})
    assert response.status_code == 201
    pid = response.json()["project"]["id"]
    assert client.post(f"/projects/{pid}/attachments", files={"file": ("one.txt", b"one")}).status_code == 200
    assert len(client.get(f"/projects/{pid}").json()["attachments"]) == 1


@pytest.mark.postgres
def test_jsonl_upgrade_and_reserved_log_names(client):
    state = client.app.state.ipc
    state.logger.project("setting", "startup")
    created = client.post("/projects", json={"title": "startup", "category": "misc", "origin": "o", "goal": "g"})
    pid = created.json()["project"]["id"]
    assert [item["project_id"] for item in state.logger.read_log("project", pid)] == [pid]
    assert client.delete(f"/projects/{pid}").status_code == 204
    assert state.logger.read_log("project", "startup")[-1]["event"] == "setting"
    old = state.logs_dir / "project_logs" / "Old.json"
    old.write_text('[{"event":"old"}]')
    migrate_logs(state)
    migrate_logs(state)
    assert not old.exists()
    assert old.with_suffix(".jsonl").read_text().splitlines() == ['{"event": "old"}']
    for limit in (0, -1, 1001):
        assert client.get(f"/logs/{pid}", params={"limit": limit}).status_code == 422


@pytest.mark.postgres
def test_incomplete_archive_repairs_or_keeps_live_project(client, monkeypatch):
    from backend.core import archive

    state = client.app.state.ipc
    response = client.post("/projects", json={"title": "doc", "category": "misc", "origin": "o", "goal": "g"})
    pid = response.json()["project"]["id"]
    wp = state.wp_dir / "doc.md"
    with state.db.connect() as conn:
        conn.execute("UPDATE projects SET status='completed',wp_path=%s WHERE id=%s", (str(wp), pid))
    assert client.delete(f"/projects/{pid}").status_code == 409
    assert client.get(f"/projects/{pid}").status_code == 200
    wp.write_text("document")
    monkeypatch.setattr(archive, "validate_writeup", lambda *a, **kw: [])
    first = archive.archive_completed_project(state, pid)
    (state.log_export_dir / "llm_logs" / first["log_filename"]).unlink()
    assert client.delete(f"/projects/{pid}").status_code == 204
    rows = client.get("/logs/projects").json()["logs"]
    assert len(rows) == 1 and rows[0]["archived"] and rows[0]["status"] == "completed"
    assert rows[0]["project_log"]["filename"].endswith(".jsonl")


@pytest.mark.postgres
def test_interrupt_rolls_back_artifacts_and_records_failure(tmp_path, monkeypatch):
    source = tmp_path / "source"
    folder = source / "projects" / "proj_007"
    folder.mkdir(parents=True)
    (folder / "doc").write_text("test")
    dest = tmp_path / "dest"
    args = migration.build_parser().parse_args(["--legacy-root", str(source), "--artifact-root", str(dest)])
    monkeypatch.setattr(migration, "_upgrade_database", lambda *a: None)

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(migration, "_import_sqlite", interrupt)
    with pytest.raises(KeyboardInterrupt):
        migration.run(args)
    assert not (dest / "projects" / "proj_007" / "doc").exists()
    with Database().connect() as conn:
        result = conn.execute("SELECT status, error FROM migration_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert result["status"] == "failed" and "KeyboardInterrupt" in result["error"]


@pytest.mark.postgres
def test_migration_prevents_cross_project_file_copy(tmp_path, monkeypatch):
    source = tmp_path / "source"
    db_dir = source / "data"
    db_dir.mkdir(parents=True)
    legacy = sqlite3.connect(db_dir / "graph.db")
    legacy.executescript("CREATE TABLE projects(id TEXT, title TEXT); INSERT INTO projects VALUES ('proj_001', 'source');")
    legacy.close()
    folder = source / "projects" / "proj_001" / "attachments"
    folder.mkdir(parents=True)
    (folder / "new.txt").write_text("new")
    dest = tmp_path / "dest"
    with Database().connect() as conn:
        conn.execute("INSERT INTO projects (id,title,created_at,updated_at) VALUES ('proj_001','existing',now(),now())")
    args = migration.build_parser().parse_args(["--legacy-root", str(source), "--artifact-root", str(dest)])
    monkeypatch.setattr(migration, "_upgrade_database", lambda *a: None)
    results = migration.run(args)
    assert results["conflicts"]["projects"] == 1
    assert not (dest / "projects" / "proj_001" / "attachments" / "new.txt").exists()


@pytest.mark.postgres
def test_upgrade_old_export_and_catalog_is_repeatable(client):
    state = client.app.state.ipc
    name = "history.log"
    for kind in state.logger.KINDS.values():
        folder = state.log_export_dir / kind
        folder.mkdir(exist_ok=True)
        (folder / name).write_text('{"event":"old"}\n')
    docs = state.log_export_dir / ".ipc-archives"
    docs.mkdir(exist_ok=True)
    desc = docs / "old.json"
    desc.write_text(json.dumps({"log_filename": name}))
    migrate_logs(state)
    migrate_logs(state)
    assert json.loads(desc.read_text())["log_filename"] == "history.jsonl"
    assert (state.log_export_dir / "project_logs" / "history.jsonl").is_file()
    assert not (state.log_export_dir / "project_logs" / name).exists()
    folder = state.logs_dir / "project_logs"
    folder.mkdir(exist_ok=True)
    old = folder / "bad.json"
    old.write_text('[{"event":"one"}]')
    existing = old.with_suffix(".jsonl")
    existing.write_text('{"event":"two"}\n')
    with pytest.raises(FileExistsError):
        migrate_logs(state)
    assert json.loads(existing.read_text())["event"] == "two"
    assert json.loads(old.read_text())[0]["event"] == "one"


def test_coverage_absolute_paths_and_empty_groups(tmp_path, monkeypatch, capsys):
    from scripts import check_coverage

    monkeypatch.chdir(tmp_path)
    files = {}
    for name in ("backend/agent/a.py", "backend/competition/b.py"):
        file = tmp_path / name
        file.parent.mkdir(parents=True)
        file.write_text("x = 1\n")
        files[str(file)] = {"summary": {"covered_lines": 1, "num_statements": 1}, "executed_lines": [1]}
    report = tmp_path / "coverage.json"
    report.write_text(json.dumps({"files": files}))
    assert check_coverage.main() == 0
    files.popitem()
    report.write_text(json.dumps({"files": files}))
    assert check_coverage.main() == 1
    capture = capsys.readouterr()
    assert "no matching statements" in capture.err and "(0/0)" not in capture.out


@pytest.mark.postgres
def test_completed_without_writeup_keeps_logs_only(client):
    assert client.put("/wp/status", json={"enabled": False}).status_code == 200
    response = client.post("/projects", json={"title": "Logs only", "category": "misc", "origin": "o", "goal": "g"})
    pid = response.json()["project"]["id"]
    with client.app.state.ipc.db.connect() as conn:
        conn.execute("UPDATE projects SET status='completed' WHERE id=%s", (pid,))
    assert client.delete(f"/projects/{pid}").status_code == 204
    catalog = client.get("/logs/projects").json()["logs"]
    assert len(catalog) == 1 and catalog[0]["archived"] and catalog[0]["status"] == "completed"
    assert "entries" not in catalog[0]["project_log"]
    page = client.get("/logs/" + catalog[0]["project_id"]).json()
    assert page["entries"][0]["event"] == "project_created"
    assert client.get("/wp/completed").json() == {"writeups": [], "errors": []}
