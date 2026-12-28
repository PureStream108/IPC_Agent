"""Job lifecycle, detached execution and Sugilite digest coverage."""

from __future__ import annotations

import os
import re
import time
from types import SimpleNamespace

import pytest

from backend.agent import job_digest
from backend.agent.job_digest import (
    _clip,
    _line_hits,
    _unique,
    build_deterministic_digest,
    format_job_digest,
    merge_curator_digest,
    parse_curator_response,
)
from backend.agent.job_service import JobService
from backend.agent.jobs import AgentJobStore, JobConflict
from backend.agent.session import AgentSessionStore
from backend.persistence.database import Database
from backend.sandbox.sandbox import LocalSandbox

pytestmark = pytest.mark.postgres


@pytest.fixture
def db():
    database = Database().configure(skip_if_migrated=True)
    try:
        yield database
    finally:
        database.close()


@pytest.fixture
def session(db):
    return AgentSessionStore(db).create_session("competition", "competition:run:ch")


@pytest.fixture
def jobs(db):
    return AgentJobStore(db)


def wait_for(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    return None


def test_job_digest_lifecycle_and_member_delivery(jobs, session):
    job = jobs.start(
        session["id"], "nmap -p- target",
        project_id="proj_001", member="amber", intent_id="i001",
    )
    jobs.finish(job["id"], "exited", exit_code=0)
    pending = jobs.pending_digests("proj_001")
    assert [row["id"] for row in pending] == [job["id"]]
    assert pending[0]["digest_state"] == "pending"

    claimed = jobs.claim_digest(job["id"])
    assert claimed["digest_state"] == "curating"
    saved = jobs.save_digest(job["id"], {"summary_zh": "ok", "verdict": "success"})
    assert saved["digest_state"] == "curated"
    assert saved["digest_json"]["summary_zh"] == "ok"

    curated = jobs.curated_digests("proj_001", "amber")
    assert [row["id"] for row in curated] == [job["id"]]
    assert jobs.mark_digests_delivered([job["id"]]) == 1
    assert jobs.curated_digests("proj_001", "amber") == []


def test_jobs_without_project_do_not_enter_curation(jobs, session):
    job = jobs.start(session["id"], "echo hi")
    jobs.finish(job["id"], "exited", exit_code=0)
    row = jobs.job(job["id"])
    assert row["digest_state"] == "none"
    assert jobs.pending_digests("proj_001") == []


def test_detached_start_failure_never_leaves_a_running_job(jobs, session):
    def unavailable(*_args):
        raise ConnectionError("sandbox disconnected during launch")

    service = JobService(jobs, SimpleNamespace(exec_detached=unavailable), session["id"])
    assert service.start("  ")["ok"] is False
    result = service.start("sleep 300")
    assert result["ok"] is False
    row = jobs.job(result["job_id"])
    assert row["state"] == "lost" and row["exit_code"] is None
    assert jobs.jobs(session["id"], active_only=True) == []


def test_detached_status_recovers_after_a_temporary_probe_failure(jobs, session):
    job = jobs.start(session["id"], "sleep 300", pid=4242)

    def unavailable(_job_id):
        raise TimeoutError("sandbox probe timed out")

    sandbox = SimpleNamespace(job_state=unavailable)
    service = JobService(jobs, sandbox, session["id"])
    assert service.status(job["id"])["state"] == "running"
    assert service.jobs(active_only=True)["jobs"][0]["state"] == "running"
    assert jobs.job(job["id"])["exit_code"] is None

    sandbox.job_state = lambda _job_id: {"state": "exited", "exit_code": 7}
    assert service.status(job["id"])["exit_code"] == 7
    assert service.jobs(active_only=True)["jobs"] == []
    assert service.status("missing")["ok"] is False


def test_job_service_wait_handles_terminal_timeout_and_cancellation(jobs, session):
    import threading

    job = jobs.start(session["id"], "sleep 300", pid=9999)
    sandbox = SimpleNamespace(job_state=lambda _job_id: {"state": "running"})
    service = JobService(jobs, sandbox, session["id"])

    timed_out = service.wait(job["id"], timeout=1)
    assert timed_out["wait_timed_out"] is True

    cancelled = threading.Event()
    cancelled.set()
    assert service.wait(job["id"], cancel=cancelled)["wait_cancelled"] is True

    not_cancelled = threading.Event()
    assert service.wait(job["id"], timeout=1, cancel=not_cancelled)["wait_timed_out"] is True

    jobs.finish(job["id"], "exited", exit_code=3)
    finished = service.wait(job["id"], timeout=1)
    assert finished["state"] == "exited" and finished["exit_code"] == 3


def test_detached_log_read_failure_preserves_the_retry_cursor(jobs, session):
    job = jobs.start(session["id"], "sleep 300")

    def unavailable(*_args, **_kwargs):
        raise OSError("temporary output transport failure")

    sandbox = SimpleNamespace(job_output=unavailable)
    service = JobService(jobs, sandbox, session["id"])
    assert service.logs(job["id"])["ok"] is False
    assert jobs.job(job["id"])["stdout_offset"] == 0

    reads = []

    def restored(_job_id, _stream, *, offset, limit):
        reads.append(offset)
        return "evidence", offset + len("evidence")

    sandbox.job_output = restored
    assert service.logs(job["id"])["text"] == "evidence"
    assert reads == [0]
    assert jobs.job(job["id"])["stdout_offset"] == len("evidence")
    assert service.logs("missing")["ok"] is False
    assert service.logs(job["id"], stream="invalid")["ok"] is False


def test_detached_cancel_failure_can_retry_without_claiming_success(jobs, session):
    job = jobs.start(session["id"], "sleep 300")

    def unavailable(_job_id):
        raise ConnectionError("sandbox disconnected during cancellation")

    sandbox = SimpleNamespace(job_cancel=unavailable)
    service = JobService(jobs, sandbox, session["id"])
    assert service.cancel(job["id"])["ok"] is False
    assert jobs.job(job["id"])["state"] == "running"

    cancelled = []
    sandbox.job_cancel = cancelled.append
    assert service.cancel(job["id"])["state"] == "cancelled"
    assert cancelled == [job["id"]]
    assert service.cancel(job["id"])["state"] == "cancelled"
    assert cancelled == [job["id"]]
    assert service.cancel("missing")["ok"] is False


def test_job_rows_record_lifecycle_and_keep_the_first_terminal_state(jobs, session):
    job = jobs.start(session["id"], "sleep 300", kind="bash", pid=4242)
    assert job["state"] == "running"
    assert job["exit_code"] is None

    jobs.note_progress(job["id"], stdout_offset=120)
    assert jobs.note_progress(job["id"], stdout_offset=40)["stdout_offset"] == 120

    finished = jobs.finish(job["id"], "exited", exit_code=7)
    assert finished["exit_code"] == 7
    assert finished["finished_at"] is not None
    assert jobs.finish(job["id"], "cancelled")["state"] == "exited"
    assert jobs.finish(job["id"], "cancelled")["exit_code"] == 7

    with pytest.raises(JobConflict):
        jobs.finish(job["id"], "running")


def test_jobs_of_a_vanished_container_are_lost_not_exited(jobs, session):
    one = jobs.start(session["id"], "sleep 300")
    two = jobs.start(session["id"], "sleep 300")
    jobs.finish(two["id"], "exited", exit_code=0)

    lost = jobs.mark_lost_for_session(session["id"])
    assert [row["id"] for row in lost] == [one["id"]]
    assert jobs.job(one["id"])["state"] == "lost"
    assert jobs.job(one["id"])["exit_code"] is None
    assert jobs.job(two["id"])["state"] == "exited"


def test_detached_job_outlives_the_sixty_second_foreground_ceiling(
    jobs, session, tmp_path
):
    """The detached path exists so a command longer than the exec timeout can finish."""
    sandbox = LocalSandbox("member", tmp_path)
    service = JobService(jobs, sandbox, session["id"])
    started = service.start("echo phase-1; sleep 1; echo phase-2; exit 3")
    assert started["ok"] is True

    job_id = started["job_id"]
    assert service.status(job_id)["state"] in {"running", "exited"}

    def completed_job():
        view = service.status(job_id)
        return view if view["state"] == "exited" else None

    final = wait_for(completed_job)
    assert final is not None, "detached job never reached a terminal state"
    assert final["exit_code"] == 3

    first = service.logs(job_id)
    assert "phase-1" in first["text"]
    assert service.logs(job_id)["text"] == ""
    assert service.logs(job_id, offset=0)["text"] == first["text"]


def test_job_logs_report_truncation_instead_of_hiding_it(jobs, session, tmp_path):
    sandbox = LocalSandbox("member", tmp_path)
    service = JobService(jobs, sandbox, session["id"])
    started = service.start("for i in $(seq 1 500); do echo 0123456789; done")
    assert started["ok"] is True
    job_id = started["job_id"]
    assert wait_for(
        lambda: service.status(job_id)["state"] == "exited"
    ), "job never exited"

    page = service.logs(job_id, limit=1000)
    assert page["truncated"] is True
    assert len(page["text"]) == 1000
    assert page["next_offset"] == 1000
    assert service.logs(job_id, limit=1000)["offset"] == 1000


def test_job_start_applies_the_same_host_path_policy_as_bash(jobs, session, tmp_path):
    """A long job must not be a way around the command policy."""
    sandbox = LocalSandbox("member", tmp_path)
    service = JobService(jobs, sandbox, session["id"])

    blocked = service.start("cat /host/etc/shadow")
    assert blocked["ok"] is False
    assert "blocked" in blocked["error"]
    assert jobs.jobs(session["id"]) == []


def test_cancelling_a_job_kills_it_and_records_the_cancellation(
    jobs, session, tmp_path
):
    sandbox = LocalSandbox("member", tmp_path)
    service = JobService(jobs, sandbox, session["id"])
    started = service.start("sleep 120")
    job_id = started["job_id"]
    assert started["ok"] is True
    assert service.status(job_id)["state"] == "running"

    assert service.cancel(job_id)["ok"] is True
    assert jobs.job(job_id)["state"] == "cancelled"
    assert jobs.job(job_id)["finished_at"] is not None
    assert service.cancel(job_id)["note"] == "job had already finished"


def test_a_job_whose_process_disappeared_is_reported_as_unknown(
    jobs, session, tmp_path
):
    """The distinction the model depends on: unknown is not success."""
    sandbox = LocalSandbox("member", tmp_path)
    service = JobService(jobs, sandbox, session["id"])
    job = jobs.start(session["id"], "sleep 300", pid=0)
    directory = sandbox._job_dir(job["id"])
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "pid").write_text("2147483646", encoding="utf-8")

    view = service.status(job["id"])
    assert view["state"] == "lost"
    assert view["exit_code"] is None
    assert "not" in view["warning"] and "success" in view["warning"]


