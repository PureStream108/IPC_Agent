from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import shlex
import tarfile
import threading
import time
from contextlib import suppress
from pathlib import Path, PurePosixPath

from backend.sandbox.docker_manager import _load_docker_sdk
from backend.sandbox.errors import (
    DockerConfigurationError,
    DockerImageError,
    SandboxStartupError,
    classify_docker_startup_error,
)
from backend.sandbox.output import DEFAULT_OUTPUT_BYTES
from backend.sandbox.process_runner import (
    DEFAULT_JOB_TIMEOUT,
    RUNNER_CONTAINER_PATH,
    RUNNER_FILENAME,
    RUNNER_SOURCE,
    runner_script_command,
)
from backend.sandbox.sandbox import ExecResult
from backend.sandbox.webui_proxy import webui_proxy_manager

_recovery_logger = logging.getLogger(__name__)

WORKSPACE = "/workspace"
MAX_CONCURRENT_EXECS = 8
DEFAULT_CONTAINER_ENV: dict[str, str] = {"MALLOC_ARENA_MAX": "2"}
ATTACHMENTS_DIR = f"{WORKSPACE}/attachments"
SHARED_DIR = f"{WORKSPACE}/shared"
JOBS_DIR = f"{WORKSPACE}/.ipc/jobs"
INTERNAL_OUT_DIR = "/tmp/.ipc-sandbox-run/out"


def _safe_segment(value: str) -> str:
    import re

    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._")
    return text or "workspace"


def job_dir(job_id: str) -> str:
    return f"{JOBS_DIR}/{_safe_segment(job_id)}"


def job_launch_script(directory: str, command: str, workdir: str, timeout: int = DEFAULT_JOB_TIMEOUT) -> str:
    """Launch a detached job through the unified sandbox process runner."""
    return runner_script_command(
        "job-start", "--dir", directory, "--workdir", workdir, "--timeout", str(timeout), "--", command
    )


def job_probe_script(directory: str) -> str:
    """Report a detached job's pid, status and start-time-checked liveness."""
    return runner_script_command("job-probe", "--dir", directory)


def job_cancel_script(directory: str) -> str:
    """Cancel a detached job's supervisor and whole process group."""
    return runner_script_command("job-cancel", "--dir", directory)


def parse_job_probe(output: str) -> dict:
    """Turn ``job_probe_script`` output into a state dict.

    ``lost`` is deliberate: a pid that is gone with no recorded status means
    the container restarted or something outside killed the process, and
    reporting that as ``exited 0`` would hand the model a fabricated success.
    """
    fields = dict(
        item.split("=", 1) for item in (output or "").split() if "=" in item
    )
    status = fields.get("status", "").strip()
    alive = fields.get("alive") == "yes"
    if status:
        state = "exited"
    elif alive:
        state = "running"
    else:
        state = "lost"
    return {
        "state": state,
        "exit_code": int(status) if status.lstrip("-").isdigit() else None,
        "pid": int(fields["pid"]) if fields.get("pid", "").isdigit() else None,
        "stdout_bytes": int(fields.get("stdout", "0") or 0),
        "stderr_bytes": int(fields.get("stderr", "0") or 0),
    }


def task_container_name(project_id: str) -> str:
    return f"ipc-task-{_safe_segment(project_id)}"


def member_workdir(member: str) -> str:
    return SHARED_DIR


