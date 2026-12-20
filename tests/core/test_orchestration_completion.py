"""Direct tests for the project-completion mixin.

The scheduler suite drives the solved pipeline end to end; this module pins the
state machine itself: how a platform verdict is requested and mapped, how a
verified flag closes the project and fans out postprocessing, and how the
postprocess worker fences stale results.  PostgreSQL state is real; side effects
owned by other mixins (project teardown, worker dispatch) are captured here.
"""

from __future__ import annotations

import threading
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from backend.core.orchestration.support import PostprocessLeaseLost
from backend.core.orchestrator import Orchestrator
from backend.core.postprocess_store import PostprocessJob, claim_next_job, enqueue_postprocess
from backend.foundation import ledger
from backend.platform.errors import PlatformError, PlatformPreflightError, PlatformRateLimitError
from backend.projects import store as project_store
from tests.core.support import (
    add_submission,
    capture_close_out,
    create_project,
    make_orchestrator,
    project_event,
    project_row,
    submission_row,
)


class _FakePlatformClient:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def submit_flag(self, challenge_id, flag):
        self.calls.append((challenge_id, flag))
        if self.error is not None:
            raise self.error
        return self.response


# -- completion: platform verdict and solved close-out ---------------------


def test_submit_to_platform_maps_every_judge_outcome():
    orchestrator = Orchestrator.__new__(Orchestrator)

    submit = orchestrator._submit_to_platform
    assert submit(_FakePlatformClient({"solved": True}), "12", "flag{x}", "ret2shell") == (
        "correct", "accepted"
    )
    assert submit(
        _FakePlatformClient({"solved": True, "result": "accepted"}), "12", "flag{x}", "ret2shell"
    ) == ("correct", "accepted")
    assert submit(_FakePlatformClient({"solved": False}), "12", "flag{x}", "ret2shell") == (
        "wrong", "rejected"
    )
    assert submit(_FakePlatformClient({"solved": None}), "12", "flag{x}", "ret2shell") == (
        "unknown", "platform judge did not answer before the poll timeout"
    )
    assert submit(_FakePlatformClient(), "12", "flag{x}", "ret2shell") == (
        "unknown", "platform judge did not answer before the poll timeout"
    )
    assert submit(_FakePlatformClient(), "abc", "flag{x}", "ret2shell") == (
        "unknown", "external_id 'abc' is not a ret2shell challenge id"
    )
    assert submit(
        _FakePlatformClient(error=PlatformPreflightError("challenge already solved")),
        "12",
        "flag{x}",
        "ret2shell",
    ) == ("unknown", "platform already solved externally; candidate remains unverified")
    assert submit(
        _FakePlatformClient(error=PlatformPreflightError("no such challenge")),
        "12",
        "flag{x}",
        "ret2shell",
    ) == ("unknown", "submit preflight failed: no such challenge")
    assert submit(
        _FakePlatformClient(error=PlatformRateLimitError("quota exhausted")),
        "12",
        "flag{x}",
        "ret2shell",
    ) == ("unknown", "quota exhausted")
    assert submit(
        _FakePlatformClient(error=PlatformError("judge timeout")), "12", "flag{x}", "ret2shell"
    ) == ("unknown", "platform submit failed: judge timeout")
    assert submit(
        _FakePlatformClient(error=RuntimeError("socket closed")), "12", "flag{x}", "ret2shell"
    ) == ("unknown", "RuntimeError: socket closed")


@pytest.mark.postgres
def test_platform_verdict_defers_without_a_client_and_logs_once(state):
    orchestrator = make_orchestrator(state)
    linked = create_project(state, platform="ret2shell", external_id="42")
    assert orchestrator._platform_verdict_needed(linked) is True

    orchestrator.state.platform_clients = {}
    assert orchestrator._dispatch_platform_verdict(linked) is False
    deferred = project_event(state, linked, "platform_verdict_deferred")
    assert len(deferred) == 1
    assert "ret2shell" in deferred[0]["reason"]

    # The same project is reported once; a scheduler tick every second must not
    # rewrite the deferral line.
    assert orchestrator._dispatch_platform_verdict(linked) is False
    assert len(project_event(state, linked, "platform_verdict_deferred")) == 1

    plain = create_project(state)
    assert orchestrator._platform_verdict_needed(plain) is False
    assert orchestrator._dispatch_platform_verdict(plain) is False
    plain_deferred = project_event(state, plain, "platform_verdict_deferred")
    assert plain_deferred[0]["reason"] == "project is not linked to a platform"


