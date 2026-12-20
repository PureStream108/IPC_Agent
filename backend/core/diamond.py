from __future__ import annotations

import logging
from dataclasses import dataclass

from backend.projects import store as project_store
from backend.core.config import AppConfig, MemberConfig
from backend.core.curator import SUGILITE, is_curator_project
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

    def available_member_configs(self) -> list[MemberConfig]:
        return self.config.available_members()

    def _solver_members(self, project_id: str) -> list[MemberConfig]:
        members = self.available_member_configs()
        if is_curator_project(self.db, project_id):
            members = [member for member in members if member.name != SUGILITE]
        return members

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
            row = project_store.get_project_row(conn, project_id)
            if row and row.get("completion_policy") == "goals":
                from backend.pentest.report import render_report
                return render_report(conn, project_id), ""
        return generate_wp_content(
            self.db,
            project_id,
            generator=generator,
            evidence_logs=evidence_logs,
        )

