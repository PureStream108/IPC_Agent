"""Core runtime services: flag accounting, project logs and read caches.

These three project-scoped services are the low-level plumbing the API and
the scheduler share: post-verdict flag accounting (the rejection gate the
Members read), the append-only JSONL project log, and the bounded caches that
let read endpoints survive a brief database outage without serving stale data
forever.
"""

from __future__ import annotations

import json
import threading
import uuid

import psycopg.errors
import pytest
from fastapi.testclient import TestClient

from backend.core import project_cache
from backend.core.flag_stats import (
    FlagAccount,
    flag_account,
    flag_was_rejected,
    rejection_notes,
)
from backend.core.ipc import FlagAlreadyRejected, submit_flag_candidate
from backend.core.logging_util import IPCLogger
from backend.core.project_cache import BoundedCache, configured_limit
from backend.projects import store as project_store
from backend.server.app import create_app
from tests.support.auth import setup_test_auth
from tests.support.config import write_mock_config


# -- flag accounting and the rejection gate ---------------------------------


def _project(state, *, platform: str | None = None, external_id: str | None = None) -> str:
    with state.db.connect() as conn:
        pid = project_store.create_project(
            conn,
            "Flag Demo",
            "https://platform.example/challenge",
            "capture the flag",
            "web",
            external_id=external_id,
            platform=platform,
        )
        project_store.set_status(conn, pid, "running")
    return pid


def _record(state, pid: str, value: str, status: str) -> None:
    with state.db.connect() as conn:
        conn.execute(
            """
            INSERT INTO flag_submissions (
                project_id, candidate, normalized_flag, status, source,
                evidence_artifact, idempotency_key, created_at, verified_at
            ) VALUES (%s, %s, %s, %s, 'test', NULL, %s, now(), NULL)
            """,
            (pid, value, value, status, f"key:{uuid.uuid4().hex}"),
        )


@pytest.mark.postgres
def test_account_counts_distinct_verified_and_rejected(state):
    pid = _project(state)
    _record(state, pid, "flag{good}", "verified")
    _record(state, pid, "flag{wrong-a}", "rejected")
    _record(state, pid, "flag{wrong-a}", "rejected")
    _record(state, pid, "flag{wrong-b}", "rejected")
    _record(state, pid, "flag{pending}", "pending")

    account = flag_account(state.db, pid)

    assert (account.verified, account.rejected, account.pending) == (1, 2, 1)
    assert account.rejected_values == ("flag{wrong-a}", "flag{wrong-b}")


@pytest.mark.postgres
def test_a_verified_value_is_never_counted_as_rejected(state):
    pid = _project(state)
    _record(state, pid, "flag{same}", "rejected")
    _record(state, pid, "flag{same}", "verified")

    account = flag_account(state.db, pid)

    assert account.verified == 1
    assert account.rejected == 0
    assert account.disproves_claim() is False


def test_claim_is_disproved_only_after_two_rejections_without_a_success():
    assert FlagAccount(0, 1, 0, 0, (), ("a",)).disproves_claim() is False
    assert FlagAccount(0, 2, 0, 0, (), ("a", "b")).disproves_claim() is True
    assert FlagAccount(1, 5, 0, 0, ("ok",), ("a",)).disproves_claim() is False


def test_rejection_notes_carry_tally_list_and_disproof():
    account = FlagAccount(0, 2, 0, 0, (), ("flag{a}", "flag{b}"))

    notes = rejection_notes(account, legacy_values=["flag{legacy}"])
    joined = "\n".join(notes)

    assert "verified=0, rejected=2" in joined
    assert "flag{a}" in joined and "flag{b}" in joined and "flag{legacy}" in joined
    assert "do NOT resubmit" in joined
    assert "unverified" in joined


@pytest.mark.postgres
def test_flag_was_rejected_is_value_scoped(state):
    pid = _project(state)
    _record(state, pid, "flag{wrong}", "rejected")

    with state.db.connect() as conn:
        assert flag_was_rejected(conn, pid, "flag{wrong}") is True
        assert flag_was_rejected(conn, pid, "flag{other}") is False