@pytest.mark.postgres
def test_platform_verdict_dispatch_submits_the_judging_round(state, monkeypatch):
    project_id = create_project(state, platform="ret2shell", external_id="42")
    orchestrator = make_orchestrator(state)
    orchestrator.state.platform_clients = {"ret2shell": _FakePlatformClient({"solved": True})}
    submitted = []

    def capture(submit, *args):
        submitted.append((submit, args))
        return Future()

    monkeypatch.setattr(orchestrator.executor, "submit", capture)
    assert orchestrator._dispatch_platform_verdict(project_id) is True
    assert orchestrator.runtime_status(project_id)["phase"] == "judging"
    assert submitted == [(orchestrator._run_platform_verdict, (project_id,))]


@pytest.mark.postgres
def test_on_flag_found_hands_competition_projects_to_the_run(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state)
    monkeypatch.setattr(orchestrator, "_competition_project", lambda _project_id: True)
    woken = []
    state.competition = SimpleNamespace(wake=lambda: woken.append(True))

    orchestrator.on_flag_found(project_id)
    assert woken == [True]
    assert project_event(state, project_id, "foundation_verdict_pending") == []

    state.competition = None
    orchestrator.on_flag_found(project_id)
    assert woken == [True]
    assert project_id not in orchestrator._completing


@pytest.mark.postgres
def test_on_flag_found_releases_the_guard_when_finalization_raises(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state)
    monkeypatch.setattr(orchestrator, "_competition_project", lambda _project_id: False)

    def explode(_project_id):
        raise RuntimeError("recompute exploded")

    monkeypatch.setattr(orchestrator, "_finalize_foundation", explode)
    with pytest.raises(RuntimeError, match="recompute exploded"):
        orchestrator.on_flag_found(project_id)
    assert project_id not in orchestrator._completing


@pytest.mark.postgres
def test_on_flag_found_records_a_pending_verdict_and_skips_duplicates(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state)
    monkeypatch.setattr(orchestrator, "_competition_project", lambda _project_id: False)

    orchestrator.on_flag_found(project_id)
    pending = project_event(state, project_id, "foundation_verdict_pending")
    assert len(pending) == 1
    assert pending[0]["verdict"] != "supported"

    with orchestrator._lock:
        orchestrator._completing.add(project_id)
    orchestrator.on_flag_found(project_id)
    assert len(project_event(state, project_id, "foundation_verdict_pending")) == 1
    assert project_id in orchestrator._completing
    with orchestrator._lock:
        orchestrator._completing.discard(project_id)


@pytest.mark.postgres
def test_platform_linked_flag_found_marks_the_status_and_defers(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state, platform="ret2shell", external_id="42")
    monkeypatch.setattr(orchestrator, "_competition_project", lambda _project_id: False)
    orchestrator.state.platform_clients = {}

    orchestrator.on_flag_found(project_id)

    assert orchestrator.lifecycle.status(project_id) == "flag_found"
    assert project_event(state, project_id, "platform_verdict_deferred")
    assert project_id not in orchestrator._completing


@pytest.mark.postgres
def test_mark_flag_found_only_transitions_running_projects(state):
    orchestrator = make_orchestrator(state)
    running = create_project(state)
    orchestrator._mark_flag_found(running)
    assert orchestrator.lifecycle.status(running) == "flag_found"

    # A second flag on the same project is a no-op, never an illegal transition.
    orchestrator._mark_flag_found(running)
    assert orchestrator.lifecycle.status(running) == "flag_found"

    solved = create_project(state, status="solved")
    orchestrator._mark_flag_found(solved)
    assert orchestrator.lifecycle.status(solved) == "solved"