def test_jobs_are_scoped_to_their_own_session(jobs, db, session):
    other = AgentSessionStore(db).create_session(
        "competition", "competition:run:other"
    )
    job = jobs.start(other["id"], "sleep 300")
    service = JobService(jobs, LocalSandbox("member", os.getcwd()), session["id"])

    for view in (
        service.status(job["id"]),
        service.logs(job["id"]),
        service.cancel(job["id"]),
    ):
        assert view["ok"] is False
        assert view["error"] == "job belongs to another session"


def test_health_view_turn_aggregation_tracks_only_the_in_flight_turn(db, session):
    """A finished turn must not look in-flight forever.

    ``current_turn_started_at`` filters on status='running'. Without that
    filter a completed session would report a turn in flight indefinitely and
    its quiet timer would never advance, hiding a real stall.
    """
    store = AgentSessionStore(db)
    store.claim_writer(session["id"], "competition-assignment", "w1")

    store.start_turn(session["id"], 1, "w1", 1)
    store.finish_turn(session["id"], 1, "completed", usage={"prompt_tokens": 10})
    first = store.health(session["id"])
    assert first["current_turn"] == 1
    assert first["turn_status"] == "completed"
    assert first["current_turn_started_at"] is None

    store.start_turn(session["id"], 2, "w1", 1)
    live = store.health(session["id"])
    assert live["current_turn"] == 2
    assert live["turn_status"] == "running"
    assert live["current_turn_started_at"] is not None

    store.finish_turn(session["id"], 2, "completed")
    assert store.health(session["id"])["current_turn_started_at"] is None