@pytest.mark.postgres
def test_resubmitting_a_rejected_candidate_is_refused(state):
    pid = _project(state, platform="ret2shell", external_id="42")
    _record(state, pid, "flag{wrong}", "rejected")

    with state.db.connect() as conn:
        with pytest.raises(FlagAlreadyRejected):
            submit_flag_candidate(conn, pid, "flag{wrong}", source="test")


@pytest.mark.postgres
def test_a_different_candidate_is_still_queued_after_a_rejection(state):
    pid = _project(state, platform="ret2shell", external_id="42")
    _record(state, pid, "flag{wrong}", "rejected")

    with state.db.connect() as conn:
        result = submit_flag_candidate(conn, pid, "flag{next}", source="test")

    assert result["mode"] == "pending"


# -- project logs ------------------------------------------------------------


def test_logger_appends_jsonl_records(tmp_path):
    logger = IPCLogger(tmp_path)
    logger.project("created", "proj_001", title="Demo")
    path = tmp_path / "project_logs" / "proj_001.jsonl"
    first = path.read_text(encoding="utf-8")

    logger.project("updated", "proj_001", status="running")
    lines = path.read_text(encoding="utf-8").splitlines()

    assert first == lines[0] + "\n"
    assert [json.loads(line)["event"] for line in lines] == ["created", "updated"]
    assert logger.read_log("project", "proj_001", None)[-1]["status"] == "running"


def test_logger_uses_jsonl_after_legacy_conversion(tmp_path):
    from backend.core.log_import import convert_log

    old = tmp_path / "project_logs" / "legacy.json"
    old.parent.mkdir(parents=True)
    old.write_text('[{"event":"old","project_id":"legacy"}]', encoding="utf-8")
    target = old.with_suffix(".jsonl")
    assert convert_log(old, target)
    assert not convert_log(old, target)
    logger = IPCLogger(tmp_path, project_filename_resolver=lambda _: target.name)
    logger.project("new", "legacy")
    assert [e["event"] for e in logger.read_log("project", "legacy")] == ["old", "new"]
    with pytest.raises(FileExistsError):
        convert_log(old, target)


def test_logger_accepts_kind_as_record_field(tmp_path):
    logger = IPCLogger(tmp_path)

    logger.llm("ops_agent_event", "proj_001", kind="tool", label="Bash")

    entry = logger.read_log("llm", "proj_001")[-1]
    assert entry["event"] == "ops_agent_event"
    assert entry["kind"] == "tool"
    assert entry["label"] == "Bash"


def test_file_stats_counts_every_entry_beyond_the_page_size(tmp_path):
    logger = IPCLogger(tmp_path)
    for index in range(501):
        logger.project("tick", "proj_1", index=index)
    path = tmp_path / "project_logs" / "proj_1.jsonl"
    assert logger.count_file(path) == 501
    assert len(logger.read_log("project", "proj_1", 500)) == 500
    assert logger.count_file(path) == 501


def test_file_stats_rescans_only_appended_bytes(tmp_path):
    logger = IPCLogger(tmp_path)
    logger.project("first", "proj_2")
    path = tmp_path / "project_logs" / "proj_2.jsonl"
    first = logger.file_stats(path)
    assert first["entry_count"] == 1
    assert first["scan_offset"] == path.stat().st_size

    logger.project("second", "proj_2")
    second = logger.file_stats(path)
    assert second["entry_count"] == 2
    assert second["file_id"] == first["file_id"]
    assert second["scan_offset"] > first["scan_offset"]


def test_file_stats_ignores_half_written_lines(tmp_path):
    logger = IPCLogger(tmp_path)
    path = tmp_path / "project_logs" / "proj_3.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"event": "complete"}\n{"event": "half')
    assert logger.count_file(path) == 1

    with path.open("ab") as handle:
        handle.write(b'"}\n')
    assert logger.count_file(path) == 2


def test_file_stats_recounts_when_the_file_is_replaced(tmp_path):
    logger = IPCLogger(tmp_path)
    path = tmp_path / "project_logs" / "proj_4.jsonl"
    first = tmp_path / "project_logs" / "tmp_first.jsonl"
    first.parent.mkdir(parents=True, exist_ok=True)
    first.write_text('{"event": "a"}\n{"event": "b"}\n{"event": "c"}\n', encoding="utf-8")
    path.write_bytes(first.read_bytes())
    assert logger.count_file(path) == 3

    first.unlink()
    first.write_text('{"event": "a"}\n', encoding="utf-8")
    path.unlink()
    path.write_bytes(first.read_bytes())
    assert logger.count_file(path) == 1