@pytest.mark.postgres
def test_supported_foundation_verdict_closes_through_the_close_out(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state)
    with state.db.connect() as connection:
        project_store.set_flag(connection, project_id, "flag{local}")
        ledger.flag_accepted(connection, project_id, candidate="flag{local}", source="member:test")
    stopped, dispatched = capture_close_out(orchestrator, monkeypatch)
    monkeypatch.setattr(orchestrator, "_competition_project", lambda _project_id: False)

    orchestrator.on_flag_found(project_id)

    assert orchestrator.lifecycle.status(project_id) == "solved"
    assert stopped == [project_id]
    assert dispatched == [True]
    assert project_event(state, project_id, "foundation_closed")
    with state.db.connect() as connection:
        jobs = connection.execute(
            "SELECT kind FROM postprocess_jobs WHERE project_id = %s", (project_id,)
        ).fetchall()
    assert {row["kind"] for row in jobs} == {"writeup", "memory", "archive"}


@pytest.mark.postgres
def test_commit_solved_accepts_the_flag_and_fans_out_postprocess(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state)
    stopped, dispatched = capture_close_out(orchestrator, monkeypatch)

    orchestrator._commit_solved(project_id, "flag{direct}", source="operator")

    row = project_row(state, project_id)
    assert row["status"] == "solved"
    assert row["flag"] == "flag{direct}"
    assert row["runtime_phase"] == "solved"
    assert stopped == [project_id]
    assert dispatched == [True]
    assert project_event(state, project_id, "solved")
    with state.db.connect() as connection:
        broadcasts = project_store.list_broadcasts(connection)
        jobs = connection.execute(
            "SELECT kind FROM postprocess_jobs WHERE project_id = %s", (project_id,)
        ).fetchall()
    assert [broadcast.project_id for broadcast in broadcasts] == [project_id]
    assert {job["kind"] for job in jobs} == {"writeup", "memory", "archive"}


@pytest.mark.postgres
def test_judge_pending_submissions_promotes_a_correct_verdict(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state, platform="ret2shell", external_id="7", status="flag_found")
    submission_id = add_submission(state, project_id, "flag{good}", "pending")
    client = _FakePlatformClient({"solved": True, "result": "accepted"})
    orchestrator.state.platform_clients = {"ret2shell": client}
    capture_close_out(orchestrator, monkeypatch)

    orchestrator._judge_pending_submissions(project_id)

    assert client.calls == [(7, "flag{good}")]
    # The accepted verdict inserts the verified row and supersedes the pending
    # candidate that asked for it; the project itself is now solved.
    assert submission_row(state, project_id, submission_id)["status"] == "superseded"
    with state.db.connect() as connection:
        verified = connection.execute(
            "SELECT status FROM flag_submissions WHERE project_id = %s AND normalized_flag = %s",
            (project_id, "flag{good}"),
        ).fetchall()
    assert {row["status"] for row in verified} == {"superseded", "verified"}
    assert project_row(state, project_id)["status"] == "solved"


@pytest.mark.postgres
def test_judge_pending_submissions_rejects_a_wrong_verdict_and_resumes(state):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state, platform="ret2shell", external_id="9", status="flag_found")
    submission_id = add_submission(state, project_id, "flag{wrong}", "pending")
    client = _FakePlatformClient({"solved": False, "result": "rejected: no match"})
    orchestrator.state.platform_clients = {"ret2shell": client}

    orchestrator._judge_pending_submissions(project_id)

    submission = submission_row(state, project_id, submission_id)
    assert submission["status"] == "rejected"
    assert submission["error"] == "rejected: no match"
    assert project_event(state, project_id, "platform_flag_rejected")
    assert project_event(state, project_id, "platform_verdict_resumed")
    assert orchestrator.lifecycle.status(project_id) == "running"
    assert orchestrator.runtime_status(project_id)["phase"] == "running"
    assert any("platform rejected flag" in memory.title for memory in state.memory.all())