class TaskSandbox:

    def __init__(
        self,
        project_id: str,
        image: str,
        env: dict[str, str] | None = None,
        network: bool = True,
        attachments_dir: str | Path | None = None,
        mem_limit: str | None = None,
        pids_limit: int | None = None,
    ):
        self.project_id = project_id
        self.image = image
        self.env = {**DEFAULT_CONTAINER_ENV, **(env or {})}
        self.network = network
        self.mem_limit = mem_limit
        self.pids_limit = pids_limit
        self.attachments_dir = Path(attachments_dir) if attachments_dir is not None else None
        self._container = None
        self._client = None
        self._sdk = None
        self._preflight_complete = False
        self._container_name = task_container_name(project_id)
        self._volume_name = f"{self._container_name}-workspace"
        self._shared_network: str | None = None
        self._lock = threading.RLock()
        self._member_dirs: set[str] = set()
        self._exec_slots = threading.BoundedSemaphore(MAX_CONCURRENT_EXECS)
        self.output_limit = DEFAULT_OUTPUT_BYTES

    def _docker(self):
        if self._client is None:
            docker = _load_docker_sdk()
            try:
                client = docker.from_env()
            except Exception as exc:
                raise classify_docker_startup_error(
                    exc,
                    "configure Docker client",
                ) from exc
            self._sdk = docker
            self._client = client
        if not self._preflight_complete:
            ping = getattr(self._client, "ping", None)
            if callable(ping):
                try:
                    ping()
                except Exception as exc:
                    raise classify_docker_startup_error(
                        exc,
                        "contact Docker daemon",
                    ) from exc
            self._preflight_complete = True
        return self._client

    def preflight(self) -> None:
        """Validate Docker configuration/socket/daemon before solver reasoning."""

        self._docker()

    def _shared_network_name(self) -> str | None:
        configured = os.environ.get("IPC_MEMBER_DOCKER_NETWORK", "").strip()
        if configured:
            return configured
        hostname = os.environ.get("HOSTNAME", "").strip()
        if not hostname:
            return None
        try:
            current = self._docker().containers.get(hostname)
        except Exception:
            _recovery_logger.debug('Error handled in _shared_network_name', exc_info=True)
            return None
        networks = current.attrs.get("NetworkSettings", {}).get("Networks", {})
        if not networks:
            return None
        for name in networks:
            if name != "bridge":
                return name
        return next(iter(networks), None)

    def _image_matches(self, container, client) -> bool:
        attrs = getattr(container, "attrs", {}) or {}
        cfg_image = (attrs.get("Config") or {}).get("Image")
        if cfg_image and cfg_image == self.image:
            return True
        try:
            expected = client.images.get(self.image).id
            return bool(expected and attrs.get("Image") == expected)
        except Exception:
            return False

    def _is_compatible_container(self, container, client) -> bool:
        attrs = getattr(container, "attrs", {}) or {}
        init_ok = (attrs.get("HostConfig") or {}).get("Init") is True
        return bool(init_ok and self._image_matches(container, client))

    def _create_container(self, client):
        from docker.errors import ImageNotFound

        run_kwargs = {
            "image": self.image,
            "command": ["sleep", "infinity"],
            "detach": True,
            "name": self._container_name,
            "working_dir": "/",
            "init": True,
            "extra_hosts": {"host.docker.internal": "host-gateway"},
            "volumes": {self._volume_name: {"bind": WORKSPACE, "mode": "rw"}},
            "environment": dict(self.env) or None,
        }
        if self.mem_limit:
            run_kwargs["mem_limit"] = self.mem_limit
        if self.pids_limit:
            run_kwargs["pids_limit"] = int(self.pids_limit)
        if self.network:
            self._shared_network = self._shared_network_name()
            if self._shared_network:
                run_kwargs["network"] = self._shared_network
            else:
                run_kwargs["network_mode"] = "bridge"
        else:
            run_kwargs["network_mode"] = "none"
        try:
            container = client.containers.run(**run_kwargs)
        except ImageNotFound as exc:
            raise DockerImageError(
                f"task image '{self.image}' is unavailable; "
                "build the ipc-task-image service first",
                operation="create task container",
            ) from exc
        except Exception as exc:
            raise classify_docker_startup_error(
                exc,
                "create task container",
            ) from exc
        return container, True

    def start(self) -> None:
        with self._lock:
            if self._container is not None:
                return
            client = self._docker()
            from docker.errors import NotFound

            created = False
            container = None
            try:
                try:
                    existing = client.containers.get(self._container_name)
                    existing.reload()
                    mounts = getattr(existing, "attrs", {}).get("Mounts")
                    if mounts is not None and not any(m.get("Destination") == WORKSPACE for m in mounts):
                        raise DockerConfigurationError(
                            "legacy task container has no persistent workspace; export /workspace before recreating it",
                            operation="validate workspace persistence",
                        )
                    if self._is_compatible_container(existing, client):
                        container = existing
                        if getattr(container, "status", "running") != "running":
                            container.start()
                        networks = container.attrs.get("NetworkSettings", {}).get("Networks", {})
                        self._shared_network = next(
                            (name for name in networks if name != "bridge"), None
                        )
                    else:
                        attrs = getattr(existing, "attrs", {}) or {}
                        _recovery_logger.info(
                            "replacing legacy task container %s (init=%s) while preserving volume %s",
                            self._container_name,
                            (attrs.get("HostConfig") or {}).get("Init"),
                            self._volume_name,
                        )
                        with suppress(Exception):
                            existing.remove(force=True)
                        container, created = self._create_container(client)
                except NotFound:
                    container, created = self._create_container(client)
                except Exception as exc:
                    if isinstance(exc, SandboxStartupError):
                        raise
                    raise classify_docker_startup_error(
                        exc,
                        "inspect or start task container",
                    ) from exc

                self._container = container
                self._init_workspace(container)
                self._copy_attachments()
                self._install_runner(container)
            except Exception as exc:
                with suppress(Exception):
                    if created and container is not None:
                        container.remove(force=True)
                self._container = None
                if isinstance(exc, SandboxStartupError):
                    raise
                raise classify_docker_startup_error(
                    exc,
                    "initialize task container",
                ) from exc

    def attach_existing(self) -> bool:
        """Attach to an already running container without creating or starting one."""
        with self._lock:
            if self._container is not None:
                return True
            try:
                client = self._docker()
            except Exception:
                raise
            from docker.errors import NotFound

            try:
                container = client.containers.get(self._container_name)
                container.reload()
            except NotFound:
                return False
            if getattr(container, "status", "running") != "running":
                return False
            self._container = container
            return True

    @staticmethod
    def _is_container_gone_error(exc: Exception) -> bool:
        code = getattr(exc, "status_code", None) or getattr(
            getattr(exc, "response", None), "status_code", None
        )
        return code == 404

    def _init_workspace(self, container) -> None:
        setup = (
            f"mkdir -p {shlex.quote(ATTACHMENTS_DIR)} {shlex.quote(SHARED_DIR)} "
            f"&& if [ -d /opt/ipc-tools/tools ] && [ ! -e {WORKSPACE}/tools ]; then "
            f"ln -s /opt/ipc-tools/tools {WORKSPACE}/tools; fi "
            f"&& if [ -d /opt/ipc-tools/wordlists ] && [ ! -e {WORKSPACE}/wordlists ]; then "
            f"ln -s /opt/ipc-tools/wordlists {WORKSPACE}/wordlists; fi "
            f"&& if [ -f /tools.txt ]; then cp /tools.txt {WORKSPACE}/tools.txt; fi"
        )
        res = container.exec_run(["bash", "-lc", setup], workdir="/")
        if res.exit_code not in (0, None):
            detail = self._decode_output(res.output)
            raise DockerConfigurationError(
                f"failed to initialize task workspace: {detail.strip()}",
                operation="initialize task container",
            )

    def _install_runner(self, container) -> None:
        data = RUNNER_SOURCE.encode("utf-8")
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as tar:
            info = tarfile.TarInfo(name=RUNNER_FILENAME)
            info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data))
        stream.seek(0)
        container.put_archive("/opt", stream.getvalue())

    @staticmethod
    def _decode_output(output) -> str:
        if isinstance(output, tuple):
            out, err = output
            return b"\n".join(part for part in (out, err) if part).decode(errors="replace")
        if isinstance(output, bytes):
            return output.decode(errors="replace")
        return str(output)

    def put_paths(self, paths, dest: str = ATTACHMENTS_DIR) -> int:
        """Copy host files into the running container under dest."""

        files = [Path(p) for p in paths if Path(p).is_file()]
        if not files:
            return 0
        if self._container is None:
            self.start()
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as tar:
            for path in files:
                tar.add(path, arcname=path.name, recursive=False)
        stream.seek(0)
        self._container.put_archive(dest, stream.getvalue())
        return len(files)

    def _copy_attachments(self) -> None:
        if self._container is None or self.attachments_dir is None:
            return
        src = self.attachments_dir
        if not src.exists() or not src.is_dir():
            return
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as tar:
            for path in sorted(src.rglob("*"), key=lambda p: str(p.relative_to(src))):
                rel = path.relative_to(src)
                arcname = PurePosixPath(*rel.parts).as_posix()
                tar.add(path, arcname=arcname, recursive=False)
        stream.seek(0)
        self._container.put_archive(ATTACHMENTS_DIR, stream.getvalue())

    def stop(self) -> None:
        webui_proxy_manager.close_project(self.project_id)
        with self._lock:
            container = self._container
            if container is None and self._client is not None:
                with suppress(Exception):
                    container = self._client.containers.get(self._container_name)
            if container is not None:
                with suppress(Exception):
                    container.remove(force=True)
            self._container = None
            self._member_dirs.clear()

    def member_view(self, member: str) -> MemberSandbox:
        workdir = member_workdir(member)
        with self._lock:
            if workdir not in self._member_dirs:
                if self._container is None:
                    self.start()
                self._raw_exec(f"mkdir -p {shlex.quote(workdir)}", workdir="/", timeout=10)
                self._member_dirs.add(workdir)
        return MemberSandbox(self, member, workdir)

    def exec(self, command: str, workdir: str, timeout: int = 60) -> ExecResult:
        if self._container is None:
            self.start()
        return self._exec_via_runner(
            command, workdir=workdir, timeout=timeout,
            preview_bytes=8 * 1024 * 1024, out_dir=INTERNAL_OUT_DIR,
            keep_artifacts=False,
        )

    def _raw_exec(self, command: str, workdir: str, timeout: int = 60) -> ExecResult:
        if self._container is None:
            raise RuntimeError("task container is not running")
        return self._exec_via_runner(
            command, workdir=workdir, timeout=timeout,
            preview_bytes=8 * 1024 * 1024, out_dir=INTERNAL_OUT_DIR,
            keep_artifacts=False,
        )

    def _exec_via_runner(
        self, command: str, *, workdir: str, timeout: int, preview_bytes: int,
        out_dir: str, keep_artifacts: bool,
    ) -> ExecResult:
        container = self._container
        if container is None:
            raise RuntimeError("task container is not running")
        safe_timeout = max(1, int(timeout or 60))
        argv = [
            "python3", RUNNER_CONTAINER_PATH, "exec",
            "--cwd", str(workdir),
            "--timeout", str(safe_timeout),
            "--preview-bytes", str(max(512, int(preview_bytes))),
            "--dir", str(out_dir),
            "--keep-artifacts", "1" if keep_artifacts else "0",
            "--", command,
        ]
        with self._exec_slots:
            res = container.exec_run(
                argv, workdir="/", demux=True, environment=self.env or None
            )
        out, err = res.output if isinstance(res.output, tuple) else (res.output, None)
        stdout = out.decode(errors="replace") if out else ""
        stderr = err.decode(errors="replace") if err else ""
        if res.exit_code != 0:
            raise RuntimeError(
                f"sandbox runner failed (exit {res.exit_code}): {(stderr or stdout).strip()[:500]}"
            )
        try:
            payload = json.loads(stdout.strip())
            code = int(payload["exit_code"])
            return ExecResult(
                code,
                str(payload["stdout"]),
                str(payload["stderr"]),
                bool(payload.get("timed_out", False)),
                payload.get("artifacts") or {},
                payload.get("duration_seconds"),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(
                f"sandbox runner returned an invalid envelope: {(stdout or stderr)[:300]!r}"
            ) from exc

    def exec_bounded(self, command: str, workdir: str, timeout: int = 60) -> ExecResult:
        if self._container is None:
            self.start()
        limit = max(1024, int(getattr(self, "output_limit", DEFAULT_OUTPUT_BYTES)))
        return self._exec_via_runner(
            command,
            workdir=workdir,
            timeout=timeout,
            preview_bytes=limit // 2,
            out_dir=f"{WORKSPACE}/.ipc/output",
            keep_artifacts=True,
        )

    def _run_control_runner(
        self, args: list[str], *, retry_once: bool = False
    ) -> tuple[int, str, str]:
        container = self._container
        if container is None:
            raise RuntimeError("task container is not running")
        attempts = 2 if retry_once else 1
        result: tuple[int, str, str] = (1, "", "")
        for index in range(attempts):
            try:
                res = container.exec_run(
                    ["python3", RUNNER_CONTAINER_PATH, *args],
                    workdir="/", demux=True, environment=self.env or None,
                )
            except Exception:
                if index + 1 >= attempts:
                    raise
                time.sleep(0.15)
                continue
            out, err = res.output if isinstance(res.output, tuple) else (res.output, None)
            result = (
                int(res.exit_code or 0),
                out.decode(errors="replace") if out else "",
                err.decode(errors="replace") if err else "",
            )
            if result[0] == 0:
                return result
            if index + 1 < attempts:
                time.sleep(0.15)
        return result

    async def aexec(self, command: str, workdir: str, timeout: int = 60) -> ExecResult:
        return await asyncio.to_thread(self.exec, command, workdir=workdir, timeout=timeout)

    async def aexec_bounded(self, command: str, workdir: str, timeout: int = 60) -> ExecResult:
        return await asyncio.to_thread(
            self.exec_bounded, command, workdir=workdir, timeout=timeout
        )

    async def aread_page(
        self, path: str, *, workdir: str, offset: int = 0, limit: int = 8192
    ) -> dict:
        return await asyncio.to_thread(
            self.read_page, path, workdir=workdir, offset=offset, limit=limit
        )

    async def aexec_detached(self, job_id: str, command: str, workdir: str) -> int:
        return await asyncio.to_thread(self.exec_detached, job_id, command, workdir)

    async def ajob_state(self, job_id: str) -> dict:
        return await asyncio.to_thread(self.job_state, job_id)

    async def ajob_output(
        self, job_id: str, stream: str = "stdout", *, offset: int = 0,
        limit: int = 32_768,
    ) -> tuple[str, int]:
        return await asyncio.to_thread(
            self.job_output, job_id, stream, offset=offset, limit=limit
        )

    async def ajob_cancel(self, job_id: str) -> bool:
        return await asyncio.to_thread(self.job_cancel, job_id)

    async def awrite_file(self, workdir: str, rel_path: str, content: str) -> None:
        await asyncio.to_thread(self.write_file, workdir, rel_path, content)

    def read_page(self, path: str, *, workdir: str, offset: int = 0, limit: int = 8192) -> dict:
        target = str(PurePosixPath(workdir) / path) if not PurePosixPath(path).is_absolute() else path
        code, out, _ = self._run_control_runner(
            ["read-page", "--path", target, "--offset", str(int(offset)), "--limit", str(int(limit))]
        )
        if code != 0:
            raise ValueError("artifact is unavailable or outside this workspace")
        return json.loads(out)

    def exec_detached(
        self, job_id: str, command: str, workdir: str, timeout: int = DEFAULT_JOB_TIMEOUT
    ) -> int:
        """Start ``command`` under a supervised detached job runner with a bounded TTL."""
        if self._container is None:
            self.start()
        code, out, err = self._run_control_runner([
            "job-start", "--dir", job_dir(job_id), "--workdir", workdir,
            "--timeout", str(max(1, int(timeout or DEFAULT_JOB_TIMEOUT))), "--", command,
        ])
        if code != 0:
            raise RuntimeError(
                f"failed to start detached job: {(err or out).strip()}"
            )
        try:
            return int(out.strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise RuntimeError(
                f"detached job reported no pid: {out.strip()!r}"
            ) from exc

    @staticmethod
    def _lost_state() -> dict:
        return {"state": "lost", "exit_code": None, "pid": None, "stdout_bytes": 0, "stderr_bytes": 0}

    def job_state(self, job_id: str) -> dict:
        """Report a detached job's liveness and exit status from its files."""
        if not self.attach_existing():
            return self._lost_state()
        try:
            code, out, err = self._run_control_runner(
                ["job-state", "--dir", job_dir(job_id)], retry_once=True
            )
        except Exception as exc:
            if self._is_container_gone_error(exc):
                self._container = None
                return self._lost_state()
            raise
        if code != 0:
            raise RuntimeError(f"job-state probe failed (exit {code}): {(err or out).strip()[:300]}")
        return json.loads(out)

    def job_scan(self) -> dict | None:
        """Probe every job in this project in one container exec; None if container is not running."""
        if not self.attach_existing():
            return None
        try:
            code, out, err = self._run_control_runner(["job-scan"], retry_once=True)
        except Exception as exc:
            if self._is_container_gone_error(exc):
                self._container = None
                return None
            raise
        if code != 0:
            raise RuntimeError(f"job-scan failed (exit {code}): {(err or out).strip()[:300]}")
        return json.loads(out)

    def job_output(
        self, job_id: str, stream: str = "stdout", *, offset: int = 0,
        limit: int = 32_768,
    ) -> tuple[str, int]:
        """Read a job's output incrementally; returns ``(text, next_byte_offset)``."""
        if stream not in {"stdout", "stderr"}:
            raise ValueError("stream must be stdout or stderr")
        if not self.attach_existing():
            return "", max(0, offset)
        code, out, err = self._run_control_runner([
            "job-read", "--dir", job_dir(job_id), "--stream", stream,
            "--offset", str(max(0, int(offset))), "--limit", str(max(1, int(limit))),
        ], retry_once=True)
        if code != 0:
            raise RuntimeError(f"job-read failed (exit {code}): {(err or out).strip()[:300]}")
        payload = json.loads(out)
        return str(payload["text"]), int(payload["next_offset"])

    def job_cancel(self, job_id: str) -> bool:
        """Cancel a job's supervisor and whole process group."""
        if not self.attach_existing():
            return True
        try:
            code, _, _ = self._run_control_runner(
                ["job-cancel", "--dir", job_dir(job_id)], retry_once=True
            )
        except Exception as exc:
            if self._is_container_gone_error(exc):
                self._container = None
                return True
            raise
        return code == 0

    def write_file(self, workdir: str, rel_path: str, content: str) -> None:
        if self._container is None:
            self.start()
        path = str(PurePosixPath(workdir) / rel_path)
        data = content.encode("utf-8")
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as tar:
            info = tarfile.TarInfo(name=PurePosixPath(rel_path).name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        stream.seek(0)
        parent = str(PurePosixPath(path).parent)
        self._raw_exec(f"mkdir -p {shlex.quote(parent)}", workdir="/", timeout=10)
        self._container.put_archive(parent, stream.getvalue())

    def read_file(self, workdir: str, rel_path: str) -> str | None:
        res = self.exec(f"cat {shlex.quote(rel_path)}", workdir=workdir, timeout=15)
        if not res.ok:
            return None
        return res.stdout

    def proxy_target_host(self) -> str:
        if self._container is None:
            raise RuntimeError("task container is not running")
        if self._shared_network:
            return self._container_name
        networks = self._container.attrs.get("NetworkSettings", {}).get("Networks", {})
        for data in networks.values():
            ip = data.get("IPAddress", "")
            if ip:
                return ip
        return self._container_name


class MemberSandbox:
    """A per-Member view onto a shared TaskSandbox.

    Implements the Sandbox protocol (backend/sandbox/sandbox.py) by delegating
    to the task container with a fixed working directory.
    """

    def __init__(self, task: TaskSandbox, member: str, workdir: str):
        self._task = task
        self.member = member
        self.name = f"{task.project_id}-{member}"
        self.workdir = workdir

    def start(self) -> None:
        self._task.start()

    def exec(self, command: str, timeout: int = 60) -> ExecResult:
        return self._task.exec_bounded(command, workdir=self.workdir, timeout=timeout)

    def configure_output(self, limit: int) -> None:
        self._task.output_limit = max(1024, int(limit))

    def read_page(self, path: str, *, offset: int = 0, limit: int = 8192) -> dict:
        return self._task.read_page(path, workdir=self.workdir, offset=offset, limit=limit)

    async def aexec(self, command: str, timeout: int = 60) -> ExecResult:
        return await self._task.aexec_bounded(
            command, workdir=self.workdir, timeout=timeout
        )

    async def aread_page(
        self, path: str, *, offset: int = 0, limit: int = 8192
    ) -> dict:
        return await self._task.aread_page(
            path, workdir=self.workdir, offset=offset, limit=limit
        )

    async def aexec_detached(self, job_id: str, command: str) -> int:
        return await self._task.aexec_detached(job_id, command, self.workdir)

    async def ajob_state(self, job_id: str) -> dict:
        return await self._task.ajob_state(job_id)

    async def ajob_output(
        self, job_id: str, stream: str = "stdout", *, offset: int = 0,
        limit: int = 32_768,
    ) -> tuple[str, int]:
        return await self._task.ajob_output(
            job_id, stream, offset=offset, limit=limit
        )

    async def ajob_cancel(self, job_id: str) -> bool:
        return await self._task.ajob_cancel(job_id)

    def exec_detached(self, job_id: str, command: str) -> int:
        return self._task.exec_detached(job_id, command, workdir=self.workdir)

    def job_state(self, job_id: str) -> dict:
        return self._task.job_state(job_id)

    def job_scan(self) -> dict | None:
        return self._task.job_scan()

    def job_output(
        self, job_id: str, stream: str = "stdout", *, offset: int = 0,
        limit: int = 32_768,
    ) -> tuple[str, int]:
        return self._task.job_output(job_id, stream, offset=offset, limit=limit)

    def job_cancel(self, job_id: str) -> bool:
        return self._task.job_cancel(job_id)

    def publish(self, paths) -> int:
        """Copy host files into /workspace/attachments of this task container."""

        return self._task.put_paths(paths)

    def write_file(self, rel_path: str, content: str) -> None:
        self._task.write_file(self.workdir, rel_path, content)

    def read_file(self, rel_path: str) -> str | None:
        return self._task.read_file(self.workdir, rel_path)

    def stop(self) -> None:
        return None

    def visible_attachment_path(self, filename: str, original_path: str | None = None) -> str:
        safe_name = PurePosixPath(filename).name
        return str(PurePosixPath(ATTACHMENTS_DIR) / safe_name)

    def expose_webui(self, project_id: str, member: str, port: int) -> str:
        self._task.start()
        target_host = self._task.proxy_target_host()
        handle = webui_proxy_manager.register(project_id, member, target_host, port)
        return handle.url
