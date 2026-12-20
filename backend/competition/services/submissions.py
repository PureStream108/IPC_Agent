from __future__ import annotations

from contextlib import suppress

from backend.competition.services.support import (
    _recovery_logger,
)
from backend.competition.store import CompetitionConflict
from backend.core.flag_stats import account_for_project
from backend.core.ipc import accept_verified_flag


class CompetitionSubmissionsMixin:
    """Candidate submission, platform reconciliation and verified closeout.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def submit_candidate(
        self, run_id: str, challenge_id: str, session_id: str,
        flag: str, evidence: str, generation: int,
    ) -> dict:
        assignment = next(
            (
                item for item in self.store.assignments(run_id, active_only=True)
                if item["challenge_id"] == challenge_id
                and item["session_id"] == session_id
                and item["role"] != "wp"
            ),
            None,
        )
        if assignment is None:
            raise CompetitionConflict("session has no active assignment for this challenge")
        queued = self.store.queue_candidate(
            assignment, flag, evidence, generation
        )
        self.store.append_run_event(
            run_id, "submission.queued",
            {"challenge_id": challenge_id, "submission_id": queued["id"]},
        )
        self.wake()
        return queued

    def _process_submissions(self, run: dict, *, allow_new: bool = True) -> None:
        platform = self._platform_for_run(run)
        self._ingest_project_candidates(run)
        with self.state.db.connect() as connection:
            closeout_rows = connection.execute(
                """SELECT s.*,c.external_id,c.project_id FROM competition_submissions s
                   JOIN competition_challenges c ON c.id=s.challenge_id
                   LEFT JOIN projects p ON p.id=c.project_id
                   WHERE s.run_id=%s AND s.status='correct' AND p.id IS NOT NULL
                     AND COALESCE((s.verdict->>'challenge_complete')::boolean, true)
                     AND (p.status IS DISTINCT FROM 'solved'
                          OR EXISTS (SELECT 1 FROM competition_assignments a
                                     WHERE a.challenge_id=c.id AND a.released_at IS NULL))
                   ORDER BY s.created_at""",
                (run["id"],),
            ).fetchall()
        for submission in closeout_rows:
            challenge = next(
                item for item in self.store.challenges(run["id"])
                if item["id"] == submission["challenge_id"]
            )
            self._on_correct(run, challenge, submission["candidate"])
        with self.state.db.connect() as connection:
            unresolved = connection.execute(
                """SELECT s.*,c.external_id FROM competition_submissions s
                   JOIN competition_challenges c ON c.id=s.challenge_id
                   WHERE s.run_id=%s AND s.status IN ('pending','unknown')
                   AND s.platform_submission_id IS NOT NULL ORDER BY s.created_at""",
                (run["id"],),
            ).fetchall()
        for submission in unresolved:
            try:
                result = platform.query(
                    submission["external_id"], submission["platform_submission_id"]
                )
            except Exception:
                _recovery_logger.debug('Error handled in _process_submissions', exc_info=True)
                continue
            finished = self.store.finish_submission(submission["id"], result)
            self.store.append_run_event(
                run["id"], "submission.verdict",
                {"challenge_id": submission["challenge_id"], "submission_id": submission["id"],
                 "verdict": finished["status"], "source": "query"},
            )
            if finished["status"] == "correct" and (finished.get("verdict") or {}).get("challenge_complete", True):
                challenge = next(
                    item for item in self.store.challenges(run["id"])
                    if item["id"] == submission["challenge_id"]
                )
                self._on_correct(run, challenge, submission["candidate"])
            elif finished["status"] in {"wrong", "rejected"}:
                challenge = next(
                    item for item in self.store.challenges(run["id"])
                    if item["id"] == submission["challenge_id"]
                )
                self._mark_project_candidate(
                    challenge, submission["candidate"], "rejected"
                )
                self._handle_wrong_verdict(
                    run, challenge, submission, finished,
                    reason="platform rejected candidate (queried)",
                )
        if not allow_new:
            return
        while not self._stop.is_set():
            submission = self.store.claim_submission(run["id"])
            if submission is None:
                break
            challenge = next(
                item for item in self.store.challenges(run["id"])
                if item["id"] == submission["challenge_id"]
            )
            try:
                result = platform.submit(challenge["external_id"], submission["candidate"])
            except Exception:
                _recovery_logger.debug('Error handled in _process_submissions', exc_info=True)
                result = {"verdict": "unknown"}
            finished = self.store.finish_submission(submission["id"], result)
            self.store.append_run_event(
                run["id"], "submission.verdict",
                {"challenge_id": challenge["id"], "submission_id": submission["id"],
                 "verdict": finished["status"]},
            )
            if finished["status"] == "correct" and (finished.get("verdict") or {}).get("challenge_complete", True):
                self._on_correct(run, challenge, submission["candidate"])
                self._mark_project_candidate(
                    challenge, submission["candidate"], "verified"
                )
            elif finished["status"] == "correct":
                self._mark_project_candidate(challenge, submission["candidate"], "verified")
                self.store.append_run_event(run["id"], "challenge.flag_progress",
                                            {"challenge_id": challenge["id"], "progress": finished.get("verdict")})
                orchestrator = self.state.orchestrator
                if challenge.get("project_id") and orchestrator is not None:
                    with suppress(Exception):
                        orchestrator._resume_after_verdict(challenge["project_id"], reason="flag accepted; remaining platform objectives are incomplete")
            elif finished["status"] in {"wrong", "rejected"}:
                self._mark_project_candidate(
                    challenge, submission["candidate"], "rejected"
                )
                self._handle_wrong_verdict(
                    run, challenge, submission, finished,
                    reason="platform rejected candidate",
                )
            elif finished["status"] in {"unknown", "auth_required"}:
                self._mark_project_candidate(
                    challenge, submission["candidate"], "unknown"
                )
            if finished["status"] in {"pending", "unknown", "auth_required"}:
                break

    _REVIEW_HINT_MAX_CANDIDATE = 200

    def _handle_wrong_verdict(
        self, run: dict, challenge: dict, submission: dict, finished: dict, *, reason: str
    ) -> None:
        """Resume a rejected challenge and leave a durable review direction.

        Competition challenges are judged only by the platform verdict.  A
        wrong/rejected FLAG is therefore the one point where the team must go
        back and re-verify the target, the FLAG format/location and its
        evidence.  The review is recorded as an operator hint in the
        foundation ledger (read by the next Member context) and as a
        competition plan direction (shown in the plan ledger); neither
        replaces or pre-empts the platform verdict.
        """
        project_id = challenge.get("project_id")
        if not project_id:
            return
        orchestrator = self.state.orchestrator
        if orchestrator is not None:
            with suppress(Exception):
                orchestrator._resume_after_verdict(project_id, reason=reason)
        try:
            self._record_competition_review(
                run, challenge, submission, finished, reason=reason
            )
        except Exception as exc:
            _recovery_logger.debug(
                "Error handled in _record_competition_review", exc_info=True
            )
            with suppress(Exception):
                self.store.append_run_event(
                    run["id"], "competition_review_failed",
                    {"challenge_id": challenge["id"],
                     "error": f"{type(exc).__name__}: {exc}"[:300]},
                )

    def _record_competition_review(
        self, run: dict, challenge: dict, submission: dict, finished: dict, *, reason: str
    ) -> dict | None:
        from backend.foundation import store as foundation_store
        from backend.foundation.models import OBS_OPERATOR_HINT, SOURCE_OPERATOR

        project_id = str(challenge.get("project_id") or "")
        if not project_id:
            return None
        candidate = str(submission.get("candidate") or "").strip()
        submission_id = str(submission.get("id") or "")
        verdict = str(finished.get("status") or "wrong")
        with self.state.db.connect() as connection:
            row = connection.execute(
                "SELECT wrong_count FROM competition_challenges WHERE id=%s",
                (challenge["id"],),
            ).fetchone()
        wrong_count = int(row["wrong_count"] or 0) if row else 0
        shown = candidate[: self._REVIEW_HINT_MAX_CANDIDATE] or "(empty)"
        rejected_label = "被拒" if verdict == "rejected" else "错误"
        hint = (
            "【平台判错 · FLAG 复核】\n"
            f"平台判定本次提交的 FLAG {rejected_label}（第 {max(1, wrong_count)} 次判错；"
            f"候选：{shown}）。\n"
            "这是需要额外复核目标的场合：请先重新核实题目要求的目标、FLAG 的格式/位置"
            "与证据来源，确认此前哪一步推断有误，再产出新的候选；不要重复提交已被"
            "拒绝的值（同一候选再次提交会被直接拒绝）。"
        )
        direction = (
            "平台判错：停止沿用被拒候选，复核目标要求、FLAG 格式/位置与证据来源，"
            "复核通过后提交新的候选"
        )
        with self.state.db.connect() as connection:
            foundation_store.record(
                connection,
                project_id,
                kind=OBS_OPERATOR_HINT,
                source_kind=SOURCE_OPERATOR,
                source_ref="platform-verdict",
                payload={"content": hint, "creator": "platform-verdict"},
                dedupe_key=f"competition_review:{challenge['id']}:{submission_id}",
            )
        plan = self.store.append_plan(
            run["id"],
            challenge["id"],
            source="policy",
            diagnosis=f"平台判错（{verdict}）第 {max(1, wrong_count)} 次 · FLAG 复核",
            directions=[direction],
            evidence={
                "review": "wrong_flag",
                "verdict": verdict,
                "submission_id": submission_id,
                "wrong_count": wrong_count,
                "reason": reason,
            },
        )
        self.store.append_run_event(
            run["id"], "competition_review_triggered",
            {
                "challenge_id": challenge["id"],
                "project_id": project_id,
                "submission_id": submission_id,
                "verdict": verdict,
                "wrong_count": wrong_count,
                "plan_id": (plan or {}).get("id"),
                "reason": reason,
            },
        )
        return plan

    def _ingest_project_candidates(self, run: dict) -> None:
        with self.state.db.connect() as connection:
            rows = connection.execute(
                """SELECT f.id,f.normalized_flag,f.evidence_artifact,f.source,c.id AS challenge_id
                   FROM flag_submissions f
                   JOIN competition_challenges c ON c.project_id=f.project_id
                   JOIN competition_run_challenges rc ON rc.challenge_id=c.id
                   WHERE rc.run_id=%s AND f.status='pending'
                   ORDER BY f.id""",
                (run["id"],),
            ).fetchall()
        from backend.competition.dispatch_mode import run_dispatch_mode

        unseated = run_dispatch_mode(run) == "pentest"
        for row in rows:
            try:
                self.store.queue_recovered_candidate(
                    run["id"], row["challenge_id"], row["normalized_flag"],
                    row.get("evidence_artifact") or "candidate produced by the assigned Member session",
                    source=str(row.get("source") or ""), unseated=unseated,
                )
            except CompetitionConflict:
                continue

    def _mark_project_candidate(self, challenge: dict, flag: str, status: str) -> None:
        project_id = challenge.get("project_id")
        if not project_id:
            return
        account = None
        with self.state.db.connect() as connection:
            connection.execute(
                """UPDATE flag_submissions SET status=%s,
                   verified_at=CASE WHEN %s='verified' THEN now() ELSE verified_at END
                   WHERE project_id=%s AND normalized_flag=%s
                   AND status IN ('pending','judging','unknown','error')""",
                (status, status, project_id, flag.strip()),
            )
            if status == "rejected":
                account = account_for_project(connection, project_id)
            if account is not None and account.disproves_claim():
                self.state.logger.project(
                    "flag_claim_disproved",
                    project_id,
                    verified=account.verified,
                    rejected=account.rejected,
                    rejected_values=list(account.rejected_values),
                )

    def _on_correct(self, run: dict, challenge: dict, flag: str) -> None:
        with self.state.db.connect() as connection:
            partial = connection.execute(
                """SELECT verdict FROM competition_submissions WHERE run_id=%s AND challenge_id=%s
                   AND candidate=%s AND status='correct' ORDER BY created_at DESC LIMIT 1""",
                (run["id"], challenge["id"], flag),
            ).fetchone()
        if partial and (partial.get("verdict") or {}).get("challenge_complete") is False:
            return
        project_id = challenge.get("project_id")
        orchestrator = self.state.orchestrator
        if project_id:
            try:
                with self.state.db.connect() as connection:
                    self.store._lock(connection, run["id"])
                    connection.execute("SELECT id FROM projects WHERE id=%s FOR UPDATE", (project_id,))
                    from backend.foundation import ledger

                    ledger.platform_receipt(
                        connection,
                        project_id,
                        candidate=flag,
                        status="correct",
                        complete=True,
                        source=f"competition:{run['workflow_id']}",
                        receipt_id=f"{run['id']}:{challenge['id']}:{flag[:12]}",
                    )
                    accept_verified_flag(
                        connection, project_id, flag,
                        source=f"competition:{run['workflow_id']}",
                    )
                    from backend.core.postprocess_store import (
                        enqueue_postprocess,
                    )

                    enqueue_postprocess(connection, project_id)
                    self.store.finalize_correct_challenge(connection, run["id"], challenge["id"])
            except Exception as exc:
                _recovery_logger.debug('Error handled in _on_correct', exc_info=True)
                self.store.append_run_event(
                    run["id"], "challenge.closeout_failed",
                    {"challenge_id": challenge["id"], "error": str(exc)},
                )
                with suppress(Exception):
                    current = self.store.get_run(run["id"])
                    if current["status"] == "running":
                        self.store.transition_run(
                            run["id"], "blocked", revision=current["revision"]
                        )
                return
            if orchestrator is not None:
                with suppress(Exception):
                    orchestrator.stop_project(project_id)
            self._release_project_engine(project_id)
        for assignment in self.store.assignments(run["id"], active_only=True):
            if assignment["challenge_id"] == challenge["id"] and assignment["role"] != "wp":
                self.store.release(
                    assignment["id"], assignment["lease_owner"], assignment["epoch"]
                )
        if self._instance_ready(challenge["id"]):
            self._submit_stop(run, challenge)
        self._prestart_lookahead(run)