@pytest.mark.postgres
def test_judge_pending_submissions_retries_unknown_then_gives_up(state):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state, platform="ret2shell", external_id="11", status="flag_found")
    submission_id = add_submission(state, project_id, "flag{maybe}", "pending")
    client = _FakePlatformClient({"solved": None})
    orchestrator.state.platform_clients = {"ret2shell": client}

    orchestrator._judge_pending_submissions(project_id)
    submission = submission_row(state, project_id, submission_id)
    assert submission["status"] == "pending"
    assert "did not answer" in submission["error"]
    assert len(project_event(state, project_id, "platform_verdict_retry_deferred")) == 1

    orchestrator._judge_pending_submissions(project_id)
    orchestrator._judge_pending_submissions(project_id)

    submission = submission_row(state, project_id, submission_id)
    assert submission["status"] == "error"
    assert len(client.calls) == 3
    assert project_event(state, project_id, "platform_verdict_resumed")
    assert orchestrator._verdict_unknown_attempts == {}
    assert orchestrator.lifecycle.status(project_id) == "running"


@pytest.mark.postgres
def test_judge_pending_submissions_defers_without_a_client_and_reconciles(state):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state, platform="ret2shell", external_id="5", status="flag_found")
    add_submission(state, project_id, "flag{pending}", "pending")
    orchestrator.state.platform_clients = {}
    orchestrator._judge_pending_submissions(project_id)
    assert project_event(state, project_id, "platform_verdict_deferred")

    stale = create_project(state, platform="ret2shell", external_id="6", status="flag_found")
    add_submission(state, stale, "flag{stale}", "unknown")
    client = _FakePlatformClient({"solved": True})
    orchestrator.state.platform_clients = {"ret2shell": client}
    orchestrator._judge_pending_submissions(stale)
    assert project_event(state, stale, "platform_verdict_needs_reconciliation")
    assert client.calls == []


@pytest.mark.postgres
def test_run_platform_verdict_marks_judging_rows_unknown_on_crash(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state, platform="ret2shell", external_id="5")
    submission_id = add_submission(state, project_id, "flag{stuck}", "judging")

    def explode(_project_id):
        raise RuntimeError("judge exploded")

    monkeypatch.setattr(orchestrator, "_judge_pending_submissions", explode)
    with orchestrator._lock:
        orchestrator._completing.add(project_id)
    orchestrator._run_platform_verdict(project_id)

    assert submission_row(state, project_id, submission_id)["status"] == "unknown"
    crashed = project_event(state, project_id, "platform_verdict_crashed")
    assert crashed and crashed[0]["error"] == "RuntimeError: judge exploded"
    assert project_id not in orchestrator._completing


@pytest.mark.postgres
def test_reject_submission_records_the_lesson_and_the_disproof(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state)
    add_submission(state, project_id, "flag{first}", "rejected")
    submission_id = add_submission(state, project_id, "flag{second}", "pending")

    def memory_down(*args, **kwargs):
        raise RuntimeError("memory backend down")

    monkeypatch.setattr(state.memory, "add", memory_down)
    orchestrator._reject_submission(
        project_id,
        project_row(state, project_id),
        {"id": submission_id, "normalized_flag": "flag{second}"},
        "rejected by judge",
    )

    submission = submission_row(state, project_id, submission_id)
    assert submission["status"] == "rejected"
    assert submission["error"] == "rejected by judge"
    disproved = project_event(state, project_id, "flag_claim_disproved")
    assert disproved and disproved[0]["rejected"] == 2
    failed = project_event(state, project_id, "rejected_flag_memory_failed")
    assert failed and failed[0]["error"] == "RuntimeError: memory backend down"


@pytest.mark.postgres
def test_resume_after_verdict_restores_running_only_from_flag_found(state):
    orchestrator = make_orchestrator(state)
    running = create_project(state)
    orchestrator._resume_after_verdict(running, reason="nothing pending")
    assert project_event(state, running, "platform_verdict_resumed") == []

    waiting = create_project(state, status="flag_found")
    orchestrator._resume_after_verdict(waiting, reason="nothing pending")
    assert orchestrator.lifecycle.status(waiting) == "running"
    assert orchestrator.runtime_status(waiting)["phase"] == "running"
    resumed = project_event(state, waiting, "platform_verdict_resumed")
    assert resumed and resumed[0]["reason"] == "nothing pending"


