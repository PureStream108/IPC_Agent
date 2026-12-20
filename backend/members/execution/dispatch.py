from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from backend.projects import store as project_store
from backend.core.ipc import FlagAlreadyRejected
from backend.foundation import ledger as foundation_ledger
from backend.mcp.mcp_client import MCPRegistrySession
from backend.members.adapters import MemberAction
from backend.members.execution.support import (
    MCP_OUTPUT_BUDGET,
    MEMORY_GET_BUDGET,
    DispatchResult,
    SolveResult,
    _recovery_logger,
)
from backend.memory.memory_search import preview as mem_preview, search as mem_search
from backend.sandbox.guard import command_guard
from backend.sandbox.output import clip


_NET_REASON_LINE_RE = re.compile(r"^(\s*)NET_REASON\s*:\s*([A-Za-z]+)\s*[;,]?\s*(.*)$")
_NET_REASON_LABELS = frozenset({"cve", "docs", "dependency", "fingerprint"})


def _neutralize_net_reason_lines(command: str) -> str:
    """Turn the prompt-mandated ``NET_REASON: <label>`` prefix into a shell no-op.

    The contract asks the model to prefix every network command with a NET_REASON
    line.  Written bare, bash tries to run ``NET_REASON:`` as a command; the
    resulting ``command not found`` was then misread as a missing CLI tool.
    """
    changed = False
    out: list[str] = []
    for line in command.split("\n"):
        match = _NET_REASON_LINE_RE.match(line)
        if match:
            indent, label, rest = match.group(1), match.group(2), match.group(3)
            if label.lower() in _NET_REASON_LABELS:
                line = indent + ": NET_REASON: " + label + ("; " + rest if rest else "")
                changed = True
        out.append(line)
    return "\n".join(out) if changed else command


