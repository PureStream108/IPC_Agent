from __future__ import annotations

import re
import subprocess
import threading
from contextlib import suppress
from pathlib import Path

from backend.sandbox.resource_limiter import TaskSlotLimiter
from backend.sandbox.sandbox import LocalSandbox, Sandbox

_SAFE_SEGMENT = re.compile(r"[^A-Za-z0-9_.-]+")
_WARMED_IMAGES: set[str] = set()
_WARM_LOCK = threading.Lock()


def _inspect_via_socket(target: str) -> bool | None:
    """Inspect an image over the Docker Engine socket; None means fall back."""
    try:
        import http.client
        import socket
        from urllib.parse import quote

        class _UnixHTTPConnection(http.client.HTTPConnection):
            def connect(self) -> None:
                self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.sock.settimeout(self.timeout)
                self.sock.connect("/var/run/docker.sock")

        connection = _UnixHTTPConnection("localhost", timeout=5)
        try:
            connection.request("GET", f"/images/{quote(target, safe='')}/json")
            response = connection.getresponse()
            response.read()
            return response.status == 200
        finally:
            connection.close()
    except Exception:
        return None


def _safe_segment(value: str) -> str:
    text = _SAFE_SEGMENT.sub("_", value).strip("._")
    return text or "workspace"


class ContainerPool:
    """

    In docker mode a task maps to a single ``TaskSandbox`` (one container per
    project) whose ``member_view`` gives each Member an isolated working
    directory inside the shared container. In local mode each Member still gets
    its own ``LocalSandbox`` directory.
    """

    def __init__(
        self,
        backend: str = "local",
        workspace_root: str | Path = "projects",
        image: str = "ipc-task:latest",
        limiter: TaskSlotLimiter | None = None,
        network: bool = True,
        mem_limit: str | None = None,
        pids_limit: int | None = None,
    ):
        self.backend = backend
        self.workspace_root = Path(workspace_root)
        self.image = image
        self.limiter = limiter or TaskSlotLimiter()
        self.network = network
        self.mem_limit = mem_limit
        self.pids_limit = pids_limit
        self._tasks: dict[str, object] = {}
        self._sandboxes: dict[tuple[str, str], Sandbox] = {}
        self._lock = threading.Lock()

    def _key(self, project_id: str, member: str) -> tuple[str, str]:
        return (project_id, member)

    def get(self, project_id: str, member: str, env: dict[str, str] | None = None) -> Sandbox:
        key = self._key(project_id, member)
        created = False
        try:
            with self._lock:
                sb = self._sandboxes.get(key)
                if sb is not None:
                    created = False
                else:
                    sb = self._create(project_id, member, env)
                    self._sandboxes[key] = sb
                    created = True
            sb.start()
        except Exception:
            with self._lock:
                if "sb" in locals() and created and self._sandboxes.get(key) is sb:
                    self._sandboxes.pop(key, None)
                if not any(pid == project_id for pid, _ in self._sandboxes):
                    self._tasks.pop(project_id, None)
            raise
        return sb

    def warm(self, image: str | None = None) -> None:
        """Inspect the task image once per process before the first task.

        The Kali task image is the same layer for every challenge, so one
        inspect proves it exists and lets Docker reuse the unpacked layer
        instead of paying that cost inside the first solve.
        """

        target = (image or self.image or "").strip()
        if self.backend != "docker" or not target:
            return
        with _WARM_LOCK:
            if target in _WARMED_IMAGES:
                return
        inspected = _inspect_via_socket(target)
        if inspected is None:
            try:
                subprocess.run(
                    ["docker", "image", "inspect", "--format", "{{.Id}}", target],
                    capture_output=True, text=True, timeout=30, check=True,
                )
                inspected = True
            except (OSError, subprocess.SubprocessError):
                return
        elif not inspected:
            return
        with _WARM_LOCK:
            _WARMED_IMAGES.add(target)

    def preflight(self, project_id: str, env: dict[str, str] | None = None) -> None:
        """Start the task container before any model work consumes solver budget."""

        if self.backend != "docker":
            return
        with self._lock:
            task = self._tasks.get(project_id)
            if task is None:
                task = self._new_task(project_id, env)
                self._tasks[project_id] = task
                created = True
            else:
                created = False
        try:
            task.preflight()
            task.start()
        except Exception:
            with self._lock:
                if created and self._tasks.get(project_id) is task:
                    self._tasks.pop(project_id, None)
            with suppress(Exception):
                task.stop()
            raise

    def _create(self, project_id: str, member: str, env: dict[str, str] | None) -> Sandbox:
        if self.backend == "docker":
            task = self._tasks.get(project_id)
            if task is None:
                task = self._new_task(project_id, env)
                self._tasks[project_id] = task
            return task.member_view(member)
        ws = self.workspace_root / project_id / "sandbox" / "shared"
        return LocalSandbox(name=f"{project_id}-{member}", workspace=ws, env=env)

    def _new_task(self, project_id: str, env: dict[str, str] | None):
        from backend.sandbox.task_sandbox import TaskSandbox

        return TaskSandbox(
            project_id=project_id,
            image=self.image,
            env=env,
            network=self.network,
            attachments_dir=self.workspace_root / project_id / "attachments",
            mem_limit=self.mem_limit,
            pids_limit=self.pids_limit,
        )

    def task(self, project_id: str):
        """Return the live task sandbox for one project, or None."""

        with self._lock:
            return self._tasks.get(project_id)

    def existing_member_sandbox(self, project_id: str, member: str):
        """Return a view onto an existing container without starting or creating one."""
        with self._lock:
            cached = self._sandboxes.get(self._key(project_id, member))
            task = self._tasks.get(project_id)
        if cached is not None:
            return cached
        if self.backend != "docker":
            return None
        from backend.sandbox.task_sandbox import MemberSandbox, member_workdir

        if task is None:
            task = self._new_task(project_id, None)
        return MemberSandbox(task, member, member_workdir(member))

    def stop_project(self, project_id: str) -> None:
        with self._lock:
            keys = [k for k in self._sandboxes if k[0] == project_id]
            sandboxes = [self._sandboxes.pop(k) for k in keys]
            task = self._tasks.pop(project_id, None)
        for sb in sandboxes:
            sb.stop()
        if task is not None:
            task.stop()

    def stop_all(self) -> None:
        with self._lock:
            sandboxes = list(self._sandboxes.values())
            self._sandboxes.clear()
            tasks = list(self._tasks.values())
            self._tasks.clear()
        for sb in sandboxes:
            sb.stop()
        for task in tasks:
            task.stop()

    def active_keys(self) -> list[tuple[str, str]]:
        with self._lock:
            return list(self._sandboxes)

    def active_projects(self) -> list[str]:
        with self._lock:
            projects = {k[0] for k in self._sandboxes} | set(self._tasks)
            return sorted(projects)