def test_tail_skips_corruption_and_append_separates_torn_record(tmp_path):
    logger = IPCLogger(tmp_path)
    path = tmp_path / "project_logs" / "p.jsonl"
    path.parent.mkdir()
    path.write_bytes(b'{"event":"one"}\n' + b'bad\n' * 20000 + b'{"event":"torn')
    assert logger.read_log("project", "p", 1) == [{"event": "one"}]
    logger.project("three", "p")
    assert [e["event"] for e in logger.read_log("project", "p")] == ["one", "three"]
    assert logger.count_file(path) == 2
    assert logger.read_log("project", "p", 0) == []


def test_concurrent_appends_keep_every_line(tmp_path):
    logger = IPCLogger(tmp_path)
    workers = 6
    per_worker = 40
    barrier = threading.Barrier(workers)

    def run(worker: int) -> None:
        barrier.wait()
        for index in range(per_worker):
            logger.project("tick", "proj_6", worker=worker, index=index)

    threads = [threading.Thread(target=run, args=(worker,)) for worker in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    path = tmp_path / "project_logs" / "proj_6.jsonl"
    assert logger.count_file(path) == workers * per_worker
    assert len(logger.read_log("project", "proj_6", None)) == workers * per_worker


def test_tail_page_cursor_drives_incremental_reads(tmp_path):
    logger = IPCLogger(tmp_path)
    for index in range(3):
        logger.project("tick", "proj_7", index=index)

    page = logger.read_tail_page("project", "proj_7", 2)
    assert [entry["index"] for entry in page["entries"]] == [1, 2]
    assert page["file_id"]
    cursor = page["next_offset"]
    assert cursor > 0

    for index in range(3, 6):
        logger.project("tick", "proj_7", index=index)
    delta = logger.read_since(
        "project", "proj_7", after=cursor, limit=10, file_id=page["file_id"]
    )
    assert [entry["index"] for entry in delta["entries"]] == [3, 4, 5]
    assert delta["next_offset"] > cursor

    idle = logger.read_since(
        "project", "proj_7", after=delta["next_offset"], limit=10,
        file_id=delta["file_id"],
    )
    assert idle["entries"] == []


@pytest.mark.parametrize("limit", [1, None, 0])
@pytest.mark.parametrize("split", [5, -1])
def test_tail_page_waits_for_newline_before_advancing(tmp_path, limit, split):
    path = tmp_path / "events.jsonl"
    first, second = b'{"id":1}\n', b'{"id":2}\n'
    path.write_bytes(first + second[:split])

    page = IPCLogger.read_file_tail_page(path, limit)
    assert page["entries"] == ([] if limit == 0 else [{"id": 1}])
    assert page["next_offset"] == len(first)
    with path.open("ab") as handle:
        handle.write(second[split:])
    delta = IPCLogger.read_file_since(path, after=page["next_offset"], file_id=page["file_id"])
    assert delta["entries"] == [{"id": 2}]
    assert delta["next_offset"] == path.stat().st_size


def test_tail_page_reports_a_missing_file(tmp_path):
    logger = IPCLogger(tmp_path)

    page = logger.read_tail_page("project", "proj_missing", 10)

    assert page == {"entries": [], "next_offset": 0, "file_id": "", "has_more": False}


def test_read_since_restarts_when_the_file_identity_changes(tmp_path):
    logger = IPCLogger(tmp_path)
    logger.project("tick", "proj_8", index=0)
    page = logger.read_tail_page("project", "proj_8", 10)
    (tmp_path / "project_logs" / "proj_8.jsonl").unlink()

    logger.project("tick", "proj_8", index=99)
    reset = logger.read_since(
        "project", "proj_8", after=page["next_offset"], limit=10,
        file_id=page["file_id"],
    )

    assert [entry["index"] for entry in reset["entries"]] == [99]


def test_read_since_resets_when_reused_file_id_points_into_a_record(tmp_path, monkeypatch):
    monkeypatch.setattr(IPCLogger, "_file_id", staticmethod(lambda _stat: "reused"))
    logger = IPCLogger(tmp_path)
    logger.project("tick", "proj_reused", index=0)
    page = logger.read_tail_page("project", "proj_reused", 10)
    (tmp_path / "project_logs" / "proj_reused.jsonl").write_text("", encoding="utf-8")
    logger.project("tick", "proj_reused", index=99, padding="x" * 512)

    reset = logger.read_since(
        "project", "proj_reused", after=page["next_offset"], limit=10,
        file_id=page["file_id"],
    )

    assert reset["reset"] is True
    assert [entry["index"] for entry in reset["entries"]] == [99]


# -- read caches -------------------------------------------------------------


def test_bounded_cache_evicts_oldest_and_tracks_hits():
    cache: BoundedCache[int] = BoundedCache(3, "test")
    for index in range(5):
        cache.put(f"k{index}", index)
    assert cache.keys() == ["k2", "k3", "k4"]
    assert len(cache) == 3
    assert cache.get("k2") == 2
    cache.put("k5", 5)
    assert cache.keys() == ["k4", "k2", "k5"]
    bookkeeping = cache.stats()
    assert bookkeeping["evictions"] == 3
    assert bookkeeping["hits"] == 1


def test_bounded_cache_limit_zero_disables_storage():
    cache: BoundedCache[str] = BoundedCache(0, "disabled")
    cache.put("a", "b")
    assert len(cache) == 0
    assert cache.get("a") is None


def test_configured_limit_reads_environment(monkeypatch):
    monkeypatch.delenv("IPC_PROJECT_CACHE_MAX", raising=False)
    assert configured_limit(64) == 64
    monkeypatch.setenv("IPC_PROJECT_CACHE_MAX", "12")
    assert configured_limit(64) == 12
    monkeypatch.setenv("IPC_PROJECT_CACHE_MAX", "0")
    assert configured_limit(64) == 0
    monkeypatch.setenv("IPC_PROJECT_CACHE_MAX", "not-a-number")
    assert configured_limit(64) == 64


@pytest.fixture
def client(tmp_path, monkeypatch):
    cfgdir = write_mock_config(tmp_path / "config")
    monkeypatch.setenv("IPC_ROOT", str(tmp_path))
    project_cache.reset_caches()
    app = create_app(root=tmp_path, config_dir=cfgdir)
    with TestClient(app) as test_client:
        setup_test_auth(test_client)
        test_client.app.state.ipc.config_dir = cfgdir
        test_client.app.state.ipc.reload_config()
        yield test_client
    project_cache.reset_caches()


def _create(client, title):
    response = client.post(
        "/projects",
        json={"title": title, "origin": "http://example.test", "goal": "get flag", "category": "web"},
    )
    assert response.status_code == 201, response.text
    return response.json()["project"]["id"]


@pytest.mark.postgres
def test_detail_cache_is_bounded_across_many_projects(client, monkeypatch):
    monkeypatch.setenv("IPC_PROJECT_CACHE_MAX", "64")
    project_cache.project_detail_cache.limit = 64
    ids = [_create(client, f"Cache probe {index}") for index in range(70)]
    for project_id in ids:
        assert client.get(f"/projects/{project_id}").status_code == 200
    assert len(project_cache.project_detail_cache) == 64
    assert ids[0] not in project_cache.project_detail_cache
    assert ids[-1] in project_cache.project_detail_cache


@pytest.mark.postgres
def test_deleted_project_is_not_served_from_cache(client, monkeypatch):
    project_id = _create(client, "Delete probe")
    assert client.get(f"/projects/{project_id}").status_code == 200
    assert project_id in project_cache.project_detail_cache

    assert client.delete(f"/projects/{project_id}").status_code == 204
    assert project_id not in project_cache.project_detail_cache
    assert client.get(f"/projects/{project_id}").status_code == 404


@pytest.mark.postgres
def test_detail_cache_still_serves_last_good_copy_during_outage(client, monkeypatch):
    project_id = _create(client, "Outage probe")
    assert client.get(f"/projects/{project_id}").status_code == 200
    cached = project_cache.project_detail_cache.get(project_id)
    assert cached is not None

    def unavailable(*args, **kwargs):
        raise psycopg.errors.OperationalError("database is down")

    monkeypatch.setattr("backend.projects.store.project_detail", unavailable)
    response = client.get(f"/projects/{project_id}")
    assert response.status_code == 200
    assert response.json()["project"]["id"] == project_id