class MemberDispatchMixin:
    """Tool-result contract and dispatch of model actions to domain operations.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    @staticmethod
    def _tool_result(
        *, ok: bool, text: str, exit_code: int | None = None,
        timed_out: bool = False, truncated: bool = False,
        artifact: str | None = None, error_code: str = "", hint: str = "",
    ) -> dict[str, Any]:
        return {
            "ok": ok,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "truncated": truncated,
            "artifact": artifact,
            "error_code": error_code,
            "hint": hint,
            "text": text,
        }

    @classmethod
    def _tool_result_suffix(cls, result: dict[str, Any]) -> str:
        payload: dict[str, Any] = {"ok": bool(result.get("ok"))}
        for key in cls.TOOL_RESULT_KEYS[1:]:
            value = result.get(key)
            if value not in (None, "", False):
                payload[key] = value
        return "\n[tool_result] " + json.dumps(payload, ensure_ascii=False)

    @classmethod
    def _needs_tool_result(cls, result: dict[str, Any]) -> bool:
        return bool(
            not result.get("ok") or result.get("truncated") or result.get("timed_out")
        )

    @staticmethod
    def _first_artifact_path(artifacts: Any) -> str | None:
        if not isinstance(artifacts, dict):
            return None
        for stream in ("stdout", "stderr"):
            entry = artifacts.get(stream)
            if isinstance(entry, dict) and entry.get("path"):
                return str(entry["path"])
        return None

    async def _dispatch(self, project_id, intent_id, category, action, step, mcp_session, *, allow_intent):
        """Enforce tightened bindings before any command reaches the executor."""
        from backend.competition.plans import repeated_bindings

        self._plan_steps = max(getattr(self, "_plan_steps", 0), step)
        d = self.deps
        assignment = getattr(d, "competition_assignment", None)
        if assignment is not None:
            if action.kind in {"memory", "memory_get"} or (
                action.kind == "tool" and str(action.args.get("server", "")).lower() == "memory"
                and action.args.get("tool") != "memory_catalog"
            ):
                return DispatchResult(invalid_action=True, observation="Cross-run memory is available to the scheduler only.")
            if callable(getattr(d.competition_store, "active_plans", None)):
                plans = await asyncio.to_thread(d.competition_store.active_plans, assignment["challenge_id"])
                for plan in plans:
                    repeats = repeated_bindings(action.kind, action.args, plan.get("ban_repeats") or [])
                    self._plan_repeats.update(repeats)
                    if repeats and plan.get("misses", 0) > 0:
                        return DispatchResult(invalid_action=True, observation="【约束】禁止重复：" + "；".join(repeats))
        dispatched = await self._dispatch_action(project_id, intent_id, category, action, step, mcp_session, allow_intent=allow_intent)
        if dispatched.graph_action in {"fact", "conclude", "flag", "pentest"}:
            self._plan_graph_actions = True
        return dispatched

    def _dispatch_worker_action(self, project_id: str, kind: str, args: dict[str, Any]) -> DispatchResult:
        from backend.workers.models import StateConflict
        from backend.workers import projector

        d = self.deps
        service = getattr(d, "worker_service", None)
        slot = getattr(d, "worker_slot", None)
        if service is None or slot is None:
            return DispatchResult(invalid_action=True, observation="worker state tools require an active worker turn")
        slot = int(slot)
        try:
            state = service.get_state(project_id, slot)
            generation = state.generation
            if kind == "worker_state_get":
                from backend.foundation import controller as foundation_controller
                with d.db.connect() as conn:
                    foundation = foundation_controller.summary(conn, project_id, read_only=True)
                    projected = projector.get_state(conn, project_id)
                inbox = service.inbox(project_id, slot)
                payload = {
                    "worker": state.as_dict(), "foundation": foundation, "state": projected,
                    "inbox": inbox, "outcomes": service.outcomes(project_id, worker_id=state.worker_id, limit=20),
                }
                return DispatchResult(observation=json.dumps(payload, ensure_ascii=False, default=str))
            if kind == "worker_state_transition":
                target = str(args.get("target") or "").upper()
                if "expected_revision" not in args:
                    raise ValueError("expected_revision is required from worker_state_get")
                updated = service.transition(
                    project_id, slot, generation, target,
                    expected_revision=int(args["expected_revision"]), artifact=args.get("artifact"),
                    candidates=args.get("candidates"), plan=args.get("plan"),
                    focus_question=args.get("focus_question"), next_action=args.get("next_action"),
                    exit_conditions=args.get("exit_conditions"),
                )
                return DispatchResult(observation=json.dumps({"worker": updated.as_dict()}, ensure_ascii=False, default=str))
            if kind == "worker_state_focus":
                if "expected_revision" not in args:
                    raise ValueError("expected_revision is required from worker_state_get")
                updated = service.set_focus(
                    project_id, slot, generation, expected_revision=int(args["expected_revision"]),
                    focus_question=args.get("focus_question"), next_action=args.get("next_action"),
                    exit_conditions=args.get("exit_conditions"), candidates=args.get("candidates"),
                    plan=args.get("plan"),
                )
                return DispatchResult(observation=json.dumps({"worker": updated.as_dict()}, ensure_ascii=False, default=str))
            if kind == "worker_state_status":
                if "expected_revision" not in args:
                    raise ValueError("expected_revision is required from worker_state_get")
                updated = service.set_status(
                    project_id, slot, generation, str(args.get("status") or ""),
                    expected_revision=int(args["expected_revision"]), reason=str(args.get("reason") or ""),
                )
                return DispatchResult(observation=json.dumps({"worker": updated.as_dict()}, ensure_ascii=False, default=str))
            if kind == "worker_attempt_record":
                import hashlib
                question = str(args.get("question") or "")
                method = str(args.get("method") or "")
                result = str(args.get("result") or "")
                conclusion = str(args.get("conclusion") or "")
                dedupe = str(args.get("dedupe_key") or "").strip()
                if not dedupe:
                    raw = json.dumps([question, method, result, conclusion], ensure_ascii=False)
                    dedupe = "attempt:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
                with d.db.connect() as conn:
                    attempt_id = projector.record_attempt(
                        conn, project_id, state.worker_id, slot,
                        question=question, method=method, result=result, conclusion=conclusion,
                        evidence_refs=args.get("evidence_refs"), state_refs=args.get("state_refs") or (),
                        dedupe_key=dedupe,
                    )
                    projected = projector.refresh_state(conn, project_id) if attempt_id is not None else projector.get_state(conn, project_id)
                return DispatchResult(observation=json.dumps({"attempt_id": attempt_id, "duplicate": attempt_id is None, "state": projected}, ensure_ascii=False, default=str))
            if kind == "worker_work_claim":
                claimed = service.claim_work(project_id, slot, generation, work_id=int(args["work_id"]) if args.get("work_id") is not None else None)
                if claimed.get("already_held") and not claimed.get("lease_token"):
                    live = service.current_lease(project_id, slot)
                    claimed = {**claimed, "lease_owner": live.get("lease_owner"), "lease_token": live.get("lease_token")}
                d.lease_owner = claimed.get("lease_owner")
                d.lease_token = claimed.get("lease_token")
                return DispatchResult(observation=json.dumps(claimed, ensure_ascii=False, default=str))
            if kind == "worker_work_release":
                updated = service.release_work(project_id, slot, generation)
                d.lease_token = None
                d.lease_owner = None
                return DispatchResult(observation=json.dumps({"worker": updated.as_dict()}, ensure_ascii=False, default=str))
            if kind == "worker_work_heartbeat":
                alive = service.heartbeat_work(project_id, slot, generation)
                if not alive:
                    d.lease_token = None
                    d.lease_owner = None
                return DispatchResult(observation=json.dumps({"ok": alive}, ensure_ascii=False))
            if kind == "worker_brief_decide":
                expected = args.get("expected_revision")
                updated = service.decide_brief(
                    project_id, slot, generation, int(args.get("inbox_id") or 0), decision=str(args.get("decision") or ""),
                    reason=str(args.get("reason") or ""),
                    expected_revision=int(expected) if expected is not None else None,
                    initial_question=args.get("initial_question"), next_action=args.get("next_action"),
                )
                return DispatchResult(observation=json.dumps({"worker": updated.as_dict()}, ensure_ascii=False, default=str))
            return DispatchResult(invalid_action=True, observation=f"unknown worker state tool: {kind}")
        except (ValueError, StateConflict, KeyError) as exc:
            fresh = service.get_state(project_id, slot)
            return DispatchResult(observation=json.dumps({
                "error": str(exc), "worker": fresh.as_dict(),
                "hint": "The write was rejected. Read the current worker state; retry only with its new expected_revision and a legal phase transition.",
            }, ensure_ascii=False, default=str))

    async def _dispatch_action(        self,
        project_id,
        intent_id,
        category,
        action: MemberAction,
        step,
        mcp_session: MCPRegistrySession,
        *,
        allow_intent: bool,
    ) -> DispatchResult:
        d = self.deps
        kind = action.kind
        if kind == "skill_read":
            return await asyncio.to_thread(
                self._dispatch_skill_read, project_id, intent_id, category, action
            )
        if kind == "pentest_repair_tool":
            return await asyncio.to_thread(
                self._dispatch_repair, project_id, intent_id, category, action, step
            )
        if kind.startswith("worker_"):
            if category != "pentest" or getattr(d, "worker_slot", None) is None:
                return DispatchResult(invalid_action=True, observation="worker state tools require a worker turn on a pentest project")
            return await asyncio.to_thread(self._dispatch_worker_action, project_id, kind, action.args)
        if kind.startswith("pentest_"):
            from backend.pentest import store as pentest_store
            if category != "pentest":
                return DispatchResult(invalid_action=True, observation="pentest tools require a pentest project")
            try:
                from contextlib import nullcontext
                worker_slot = getattr(d, "worker_slot", None)
                worker_service = getattr(d, "worker_service", None)
                wstate = None
                worker_lease = None
                scope = nullcontext()
                if worker_slot is not None and worker_service is not None:
                    from backend.workers.attribution import worker_observation_scope
                    wstate = await asyncio.to_thread(worker_service.get_state, project_id, int(worker_slot))
                    worker_lease = dict(wstate.lease_state or {})
                    scope = worker_observation_scope(project_id, wstate.worker_id, int(worker_slot), wstate.generation)
                prepared_evidence = None
                if kind == "pentest_record_evidence" and d.evidence_dir is not None:
                    from backend.pentest.evidence import archive_pages
                    prepared_evidence = await asyncio.to_thread(archive_pages, d.sandbox.read_page,
                                                               action.args.get("path", ""), d.evidence_dir)
                with scope, d.db.connect() as conn:
                    if kind == "pentest_board":
                        board = pentest_store.snapshot(conn, project_id)
                        result = {**board, "records": board["records"][-100:], "events": board["events"][-20:]}
                    else:
                        assignment = d.competition_assignment or {}
                        actor_intent = intent_id
                        actor_owner = d.lease_owner
                        actor_token = d.lease_token
                        if worker_slot is not None and worker_service is not None:
                            actor_intent = str(wstate.current_work_id or "") if worker_lease else ""
                            actor_owner = worker_lease.get("lease_owner") if worker_lease else d.lease_owner
                            actor_token = worker_lease.get("lease_token") if worker_lease else None
                        actor = {"member": self.name, "intent_id": actor_intent, "lease_owner": actor_owner,
                                 "lease_token": actor_token, "assignment": assignment,
                                 "session_id": assignment.get("session_id"), "epoch": assignment.get("epoch"),
                                 "instance_generation": assignment.get("instance_generation")}
                        result = pentest_store.apply(conn, project_id, kind.removeprefix("pentest_"), {k: v for k, v in action.args.items() if k != "thought"},
                                                     actor=actor, read_artifact=(lambda _: prepared_evidence) if prepared_evidence is not None else d.sandbox.read_file)
                    status = project_store.get_project_row(conn, project_id)["status"]
                if wstate is not None and worker_service is not None:
                    try:
                        if kind == "pentest_record_coverage":
                            await asyncio.to_thread(worker_service.record_coverage_outcome, project_id, int(worker_slot), wstate.generation, str(result.get("id") or ""))
                        await asyncio.to_thread(worker_service.reconcile_outcomes, project_id, wstate.worker_id)
                    except Exception as exc:
                        d.logger.project("worker.outcome_sync_error", project_id, error=str(exc)[:500])
                text = json.dumps(result, ensure_ascii=False, default=str)
                d.logger.project("pentest.action", project_id, member=self.name, operation=kind, record_id=result.get("id"))
                if status == "completed":
                    return DispatchResult(result=SolveResult(status="completed", steps=step), graph_action="pentest", observation=text)
                return DispatchResult(graph_action="pentest", observation=text)
            except (ValueError, KeyError, OSError) as exc:
                message = str(exc)
                review_order_issue = (
                    "review a finding" in message
                    or "goal proof requires confirmed findings" in message
                )
                if review_order_issue:
                    # Trying to verify your own finding, or proving before the
                    # finding is confirmed, is a workflow-order mistake, not a
                    # dead-end action. Killing the seat for it costs the review
                    # round its whole context; explain instead and let it go on.
                    return DispatchResult(
                        invalid_action=False,
                        observation=(
                            f"{message} — this is a review-order step, not an invalid action: "
                            "use another work unit/member to verify the finding, or wait until "
                            "the finding is confirmed and then call pentest_prove_goal again."
                        ),
                    )
                return DispatchResult(invalid_action=True, observation=message)
        if kind == "bash":
            cmd = self._string_arg(action.args.get("command", ""))
            if not cmd.strip():
                d.logger.project(
                    "invalid_bash_action",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    keys=sorted(action.args),
                )
                text = "[invalid bash action omitted: missing non-empty `command`]"
                self._observe(text)
                return DispatchResult(invalid_action=True, observation=text)
            cmd = _neutralize_net_reason_lines(cmd)
            decision = command_guard.check(cmd, kind=kind, category=category)
            if decision.blocked:
                event = (
                    "host_path_command_blocked"
                    if decision.rule == "host_path"
                    else "command_guard_blocked"
                )
                d.logger.project(
                    event,
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    command=cmd[:2000],
                    reason=decision.reason,
                    rule=decision.rule,
                    category=decision.category,
                )
                text = f"[command blocked: {decision.reason}]"
                blocked = self._tool_result(
                    ok=False,
                    text=text,
                    error_code="DENIED_POLICY",
                    hint=(
                        "no command was executed; rewrite it so every path stays "
                        "inside the container"
                    ),
                )
                text += self._tool_result_suffix(blocked)
                self._observe(text)
                knowledge = (
                    ["host_path_command_blocked"]
                    if decision.rule == "host_path"
                    else [f"command_blocked:{decision.rule}"]
                )
                return DispatchResult(
                    invalid_action=True,
                    invalid_knowledge=knowledge,
                    observation=text,
                )
            if decision.warned:
                d.logger.project(
                    "member_command_warned",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    command=cmd[:2000],
                    reason=decision.reason,
                    rule=decision.rule,
                    category=decision.category,
                )
            res = await asyncio.to_thread(d.sandbox.exec, cmd, timeout=60)
            from backend.sandbox.output import preview_text

            missing_command = self._missing_command_from_result(cmd, res.stderr)
            budget = getattr(d.runtime, "tool_output_bytes", 16384)
            text = preview_text(f"$ {preview_text(cmd, 2048)}\n{res.stdout}\n{res.stderr}".strip(), budget)
            artifacts = getattr(res, "artifacts", {})
            artifact_path = self._first_artifact_path(artifacts)
            error_code = ""
            hint = ""
            if res.timed_out:
                error_code = "TIMEOUT"
                hint = "use job_start for work that needs more than 60 seconds"
            elif missing_command:
                error_code = "NOT_FOUND"
                hint = (
                    f"{missing_command} is not installed; use the install action "
                    "or pick an installed fallback from tools.txt"
                )
            elif res.exit_code not in (0, None):
                error_code = "COMMAND_FAILED"
            if artifact_path:
                hint = (hint + "; " if hint else "") + f"artifact_read {artifact_path}"
            result = self._tool_result(
                ok=res.ok, text=text, exit_code=res.exit_code,
                timed_out=res.timed_out, truncated=bool(artifact_path),
                artifact=artifact_path, error_code=error_code, hint=hint,
            )
            process = {"exit_code": res.exit_code, "timed_out": res.timed_out,
                       "duration_seconds": getattr(res, "duration_seconds", None),
                       "output_truncated": bool(artifacts), "artifacts": artifacts,
                       "error_code": error_code, "artifact": artifact_path,
                       "ok": res.ok}
            if artifacts:
                text += "\n[output artifacts] " + json.dumps(artifacts, ensure_ascii=False)
            if res.timed_out:
                text += "\nCommand timed out. Use job_start for work that requires more than 60 seconds."
            if self._needs_tool_result(result):
                text += self._tool_result_suffix(result)
            result["text"] = text
            self._observe(text)
            self._observe_webui_links(project_id, cmd, res.stdout, res.stderr)
            d.logger.tool(
                "bash",
                project_id,
                member=self.name,
                command=cmd,
                exit_code=res.exit_code,
                stdout=res.stdout[:4000],
                stderr=res.stderr[:4000],
                process=process,
            )
            if missing_command:
                knowledge = await asyncio.to_thread(
                    self._record_unavailable_cli, project_id, intent_id, missing_command
                )
                return DispatchResult(
                    invalid_action=True, invalid_knowledge=knowledge, observation=text
                )
            return DispatchResult(observation=text, process=process)
        if kind == "job_wait":
            service = self._jobs()
            if service is None:
                return DispatchResult(invalid_action=True, observation="job service unavailable")
            job_id = self._string_arg(action.args.get("job_id", ""))
            timeout = max(1, min(15, int(action.args.get("timeout", 5))))
            result = await asyncio.to_thread(service.wait, job_id, timeout=timeout, cancel=self._stop)
            return DispatchResult(observation="[job_wait] " + json.dumps(result, ensure_ascii=False, default=str))
        if kind == "artifact_read":
            reader = getattr(d.sandbox, "read_page", None)
            if not callable(reader):
                return DispatchResult(invalid_action=True, observation="artifact paging unavailable")
            path = self._string_arg(action.args.get("path", ""))
            try:
                result = await asyncio.to_thread(
                    reader, path,
                    offset=max(0, int(action.args.get("offset", 0))),
                    limit=max(1, min(8192, int(action.args.get("limit", 8192)))),
                )
            except Exception as exc:
                # A rejected page is an ordinary tool error, not the end of the
                # turn: the Member still has the transcript, the workspace and
                # the job log to recover from. Letting the exception escape the
                # dispatcher used to kill the whole native round on a mistyped
                # or already-collected artifact path.
                return DispatchResult(
                    invalid_action=True,
                    observation=json.dumps({
                        "ok": False,
                        "path": path,
                        "error": f"{type(exc).__name__}: {exc}",
                        "hint": (
                            "artifact_read only serves files under this workspace "
                            "(/workspace/..., or a path printed by bash). Re-run the command "
                            "with its output redirected into the workspace, or use job_logs for "
                            "a background job."
                        ),
                    }, ensure_ascii=False),
                )
            return DispatchResult(observation=json.dumps(result, ensure_ascii=False))
        if kind in ("job_start", "job_status", "job_logs", "job_cancel"):
            return await asyncio.to_thread(
                self._dispatch_job, project_id, intent_id, action
            )
        if kind == "install":
            return await asyncio.to_thread(
                self._install_packages, project_id, intent_id, action
            )
        if kind in ("list_tools", "get_tool"):
            return self._dispatch_tool_lookup(project_id, category, action)
        if kind == "tool":
            server = self._string_arg(action.args.get("server", ""))
            tool = self._string_arg(action.args.get("tool", ""))
            args = action.args.get("args", {})
            if not isinstance(args, dict):
                args = {}
            if not str(server).strip() or not str(tool).strip():
                d.logger.project(
                    "invalid_tool_action",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    keys=sorted(action.args),
                )
                text = "[invalid tool action omitted: missing `server` or `tool`]"
                self._observe(text)
                return DispatchResult(invalid_action=True, observation=text)
            failure: str | None = None
            try:
                out = await mcp_session.call_tool(server, tool, args)
            except Exception as exc:
                _recovery_logger.debug('Error handled in _dispatch', exc_info=True)
                failure = f"{type(exc).__name__}: {exc}"
                out = {"error": failure}
            text = clip(
                f"[mcp:{server}.{tool}] {out}",
                MCP_OUTPUT_BUDGET,
                hint="call artifact_read or job_logs for the rest",
            )
            if failure is None and isinstance(out, dict) and out.get("error"):
                failure = str(out["error"])[:400]
            if failure is not None:
                result = self._tool_result(
                    ok=False,
                    text=text,
                    error_code="MCP_UNAVAILABLE",
                    hint=(
                        "the MCP server did not answer; use the native list_tools/"
                        "get_tool, or retry once the server is registered"
                    ),
                )
                text += self._tool_result_suffix(result)
            self._observe(text)
            artifact = out if isinstance(out, dict) and out.get("artifact_id") else {}
            d.logger.tool(
                "mcp_call",
                project_id,
                member=self.name,
                server=server,
                tool=tool,
                artifact_id=artifact.get("artifact_id"),
                relative_path=artifact.get("relative_path"),
                artifact_size=artifact.get("size"),
                artifact_sha256=artifact.get("sha256"),
            )
            return DispatchResult(observation=text)
        if kind == "memory":
            query = self._string_arg(action.args.get("query", ""))
            category = self._string_arg(action.args.get("category", "")) or None
            try:
                limit = int(action.args.get("limit") or 5)
            except (TypeError, ValueError):
                limit = 5
            limit = max(1, min(limit, 10))
            hits = mem_search(d.memory, query, category=category, limit=limit)
            if hits:
                rows = [
                    f"{memory.id} [{memory.category}] {memory.title} :: {mem_preview(memory.content)}"
                    for memory, _score in hits
                ]
                text = f"[memory:{query}] {len(rows)} hit(s); call memory_get with an id for the full method\n" + "\n".join(rows)
            else:
                text = (
                    f"[memory:{query}] no stored method matched; "
                    "retry with an English technique keyword, a product name or a CVE id"
                )
            self._observe(text)
            d.logger.memory("search", project_id, member=self.name, query=query, hits=len(hits))
            return DispatchResult(observation=text)
        if kind == "memory_get":
            memory_id = self._string_arg(action.args.get("id", ""))
            memory = d.memory.get(memory_id) if memory_id else None
            if memory is None:
                text = f"[memory_get:{memory_id}] no memory with that id"
            else:
                body = memory.content
                if len(body) > MEMORY_GET_BUDGET:
                    body = body[:MEMORY_GET_BUDGET] + f"\n…(truncated at {MEMORY_GET_BUDGET} chars)"
                text = (
                    f"[memory_get:{memory.id}] {memory.title}\n"
                    f"category: {memory.category} | tags: {', '.join(memory.tags)}\n{body}"
                )
            self._observe(text)
            d.logger.memory("get", project_id, member=self.name, id=memory_id, found=memory is not None)
            return DispatchResult(observation=text)
        if kind == "tool_search":
            query = self._string_arg(action.args.get("query", ""))
            tools = d.registry.search(
                query, available_mcps=self._available_mcp_names()
            )
            text = f"[tool_search:{query}] " + ", ".join(t.name for t in tools)
            self._observe(text)
            d.logger.tool("tool_search", project_id, member=self.name, query=query)
            return DispatchResult(observation=text)

        if kind == "fact":
            description = self._string_arg(action.args.get("description", "")).strip()
            evidence = self._string_arg(action.args.get("evidence", "")).strip()
            artifacts = action.args.get("artifacts", [])
            if not description or not evidence or len(description) > 1800 or len(evidence) > 1800:
                return DispatchResult(invalid_action=True, observation="publish_fact requires a bounded claim and concrete evidence")
            if not isinstance(artifacts, list) or len(artifacts) > 8 or len(json.dumps(artifacts)) > 4096:
                return DispatchResult(invalid_action=True, observation="invalid artifact handoff")
            for artifact in artifacts:
                if (not isinstance(artifact, dict) or not str(artifact.get("path", "")).startswith("/workspace/shared/")
                        or not re.fullmatch(r"[a-fA-F0-9]{64}", str(artifact.get("sha256", "")))):
                    return DispatchResult(invalid_action=True, observation="shared artifacts need a /workspace/shared/ path and SHA-256")
            text = description + "\nEvidence: " + evidence
            if artifacts:
                text += "\nArtifacts: " + json.dumps(artifacts, ensure_ascii=False)
            with d.db.connect() as connection:
                foundation_ledger.member_claim(
                    connection,
                    project_id,
                    member=self.name,
                    work_id=intent_id,
                    text=text,
                )
            d.logger.project(
                "evidence_note_recorded", project_id, member=self.name, work=intent_id
            )
            return DispatchResult(
                graph_action="fact",
                observation=(
                    "Recorded the claim with its evidence; the verifier judges it, "
                    "your work item stays active until then."
                ),
            )
        if kind == "message":
            receiver = self._string_arg(action.args.get("receiver", "")).strip()
            content = self._string_arg(action.args.get("content", "")).strip()
            if not receiver or receiver == self.name or not content or len(content) > 1800 or d.on_message is None:
                return DispatchResult(invalid_action=True, observation="message needs one active teammate and bounded content")
            try:
                result = d.on_message(project_id, self.name, receiver,
                                      {"kind": "member_message", "content": content, "reply_to": action.args.get("reply_to", ""),
                                       "_request_id": f"{intent_id}:{d.lease_token}:{step}",
                                       "_sender_session_id": (getattr(d, "competition_assignment", None) or {}).get("session_id") or getattr(self, "_standalone_session_id", None)})
            except ValueError as exc:
                # A single-project (non-competition) challenge has no pub/sub
                # seats, so a message to a "teammate" can never be delivered.
                # Letting that ValueError escape turns a harmless notification
                # attempt into terminal_validation and kills the Member right
                # after it found the flag. Record it and let the Member continue.
                return DispatchResult(
                    graph_action="message",
                    observation=json.dumps({
                        "published": False,
                        "note": f"message not delivered ({exc}). Continue; the board is the source of truth.",
                    }, ensure_ascii=False),
                )
            return DispatchResult(graph_action="message", observation=json.dumps(result, ensure_ascii=False))
        if kind == "intent":
            if not allow_intent:
                d.logger.project(
                    "intent_budget_exhausted",
                    project_id,
                    member=self.name,
                    intent=intent_id,
                    description=action.args.get("description", "explore"),
                )
                return DispatchResult()
            self._declare_intent(project_id, action)
            return DispatchResult(
                observation=(
                    "Recorded the proposed direction. You cannot open work yourself: "
                    "the controller decides what the contract still needs."
                )
            )
        if kind == "conclude":
            return DispatchResult(result=self._conclude(project_id, intent_id, action), graph_action="conclude")
        if kind == "flag":
            try:
                return DispatchResult(
                    result=self._raise_flag(project_id, intent_id, action, step),
                    graph_action="flag",
                )
            except FlagAlreadyRejected as exc:
                # A duplicate of a platform-rejected string is an ordinary tool
                # error: the intent stays open and the worker must derive a
                # different flag instead of resubmitting this one.
                return DispatchResult(
                    invalid_action=True,
                    observation=json.dumps({
                        "ok": False,
                        "error": str(exc),
                        "hint": (
                            "The platform already rejected this exact flag for this challenge. "
                            "Re-derive it from the challenge material; do not resubmit the same string."
                        ),
                    }, ensure_ascii=False),
                )
        if kind == "done":
            reason = self._string_arg(action.args.get("reason", "member gave up")) or "member gave up"
            concluded = self._conclude_with_description(
                project_id, intent_id, f"member stopped: {reason}"[:500]
            )
            self._release(project_id, intent_id)
            d.logger.project("member_done", project_id, member=self.name, reason=reason)
            return DispatchResult(
                result=SolveResult(status="done", steps=step),
                graph_action="conclude" if concluded.status == "concluded" else None,
            )
        return DispatchResult()