def test_a_long_in_flight_turn_does_not_accumulate_quiet_time(db, session):
    """The case that must not be misread: a slow provider turn is progress.

    A provider read timeout alone is 300s. If quiet time grew while a turn was
    in flight, the watchdog would cancel work that was simply slow.
    """
    from backend.agent.watchdog import classify

    store = AgentSessionStore(db)
    store.claim_writer(session["id"], "competition-assignment", "w1")
    with db.connect() as connection:
        connection.execute(
            "UPDATE agent_sessions SET created_at=now()-interval '1 hour' WHERE id=%s",
            (session["id"],),
        )
        connection.execute(
            """UPDATE agent_session_writers
               SET last_renewed_at=now()-interval '1 hour' WHERE session_id=%s""",
            (session["id"],),
        )
    store.start_turn(session["id"], 1, "w1", 1)

    fresh = store.health(session["id"])
    assert fresh["quiet_seconds"] < 60
    assert classify(fresh).level == "ok"

    with db.connect() as connection:
        connection.execute(
            """UPDATE agent_turns SET started_at=now()-interval '1 hour'
               WHERE session_id=%s""",
            (session["id"],),
        )
    wedged = store.health(session["id"])
    assert wedged["quiet_seconds"] > 3000
    assert classify(wedged).level == "handoff"


