from __future__ import annotations

import json

from backend.core.ipc import submit_flag_candidate
from backend.foundation import ledger as foundation_ledger
from backend.foundation import store as foundation_store
from backend.members.adapters import MemberAction
from backend.members.execution.support import SolveResult


class MemberActionMixin:
    """Claims, work proposals, action fingerprints and verified flags.

    Uses the facade-owned state and locks; do not instantiate separately.
    """

    def _declare_intent(self, project_id, action: MemberAction):
        description = self._string_arg(action.args.get("description", "explore")) or "explore"
        with self.deps.db.connect() as conn:
            foundation_ledger.work_proposal(
                conn, project_id, member=self.name, text=description
            )
        self.deps.logger.project(
            "work_proposal_recorded", project_id, member=self.name, description=description
        )
        return None

    def _record_action_signature(self, action: MemberAction) -> str | None:
        if action.kind not in {"bash", "tool", "tool_search", "memory", "memory_get", "install"}:
            return None
        sig = self._normalized_action_signature(action)
        self._recent_action_sigs.append(sig)
        count = sum(1 for item in self._recent_action_sigs if item == sig)
        if count >= 5:
            return "break"
        if count >= 3:
            return "warn"
        return None

    @staticmethod
    def _normalized_action_signature(action: MemberAction) -> str:
        """A signature that collapses *near*-duplicate actions, not just exact.

        The exact ``kind + json.dumps(args)`` signature was trivially defeated:
        a heredoc that renamed one variable, or a ``tool_search`` that swapped
        one synonym, produced a brand-new signature and slipped past the
        3-warn/5-break thresholds (observed: 28 near-duplicate heredocs and 116
        non-reused tool_search queries in one run).  Normalizing the salient
        part of each action so cosmetically different retries hash together is
        what makes the existing loop detector actually fire -- the thresholds
        and warn/break semantics are unchanged.
        """
        import re

        args = action.args if isinstance(action.args, dict) else {}
        if action.kind == "bash":
            command = str(args.get("command", ""))
            return "bash:" + MemberActionMixin._normalize_command(command, re)
        if action.kind == "tool_search":
            query = str(args.get("query") or args.get("q") or "")
            tokens = sorted(set(re.findall(r"[a-z0-9]+", query.lower())))
            return "tool_search:" + " ".join(tokens)
        if action.kind == "tool":
            server = str(args.get("server", ""))
            tool = str(args.get("tool", ""))
            inner = args.get("args")
            inner_text = json.dumps(inner, sort_keys=True, ensure_ascii=False) if inner else ""
            return f"tool:{server}:{tool}:" + MemberActionMixin._normalize_command(inner_text, re)
        if action.kind == "memory":
            query = str(args.get("query", ""))
            tokens = sorted(set(re.findall(r"[a-z0-9]+", query.lower())))
            return "memory:" + " ".join(tokens)
        if action.kind == "memory_get":
            return "memory_get:" + str(args.get("id", "")).strip()
        if action.kind == "install":
            manager = str(args.get("manager", ""))
            packages = args.get("packages") or []
            if isinstance(packages, list):
                packages = sorted(str(p).strip().lower() for p in packages)
            return f"install:{manager}:" + ",".join(packages)
        return action.kind + ":" + json.dumps(args, sort_keys=True, ensure_ascii=False)

    @staticmethod
    def _normalize_command(command: str, re) -> str:
        """Fold cosmetic variation out of a shell command / payload.

        Collapses whitespace, folds every integer and quoted string to a
        placeholder, and strips temp-file paths (``/tmp/xxxx``) so that two
        commands that differ only in a renamed scratch file, a changed numeric
        literal, or a reworded string literal share one signature.  This is a
        structural fingerprint, not a semantic one -- it is deliberately lossy.
        """
        text = command.strip().lower()
        text = re.sub(r"/tmp/[^\s'\"]+", "/tmp/<f>", text)
        text = re.sub(r"\b\w*scratch\w*/\S+", "<scratch>", text)
        text = re.sub(r"'[^']*'", "<s>", text)
        text = re.sub(r'"[^"]*"', "<s>", text)
        text = re.sub(r"\b0x[0-9a-f]+\b", "<n>", text)
        text = re.sub(r"\b\d+\b", "<n>", text)
        text = re.sub(r"\b([a-z_]{2,})[_]?\d+\b", r"\1", text)
        text = re.sub(r"\s+", " ", text)
        return text[:400]

    def _reset_action_signatures(self) -> None:
        self._recent_action_sigs.clear()

    def _conclude(self, project_id, intent_id, action: MemberAction) -> SolveResult:
        desc = self._string_arg(action.args.get("description", "confirmed result")) or "confirmed result"
        return self._conclude_with_description(project_id, intent_id, desc)

    def _conclude_with_description(
        self, project_id, intent_id, desc: str
    ) -> SolveResult:
        with self.deps.db.connect() as conn:
            foundation_ledger.member_claim(
                conn, project_id, member=self.name, work_id=intent_id, text=desc
            )
            foundation_store.finish_work(
                conn,
                project_id,
                intent_id,
                status="done",
                lease_token=self.deps.lease_token,
                force=True,
            )
        self.deps.logger.project(
            "claim_recorded", project_id, member=self.name, work=intent_id
        )
        return SolveResult(status="concluded", steps=0)

    def _raise_flag(self, project_id, intent_id, action: MemberAction, step) -> SolveResult:
        d = self.deps
        flag = self._string_arg(action.args.get("flag", ""))
        desc = self._string_arg(action.args.get("description", "flag captured")) or "flag captured"
        with d.db.connect() as conn:
            foundation_ledger.member_claim(
                conn, project_id, member=self.name, work_id=intent_id, text=desc
            )
            candidate = submit_flag_candidate(
                conn,
                project_id,
                flag,
                source=f"member:{self.name}",
            )
            foundation_store.finish_work(
                conn,
                project_id,
                intent_id,
                status="done",
                lease_token=d.lease_token,
                force=True,
            )
        d.logger.project("flag_found", project_id, member=self.name, flag=flag)
        if d.on_flag is not None:
            d.on_flag(project_id)
        return SolveResult(
            status="flag",
            steps=step,
            flag=flag,
            error=None if candidate.get("mode") == "verified" else "pending_platform_verdict",
        )