def test_prepare_postprocess_job_selects_by_kind():
    orchestrator = Orchestrator.__new__(Orchestrator)
    orchestrator.diamond = SimpleNamespace(
        generate_wp_content=lambda project_id: (f"# {project_id}", "flag{x}")
    )

    writeup = SimpleNamespace(kind="writeup", project_id="proj_001")
    assert orchestrator._prepare_postprocess_job(writeup) == ("# proj_001", "flag{x}")
    for kind in ("memory", "archive"):
        assert orchestrator._prepare_postprocess_job(
            SimpleNamespace(kind=kind, project_id="proj_001")
        ) is None
    with pytest.raises(ValueError, match="unknown postprocess job kind"):
        orchestrator._prepare_postprocess_job(SimpleNamespace(kind="mystery", project_id="proj_001"))


def _single_writeup_job(state, project_id):
    with state.db.connect() as connection:
        enqueue_postprocess(connection, project_id)
        connection.execute(
            "DELETE FROM postprocess_jobs WHERE project_id = %s AND kind <> 'writeup'",
            (project_id,),
        )


@pytest.mark.postgres
def test_drain_postprocess_fails_jobs_whose_preparation_raises(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state, status="solved")
    _single_writeup_job(state, project_id)
    with state.db.connect() as connection:
        enqueue_postprocess(connection, project_id)

    def cannot_prepare(_job):
        raise RuntimeError("cannot prepare")

    monkeypatch.setattr(orchestrator, "_prepare_postprocess_job", cannot_prepare)
    orchestrator._drain_postprocess_jobs()

    with state.db.connect() as connection:
        rows = {
            row["kind"]: row
            for row in connection.execute(
                "SELECT kind, status, last_error FROM postprocess_jobs WHERE project_id = %s",
                (project_id,),
            ).fetchall()
        }
    assert rows["writeup"]["status"] == "retry"
    assert rows["memory"]["status"] == "retry"
    assert rows["archive"]["status"] == "pending"
    assert rows["writeup"]["last_error"] == "RuntimeError: cannot prepare"
    failed = project_event(state, project_id, "writeup_postprocess_failed")
    assert failed and failed[0]["attempt"] == 1


@pytest.mark.postgres
def test_drain_postprocess_discards_a_result_when_the_lease_is_lost(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state, status="solved")
    _single_writeup_job(state, project_id)

    def lose_lease(_job, _stop, lost):
        lost.set()

    monkeypatch.setattr(orchestrator, "_heartbeat_postprocess_job", lose_lease)
    monkeypatch.setattr(orchestrator, "_prepare_postprocess_job", lambda _job: ("# ok", "flag{x}"))
    orchestrator._drain_postprocess_jobs()

    discarded = project_event(state, project_id, "postprocess_result_discarded")
    assert discarded and discarded[0]["stage"] == "prepare"
    assert discarded[0]["kind"] == "writeup"


@pytest.mark.postgres
def test_drain_postprocess_retries_a_failed_commit(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state, status="solved")
    _single_writeup_job(state, project_id)

    monkeypatch.setattr(orchestrator, "_prepare_postprocess_job", lambda _job: ("# ok", "flag{x}"))

    def explode(_job, _prepared):
        raise RuntimeError("commit exploded")

    monkeypatch.setattr(orchestrator, "_commit_postprocess_job", explode)
    orchestrator._drain_postprocess_jobs()

    failed = project_event(state, project_id, "writeup_postprocess_failed")
    assert failed and failed[0]["error"] == "RuntimeError: commit exploded"


@pytest.mark.postgres
def test_drain_postprocess_discards_a_commit_after_lease_loss(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state, status="solved")
    _single_writeup_job(state, project_id)

    monkeypatch.setattr(orchestrator, "_prepare_postprocess_job", lambda _job: ("# ok", "flag{x}"))

    def lose_lease(_job, _prepared):
        raise PostprocessLeaseLost("lease went away")

    monkeypatch.setattr(orchestrator, "_commit_postprocess_job", lose_lease)
    orchestrator._drain_postprocess_jobs()

    discarded = project_event(state, project_id, "postprocess_result_discarded")
    assert discarded and discarded[0]["stage"] == "commit"


