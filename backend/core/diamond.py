from __future__ import annotations

import logging
from dataclasses import dataclass

from backend.blackboard import edge_store, graph_store, node_store
from backend.core.config import AppConfig, MemberConfig
from backend.core.curator import SUGILITE, is_curator_project
from backend.core.diamond_planner import DiamondPlanner, PlanRound
from backend.core.logging_util import IPCLogger
from backend.core.wp_writer import WRITEUP_SYSTEM_PROMPT, generate_wp_content, write_wp
from backend.members.adapters import make_adapter

_recovery_logger = logging.getLogger(__name__)

BOOTSTRAP_DESC = "Bootstrap: Starting"


@dataclass
class Assignment:
    member: str
    intent_id: str
    is_initial: bool = False


class Diamond:
    def __init__(self, db, config: AppConfig, logger: IPCLogger):
        self.db = db
        self.config = config
        self.logger = logger
        self._pentest_tick_logged_at = 0.0
        # Pentest planning is LLM-driven: the planner merges ARTEX's planner and
        # goals roles. It reads the config lazily so a UI config reload applies.
        self.planner = DiamondPlanner(lambda: self.config, logger)


    def available_member_configs(self) -> list[MemberConfig]:
        return self.config.available_members()

    def _solver_members(self, project_id: str) -> list[MemberConfig]:
        members = self.available_member_configs()
        if is_curator_project(self.db, project_id):
            members = [member for member in members if member.name != SUGILITE]
        return members

    def bootstrap_ctf_intent(
        self, project_id: str, excluded_members: set[str] | None = None,
        preferred_member: str | None = None,
    ) -> Assignment | None:
        """Seed the first CTF intent for the starting Member.

        Pentest projects do not use this: Diamond plans their goals, work items,
        intents and dispatch itself (plan_pentest_round), so there is no fixed
        bootstrap intent to hand out.
        """
        excluded = excluded_members or set()
        avail = [
            member for member in self._solver_members(project_id)
            if member.name not in excluded
        ]
        if not avail:
            return None
        initial = next(
            (m for m in avail if preferred_member and m.name == preferred_member),
            next((m for m in avail if m.name == "aventurine"), avail[0]),
        )
        with self.db.connect() as conn:
            graph_store.set_agent_state(conn, project_id, "diamond", "active")
            if not graph_store.link_exists(conn, project_id, "ipc", "diamond", "start"):
                graph_store.add_link(conn, project_id, "ipc", "diamond", "start")
            intent = edge_store.create_intent(conn, project_id, ["origin"], BOOTSTRAP_DESC, "diamond")
            graph_store.add_agent(conn, project_id, initial.name, "member", state="active", start_fact_id="origin")
            graph_store.set_agent_state(conn, project_id, initial.name, "active")
            graph_store.add_link(conn, project_id, "diamond", initial.name, "assign")
            graph_store.add_link(conn, project_id, initial.name, f"intent:{intent.id}", "explore")
        self.logger.project("diamond_bootstrap_intent", project_id, member=initial.name, intent=intent.id)
        return Assignment(member=initial.name, intent_id=intent.id, is_initial=True)

    # -- Pentest: LLM planning (merges ARTEX's planner + goals roles) --------
    def planner_available(self) -> bool:
        return self.planner.available()

    def plan_pentest_round(self, snapshot: dict) -> PlanRound:
        """One planning round over a board snapshot.

        Returns a PlanRound whose actions are PentestAction objects (or an error
        when the model is unavailable / unparseable). Persistence and dispatch
        stay with the orchestrator hooks.
        """

        from backend.pentest.diamond_policy import PentestAction

        result = self.planner.plan(snapshot)
        if result.error or not result.actions:
            return result
        project_id = str((snapshot.get("project") or {}).get("id") or "")
        mapping = {"dispatch_member": "dispatch", "stop_member": "stop"}
        actions = []
        for item in result.actions:
            kind = str(item.get("kind") or "")
            payload = {key: value for key, value in item.items() if key != "kind"}
            actions.append(
                PentestAction(
                    kind=mapping.get(kind, kind),
                    project_id=project_id,
                    reason="diamond-plan",
                    member=str(payload.get("member") or "") or None,
                    payload=payload,
                )
            )
        return PlanRound(actions=actions, reason=result.reason, raw=result.raw)


    def plan_next_intent(self, project_id: str, detail, trigger: str):
        """Create one follow-up intent after a real graph-state checkpoint change."""
        if detail.project.category == "pentest":
            from backend.pentest.store import plan_next
            from backend.memory.memory_store import MemoryStore
            from backend.memory.recall import recall_for_project
            with self.db.connect() as conn:
                methods = recall_for_project(conn, project_id, MemoryStore(self.db), self.config.runtime)
                return plan_next(conn, project_id, detail, trigger, max_open=min(2, self.config.runtime.max_members_per_challenge), methods=methods)
        open_intents = [intent for intent in detail.intents if intent.to is None]
        if open_intents:
            self.logger.project(
                "diamond_reason_noop",
                project_id,
                reason="open_intents_exist",
                trigger=trigger,
            )
            return None
        facts = [fact for fact in detail.facts if fact.id != "goal"]
        source = facts[-1].id if facts else "origin"
        latest = facts[-1].description if facts else ""
        goal = next((fact.description for fact in detail.facts if fact.id == "goal"), "")
        direction = (
            "Continue from the latest confirmed fact and choose the next concrete exploit or analysis step "
            f"toward the goal. Latest fact: {latest[:240]} Goal: {goal[:160]}"
        )
        with self.db.connect() as conn:
            if not node_store.fact_exists(conn, project_id, source):
                source = "origin"
            existing = edge_store.find_similar_open_intent(conn, project_id, [source], direction)
            if existing is not None:
                self.logger.project(
                    "diamond_reason_deduped",
                    project_id,
                    existing_intent=existing.id,
                    source=source,
                    trigger=trigger,
                )
                return None
            intent = edge_store.create_intent(conn, project_id, [source], direction, "diamond")
        self.logger.project(
            "diamond_reason_intent",
            project_id,
            intent=intent.id,
            source=source,
            trigger=trigger,
        )
        return intent


    def tick_pentest(self, board, *, ladder=None) -> list:
        """Plan this tick's Pentest actions from a Board.

        Diamond keeps its name and its log prefix.  The CTF entry points
        (bootstrap_ctf_intent / plan_next_intent) are
        untouched; this method is only reached for category=pentest projects
        while runtime.diamond_pentest_mode is enabled.
        """

        from backend.pentest.diamond_policy import plan_pentest_actions

        runtime = self.config.runtime
        steps = ladder or (
            (runtime.ladder_help_minutes, "help"),
            (runtime.ladder_upgrade_minutes, "upgrade"),
            (runtime.ladder_park_minutes, "park"),
        )
        actions = plan_pentest_actions(
            board,
            max_actions=runtime.diamond_actions_per_tick,
            ladder=tuple(steps),
            per_project_seats=board.caps.per_project,
        )
        from time import monotonic

        quiet = not actions and (monotonic() - self._pentest_tick_logged_at) < 60
        if not quiet:
            self._pentest_tick_logged_at = monotonic()
            self.logger.project(
                "diamond_pentest_tick",
                "system",
                mode="pentest",
                projects=len(board.projects),
                queue=len(board.queue),
                actions=len(actions),
                kinds=[action.kind for action in actions],
            )
        return actions

    def write_wp(self, project_id: str, wp_dir) -> str:
        """Generate Diamond's final WP from graph state and the relevant execution evidence."""

        evidence_logs = {
            kind: self.logger.read_log(kind, project_id, limit=160)
            for kind in ("project", "tool", "llm", "memory")
        }
        generator = None
        if self.config.diamond.configured and self.config.diamond.api_format != "mock":
            adapter = make_adapter(self.config.diamond, name="diamond")

            def generator(prompt: str) -> str:
                return adapter.chat(
                    [{"role": "user", "content": prompt}],
                    system_prompt=WRITEUP_SYSTEM_PROMPT,
                    temperature=0.1,
                    max_tokens=8192,
                )

        path = write_wp(
            self.db,
            project_id,
            wp_dir,
            generator=generator,
            evidence_logs=evidence_logs,
        )
        self.logger.project("diamond_wp_written", project_id, path=path)
        return path

    def generate_wp_content(self, project_id: str) -> tuple[str, str]:
        """Generate a final writeup while leaving persistence to a fenced caller."""

        evidence_logs = {
            kind: self.logger.read_log(kind, project_id, limit=160)
            for kind in ("project", "tool", "llm", "memory")
        }
        generator = None
        if self.config.diamond.configured and self.config.diamond.api_format != "mock":
            adapter = make_adapter(self.config.diamond, name="diamond")

            def generator(prompt: str) -> str:
                return adapter.chat(
                    [{"role": "user", "content": prompt}],
                    system_prompt=WRITEUP_SYSTEM_PROMPT,
                    temperature=0.1,
                    max_tokens=8192,
                )

        with self.db.connect() as conn:
            row = graph_store.get_project_row(conn, project_id)
            if row and row.get("completion_policy") == "goals":
                from backend.pentest.report import render_report
                return render_report(conn, project_id), ""
        return generate_wp_content(
            self.db,
            project_id,
            generator=generator,
            evidence_logs=evidence_logs,
        )

    def draw_completion(self, project_id: str, connection=None) -> None:
        """Draw the WP -> Diamond -> IPC return lines after flag (Seed.md 流程图).

        Pass ``connection`` to draw inside the caller's transaction so the
        return lines become visible atomically with the triggering state
        change; otherwise a private transaction is used.
        """

        def _draw(conn) -> None:
            row = graph_store.get_project_row(conn, project_id)
            source = "goal" if row and row.get("completion_policy") == "goals" else "flag"
            if not graph_store.link_exists(conn, project_id, source, "wp", "wp"):
                graph_store.add_link(conn, project_id, source, "wp", "wp")
            if not graph_store.link_exists(conn, project_id, "wp", "diamond", "wp"):
                graph_store.add_link(conn, project_id, "wp", "diamond", "wp")
            if not graph_store.link_exists(conn, project_id, "diamond", "ipc", "return"):
                graph_store.add_link(conn, project_id, "diamond", "ipc", "return")
            graph_store.set_agent_state(conn, project_id, "diamond", "done")
            for name in graph_store.active_member_names(conn, project_id):
                graph_store.set_agent_state(conn, project_id, name, "done")

        if connection is not None:
            _draw(connection)
            return
        with self.db.connect() as conn:
            _draw(conn)