def test_incremental_log_reads_tile_the_output_exactly(jobs, session, tmp_path):
    """Repeated polls must neither lose bytes nor repeat them.

    A model polling a long job reasons from the concatenation of what it read.
    A gap silently drops evidence; an overlap makes it count the same finding
    twice. An explicit offset is a seek, so it must not disturb the cursor the
    default path uses.
    """
    sandbox = LocalSandbox("member", tmp_path)
    service = JobService(jobs, sandbox, session["id"])
    started = service.start("for i in $(seq 1 200); do echo LINE$i; done")
    job_id = started["job_id"]
    assert wait_for(lambda: service.status(job_id)["state"] == "exited")

    chunks = []
    while True:
        page = service.logs(job_id, limit=300)
        if not page["text"]:
            break
        chunks.append(page["text"])
    written = (sandbox._job_dir(job_id) / "stdout").read_bytes().decode()
    assert len(chunks) > 1, "limit was too large to exercise paging"
    assert "".join(chunks) == written

    before = jobs.job(job_id)["stdout_offset"]
    service.logs(job_id, offset=0, limit=50)
    assert jobs.job(job_id)["stdout_offset"] == before


def test_sweep_stale_closes_only_long_silent_running_jobs(jobs, session, db):
    """A periodic sweep closes jobs idle past the threshold as lost.

    A job whose process vanished without an exit status leaves a permanently
    ``running`` row that no poll will ever close.  The time-based sweep closes
    it; a job that is merely slow but still reporting progress is left alone.
    """
    stale = jobs.start(session["id"], "sleep 99999")
    fresh = jobs.start(session["id"], "sleep 1")
    done = jobs.start(session["id"], "echo hi")
    jobs.finish(done["id"], "exited", exit_code=0)

    with db.connect() as connection:
        connection.execute(
            "UPDATE agent_jobs SET last_progress_at=now()-interval '2 hours' WHERE id=%s",
            (stale["id"],),
        )

    swept = jobs.sweep_stale(idle_seconds=1800)
    assert [row["id"] for row in swept] == [stale["id"]]
    assert jobs.job(stale["id"])["state"] == "lost"
    assert jobs.job(stale["id"])["exit_code"] is None
    assert jobs.job(fresh["id"])["state"] == "running"
    assert jobs.job(done["id"])["state"] == "exited"

    assert jobs.sweep_stale(idle_seconds=1800) == []