@pytest.mark.postgres
def test_commit_postprocess_job_refuses_an_expired_lease(state):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state, status="solved")
    with state.db.connect() as connection:
        enqueue_postprocess(connection, project_id)
        connection.execute(
            "UPDATE postprocess_jobs SET status = 'completed' WHERE project_id = %s AND kind = 'writeup'",
            (project_id,),
        )
        job = claim_next_job(connection, "stale-worker")
    assert job is not None and job.kind == "memory"
    with state.db.connect() as connection:
        connection.execute(
            "UPDATE postprocess_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
            (job.id,),
        )

    with pytest.raises(PostprocessLeaseLost):
        orchestrator._commit_postprocess_job(job, None)


@pytest.mark.postgres
def test_commit_postprocess_job_rejects_an_unknown_kind(state):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state, status="solved")
    with state.db.connect() as connection:
        enqueue_postprocess(connection, project_id)
        job = claim_next_job(connection, "test-worker")
    assert job is not None
    bogus = PostprocessJob(
        id=job.id,
        project_id=job.project_id,
        kind="mystery",
        attempts=job.attempts,
        lease_token=job.lease_token,
    )

    with pytest.raises(ValueError, match="unknown postprocess job kind"):
        orchestrator._commit_postprocess_job(bogus, None)


@pytest.mark.postgres
def test_dispatch_postprocess_coalesces_the_worker_future(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    submitted = []

    def capture(submit, *args):
        submitted.append(submit)
        return Future()

    monkeypatch.setattr(orchestrator.executor, "submit", capture)
    orchestrator._dispatch_postprocess()
    orchestrator._dispatch_postprocess()
    assert len(submitted) == 1

    orchestrator._postprocess_future.set_result(None)
    orchestrator._dispatch_postprocess()
    assert len(submitted) == 2

    orchestrator._stop.set()
    orchestrator._dispatch_postprocess()
    assert len(submitted) == 2


@pytest.mark.postgres
def test_postprocess_heartbeat_marks_a_lost_lease(state):
    orchestrator = make_orchestrator(state)
    orchestrator._POSTPROCESS_LEASE_SECONDS = 3
    project_id = create_project(state, status="solved")
    _single_writeup_job(state, project_id)
    with state.db.connect() as connection:
        job = claim_next_job(connection, "heartbeat-worker")
    assert job is not None
    with state.db.connect() as connection:
        connection.execute(
            "UPDATE postprocess_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
            (job.id,),
        )

    stop = threading.Event()
    lost = threading.Event()
    heartbeat = threading.Thread(
        target=orchestrator._heartbeat_postprocess_job,
        args=(job, stop, lost),
        daemon=True,
    )
    heartbeat.start()
    try:
        assert lost.wait(5)
    finally:
        stop.set()
        heartbeat.join(5)
    assert lost.is_set()
    assert not heartbeat.is_alive()


@pytest.mark.postgres
def test_runtime_status_and_category_read_the_project_row(state):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state)

    assert orchestrator.runtime_status(project_id) == {
        "project_id": project_id,
        "status": "running",
        "phase": "idle",
        "error": None,
    }
    assert orchestrator._category(project_id) == "web"
    assert orchestrator._category("proj_missing") == "misc"

    orchestrator._set_runtime_phase(project_id, "workspace")
    orchestrator._set_runtime_phase(project_id, "workspace")
    assert orchestrator.runtime_status(project_id)["phase"] == "workspace"
    assert len(project_event(state, project_id, "project_runtime_phase")) == 1

    with pytest.raises(ValueError, match="project not found"):
        orchestrator.runtime_status("proj_missing")


@pytest.mark.postgres
def test_platform_observation_never_breaks_the_verdict_worker(state, monkeypatch):
    orchestrator = make_orchestrator(state)
    project_id = create_project(state, platform="ret2shell", external_id="7")
    submission = {"id": 1, "normalized_flag": "flag{x}"}

    def ledger_down(*args, **kwargs):
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(ledger, "platform_receipt", ledger_down)
    # A failed observation must degrade quietly: the judge already answered and
    # the verdict worker still has to continue with the next candidate.
    orchestrator._record_platform_observation(
        project_id, submission, platform="ret2shell", status="correct", complete=True
    )


