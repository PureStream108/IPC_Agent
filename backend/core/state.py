from __future__ import annotations

import logging
import os
import re
import shutil
import socket
import threading
import uuid

import psycopg
from contextlib import suppress
from pathlib import Path
from typing import Any

from backend.projects import store as project_store
from backend.persistence.database import Database
from backend.core.config import AppConfig, load_config, save_config
from backend.core.log_import import migrate_logs
from backend.core.logging_util import IPCLogger
from backend.mcp.mcp_client import MCPRegistry
from backend.memory.memory_mcp import build_memory_mcp
from backend.memory.memory_seed import seed_builtin_memories
from backend.memory.memory_store import MemoryStore
from backend.sandbox.container_pool import ContainerPool
from backend.sandbox.network_manager import NetworkManager
from backend.sandbox.resource_limiter import TaskSlotLimiter
from backend.tools.catalog import ToolCatalog
from backend.tools.tool_mcp import build_tool_search_mcp
from backend.tools.tool_registry import ToolRegistry

_recovery_logger = logging.getLogger(__name__)

def _env_flag(name: str) -> bool:
    value = os.environ.get(name, "").strip().lower()
    return value in {"1", "true", "yes", "on"}


class AppState:
    def __init__(self, root: str | Path = ".", config_dir: Path | None = None):
        self.root = Path(root)
        configured_artifact_root = os.environ.get("IPC_ARTIFACT_ROOT", "").strip()
        self.artifact_root = (
            Path(configured_artifact_root).expanduser()
            if configured_artifact_root
            else self.root / "data" / "artifacts"
        )
        self.projects_dir = self.artifact_root / "projects"
        self.wp_dir = self.artifact_root / "writeups"
        self.logs_dir = self.artifact_root / "logs"
        self.export_dir = self.artifact_root / "exports"
        self.log_export_dir = self.export_dir / "logs"
        self.wp_export_dir = self.export_dir / "writeups"
        self.memory_export_dir = self.export_dir / "memory"
        self.instance_id = os.environ.get("IPC_INSTANCE_ID") or (
            f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        )
        self.config_dir = config_dir
        self.config_lock = threading.RLock()
        self.config: AppConfig = load_config(config_dir)

        self.db = Database().configure(skip_if_migrated=True)
        with self.db.connect() as conn:
            project_store.reset_project_counter_if_empty(conn)
            self._reserve_existing_project_ids(conn)
        self.memory = MemoryStore(self.db, export_dir=None).configure()
        # The built-in method library is installed once per database and stays
        # inert afterwards: seeding skips ids that already exist.
        try:
            installed = seed_builtin_memories(self.memory)
            if installed:
                _recovery_logger.info("installed %s built-in memories", installed)
        except Exception as exc:
            _recovery_logger.warning("built-in memory seed skipped: %s", exc)
        self.registry = ToolRegistry().load()
        self.catalog = ToolCatalog.load(self.registry)
        if _env_flag("IPC_CLEAN_START"):
            self._clean_runtime_state()
        for directory in (
            self.projects_dir,
            self.wp_dir,
            self.logs_dir,
            self.log_export_dir,
            self.wp_export_dir,
            self.memory_export_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        self.export_lock = threading.RLock()
        self.logger = IPCLogger(
            self.logs_dir,
            enabled=self.config.log_enabled,
            project_filename_resolver=self.project_log_filename,
        )
        migrate_logs(self)
        self.retry_project_cleanup()

        self.limiter = TaskSlotLimiter(
            max_concurrent_tasks=self.config.limits.max_concurrent_tasks,
            total_cpu=self.config.limits.total_cpu,
        )
        self.pool = ContainerPool(
            backend=self.config.runtime.sandbox_backend,
            workspace_root=self.projects_dir,
            image=os.environ.get("IPC_TASK_IMAGE", "").strip() or "ipc-task:latest",
            limiter=self.limiter,
            network=self.config.limits.network,
            mem_limit=self.config.limits.mem_limit,
            pids_limit=self.config.limits.pids_limit,
        )
        # The inspect only warms Docker's unpacked layer; keep it off the
        # readiness path and let the first task retry any failure.
        threading.Thread(
            target=self._warm_task_image, name="ipc-task-image-warm", daemon=True,
        ).start()
        self.network = NetworkManager(backend=self.config.runtime.sandbox_backend)

        self.mcps = MCPRegistry()
        from backend.skills.mcp import build_skills_mcp
        from backend.skills.store import SkillStore
        self.skills = SkillStore(self.artifact_root / "skills")
        self.skills.bootstrap()
        self.mcps.register(build_skills_mcp(self.skills))
        self.mcps.register(build_memory_mcp(self.memory, catalog=self.catalog))
        self.mcps.register(build_tool_search_mcp(self.registry))
        self.platform_clients: dict[str, Any] = {}

        self.orchestrator = None

    def _reserve_existing_project_ids(self, conn) -> None:
        """Keep a fresh database from reusing surviving workspace ids.

        PostgreSQL rows are durable, but the database can still be recreated
        (e.g. a replaced container volume) while project workspace directories
        on the shared Artifact root survive.  Reserve the largest surviving
        numeric ID so a newly created project never inherits old progress or
        artifacts merely because the database started empty.
        """
        if not self.projects_dir.is_dir():
            return
        highest = 0
        for entry in self.projects_dir.iterdir():
            if not entry.is_dir():
                continue
            match = re.fullmatch(r"proj_(\d+)", entry.name)
            if match:
                highest = max(highest, int(match.group(1)))
        if highest:
            conn.execute(
                "UPDATE counters SET value = GREATEST(value, %s) WHERE name = 'project'",
                (highest,),
            )

    def _clean_runtime_state(self) -> None:
        # Preserve recoverable files while clearing the active runtime.
        backup = self.artifact_root / ".clean-backups" / uuid.uuid4().hex
        moved = []
        restored = []
        try:
            with self.db.connect() as conn:
                records = conn.execute(
                    "SELECT id, status, wp_path, log_filename FROM projects FOR UPDATE"
                ).fetchall()
                for target in (self.projects_dir, self.wp_dir, self.logs_dir):
                    if target.exists():
                        backup.mkdir(parents=True, exist_ok=True)
                        saved = target.rename(backup / target.name)
                        moved.append((saved, target))
                for row in records:
                    if row["status"] in {"solved", "completed"}:
                        name = row["log_filename"] or row["id"] + ".jsonl"
                        if Path(name).name != name or name in {".", ".."}:
                            raise ValueError("invalid project log filename")
                        for folder in IPCLogger.KINDS.values():
                            src = backup / self.logs_dir.name / folder / name
                            if src.is_file():
                                target = self.logs_dir / folder / name
                                target.parent.mkdir(parents=True, exist_ok=True)
                                restored.append(target)
                                shutil.copyfile(src, target)
                    if not row["wp_path"]:
                        continue
                    path = Path(row["wp_path"])
                    if path.is_relative_to(self.wp_dir):
                        saved = backup / self.wp_dir.name / path.relative_to(self.wp_dir)
                        if saved.is_file():
                            conn.execute("UPDATE projects SET wp_path=%s WHERE id=%s", (str(saved), row["id"]))
                for item in conn.execute("SELECT id,project_id,path FROM attachments FOR UPDATE").fetchall():
                    path = Path(item["path"])
                    if path.is_relative_to(self.projects_dir):
                        saved = backup / self.projects_dir.name / path.relative_to(self.projects_dir)
                        if saved.is_file():
                            conn.execute(
                                "UPDATE attachments SET path=%s WHERE project_id=%s AND id=%s",
                                (str(saved), item["project_id"], item["id"]),
                            )
        except Exception:
            for path in restored:
                path.unlink(missing_ok=True)
            for folder in {p.parent for p in restored}:
                folder.rmdir()
            if restored:
                self.logs_dir.rmdir()
            for saved, target in reversed(moved):
                saved.rename(target)
            raise

    def reload_config(self) -> None:
        with self.config_lock:
            self._publish_config(load_config(self.config_dir))

    def save_config(self, candidate: AppConfig) -> None:
        with self.config_lock:
            previous = self.config
            save_config(candidate, self.config_dir)
            try:
                self._publish_config(candidate)
            except Exception:
                save_config(previous, self.config_dir)
                self._publish_config(previous)
                raise

    def _publish_config(self, candidate: AppConfig) -> None:
        self.config = candidate
        self.logger.set_enabled(self.config.log_enabled)
        self.limiter.update_limits(
            max_concurrent_tasks=self.config.limits.max_concurrent_tasks,
            total_cpu=self.config.limits.total_cpu,
        )
        # The pool reads this on every container create, so a reloaded switch
        # changes egress for new containers and leaves running ones alone.
        pool = getattr(self, "pool", None)
        if pool is not None:
            pool.network = self.config.limits.network
        if self.orchestrator is not None:
            self.orchestrator.reload_config()

    def _warm_task_image(self) -> None:
        with suppress(Exception):
            self.pool.warm()

    def close(self) -> None:
        """Release resources owned by the application state."""
        try:
            self.registry.close()
        finally:
            try:
                self.memory.close()
            finally:
                self.db.close()

    def project_log_filename(self, project_id: str) -> str | None:
        with self.db.connect() as conn:
            return project_store.project_log_filename(conn, project_id)

    def attachments_dir(self, project_id: str) -> Path:
        d = self.projects_dir / project_id / "attachments"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def retry_project_cleanup(self) -> None:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT project_id FROM project_file_cleanup").fetchall()
        for row in rows:
            self.finish_project_cleanup(row["project_id"])

    def finish_project_cleanup(self, project_id: str) -> bool:
        try:
            with self.db.connect() as conn:
                row = conn.execute(
                    "SELECT log_filename FROM project_file_cleanup WHERE project_id = %s FOR UPDATE",
                    (project_id,),
                ).fetchone()
                if row is None:
                    return True
                if project_store.get_project_row(conn, project_id) is not None:
                    raise ValueError("project ID is in use")
                self.delete_project_files(project_id, log_filename=row["log_filename"])
                conn.execute("DELETE FROM project_file_cleanup WHERE project_id = %s", (project_id,))
                project_store.reset_project_counter_if_empty(conn)
                self._reserve_existing_project_ids(conn)
            return True
        except (OSError, ValueError, psycopg.Error):
            _recovery_logger.exception("Project cleanup pending: %s", project_id)
            return False

    def delete_project_files(self, project_id: str, *, log_filename: str) -> None:
        target = (self.projects_dir / project_id).resolve()
        root = self.projects_dir.resolve()
        if target.parent != root or target.name != project_id:
            raise ValueError(f"refusing to delete project path outside projects dir: {target}")
        if target.exists():
            shutil.rmtree(target)
        self.logger.delete_project_logs(project_id, filename=log_filename)