def test_sweep_stale_rejects_a_nonpositive_threshold(jobs):
    with pytest.raises(ValueError):
        jobs.sweep_stale(idle_seconds=0)


def test_deterministic_digest_keeps_flag_and_redacts_credentials():
    job = {"id": "job-1", "member": "amber", "command": "curl ...", "state": "exited", "exit_code": 0}
    stdout = "HTTP/1.1 200 OK\nflag{demo-flag}\npassword=hunter2\n"
    digest = build_deterministic_digest(job, stdout, "")

    assert digest["verdict"] == "success"
    assert any(item["type"] == "flag" and item["value"] == "flag{demo-flag}" for item in digest["key_findings"])
    assert any(item["type"] == "credential" and "hunter2" not in item["value"] for item in digest["key_findings"])
    assert "hunter2" not in digest["excerpt"]
    assert digest["source"] == "deterministic"


def test_deterministic_digest_marks_lost_as_unknown():
    digest = build_deterministic_digest(
        {"id": "job-2", "member": "amber", "command": "sleep", "state": "lost", "exit_code": None}
    )
    assert digest["verdict"] == "unknown"
    assert "不要" in digest["summary_zh"]


def test_curator_json_is_parsed_and_merged():
    raw = 'Here is the result:\n```json\n{"summary_zh":"发现了一个入口","verdict":"success","key_findings":[{"type":"endpoint","value":"http://target/","confidence":0.9}],"suggested_next":["验证入口"]}\n```'
    parsed = parse_curator_response(raw)
    assert parsed is not None
    deterministic = build_deterministic_digest(
        {"id": "job-3", "member": "amber", "command": "curl", "state": "exited", "exit_code": 0},
        "flag{demo}",
    )
    merged = merge_curator_digest(deterministic, parsed)
    assert merged["source"] == "sugilite"
    assert merged["summary_zh"] == "发现了一个入口"
    assert any(item["type"] == "flag" and item["value"] == "flag{demo}" for item in merged["key_findings"])
    assert any(item["value"] == "http://target/" for item in merged["key_findings"])


def test_format_job_digest_contains_job_and_artifact_hint():
    digest = build_deterministic_digest(
        {"id": "job-4", "member": "amber", "command": "nmap -p- target", "state": "exited", "exit_code": 0},
        "22/tcp open ssh",
    )
    text = format_job_digest({"id": "job-4", "member": "amber", "command": "nmap -p- target", "state": "exited", "exit_code": 0, "digest_json": digest})
    assert "Sugilite" in text
    assert "job_logs job_id=job-4" in text
    assert "nmap" in text


def test_digest_clipping_deduplication_and_limits():
    assert _clip("x" * 20, 8).endswith("…")
    assert _unique(["a", "a", "b"], 2) == ["a", "b"]
    hits = _line_hits("\n".join(f"error {i}" for i in range(20)), re.compile("error"), limit=3)
    assert len(hits) == 3
    duplicate = _line_hits("error same\nerror same\n", re.compile("error"))
    assert duplicate == [(1, "error same")]


def test_deterministic_status_and_finding_branches():
    cancelled = build_deterministic_digest(
        {"id": "j1", "state": "cancelled", "exit_code": None},
        "http://target/ 10.0.0.1:8080 HTTP/1.1 500 error: denied",
        output_truncated=True,
        error="curator boom",
    )
    assert cancelled["verdict"] == "cancelled"
    assert cancelled["output_truncated"] is True
    assert cancelled["needs_raw_output"] is True
    assert "curator boom" in cancelled["summary_zh"]
    assert any(item["type"] == "endpoint" and item["value"] == "http://target/" for item in cancelled["key_findings"])
    assert any(item["type"] == "endpoint" and item["value"] == "10.0.0.1:8080" for item in cancelled["key_findings"])
    assert any(item["type"] == "error" for item in cancelled["key_findings"])
    assert any("job_logs" in item for item in cancelled["suggested_next"])

    timeout = build_deterministic_digest({"id": "j2", "state": "exited", "exit_code": 124})
    assert timeout["verdict"] == "unknown"
    assert any("job_status" in item for item in timeout["suggested_next"])
    failed = build_deterministic_digest({"id": "j3", "state": "exited", "exit_code": 9})
    assert failed["verdict"] == "failed"

    long_text = "A" * 3000 + "\npassword=secret"
    clipped = build_deterministic_digest({"id": "j4", "state": "exited", "exit_code": 0}, long_text)
    assert "[excerpt clipped]" in clipped["excerpt"]
    assert "secret" not in clipped["excerpt"]
    empty = build_deterministic_digest({"id": "j5", "state": "exited", "exit_code": 0})
    assert empty["excerpt"] == "（无 stdout/stderr 输出）"


def test_parse_curator_response_accepts_and_rejects_boundaries():
    assert parse_curator_response("") is None
    assert parse_curator_response("no json here") is None
    assert parse_curator_response("{not json}") is None
    assert parse_curator_response("[1, 2]") is None
    assert parse_curator_response('[{"a": 1}]') is None
    assert parse_curator_response('{"other": 1}') is None
    assert parse_curator_response('{"summary_zh": "ok", "key_findings": {}}')["key_findings"] == []
    assert parse_curator_response('{"summary_zh": "ok", "key_findings": [1, {"type": "x"}, {"type": "ok", "value": "v"}]}')["key_findings"] == [
        {"type": "ok", "value": "v", "evidence": "", "confidence": None}
    ]

    fenced = 'prefix\n```json\n{"summary_zh": "s", "key_findings": [{"type": "x", "value": "v"}], "useful_commands": ["a", ""], "suggested_next": ["b"], "risk_flags": ["r"], "needs_raw_output": 1}\n```'
    parsed = parse_curator_response(fenced)
    assert parse_curator_response('```json\n{"summary_zh": "fenced"}\n```')["summary_zh"] == "fenced"
    assert parse_curator_response('```json\n{"summary_zh": "unclosed"}')["summary_zh"] == "unclosed"
    assert parsed["summary_zh"] == "s"
    assert parsed["useful_commands"] == ["a"]
    assert parsed["suggested_next"] == ["b"]
    assert parsed["risk_flags"] == ["r"]
    assert parsed["needs_raw_output"] is True


def test_merge_drops_invalid_and_duplicate_findings_and_formats_non_dicts():
    deterministic = build_deterministic_digest(
        {"id": "j", "state": "exited", "exit_code": 0}, "flag{x} http://a/"
    )
    assert merge_curator_digest(deterministic, None) is deterministic
    merged = merge_curator_digest(
        deterministic,
        {
            "summary_zh": "curated",
            "key_findings": [
                1,
                {"type": "flag", "value": "flag{x}"},
                {"type": "endpoint", "value": "http://b/"},
                {"type": "endpoint", "value": "http://b/"},
            ],
            "useful_commands": ["run"],
            "risk_flags": ["review"],
        },
    )
    assert merged["summary_zh"] == "curated"
    assert sum(1 for item in merged["key_findings"] if item.get("value") == "http://b/") == 1
    assert merged["risk_flags"] == ["review"]

    text = format_job_digest({"digest_json": {**deterministic, "key_findings": [1, {"type": "x", "value": "v"}]}, "id": "j", "command": "cmd"})
    assert "cmd" in text and "[x] v" in text
    assert format_job_digest({"id": "j"}, max_chars=5).endswith("…")


def test_parse_curator_response_rejects_non_dict_json(monkeypatch):
    monkeypatch.setattr(job_digest.json, "loads", lambda _text: [1, 2])
    assert job_digest.parse_curator_response("{not a dict}") is None
