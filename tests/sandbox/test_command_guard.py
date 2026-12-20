"""Every command on its way into a task container is judged in one place.

Two rule families decide a command: the host-path rule in
``backend.sandbox.command_policy`` (a command that reaches for the host or the
IPC deployment tree) and the destructive-command warning that reuses
``backend.pentest.guard``. ``backend.sandbox.guard.Guard`` is the single
decision point for both, so these tests drive that, and assert a refusal was
never handed to the sandbox: "blocked" only means something if nothing ran.

The containment section at the end pins the other half of the boundary:
production upgrades the host-backed sandbox to Docker unless
``IPC_ALLOW_LOCAL_SANDBOX`` explicitly opts in for offline development.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from backend.agent.job_service import JobService
from backend.core.config import LOCAL_SANDBOX_ENV, load_config
from backend.sandbox.command_policy import host_path_violation
from backend.sandbox.guard import PACKAGE_NAME_RE, Guard, command_guard


@pytest.mark.parametrize(
    "command",
    [
        # A Windows drive path named by a Member.
        "cat D:/Desktop/Codex/IPC_CTFAgent/.qa-artifacts/run/WriteUp.pdf",
        "type C:\\Windows\\win.ini",
        r"cat C:\Users\Administrator\AppData\Local\Temp\amber\grid.py",
        "python solve.py E:/ctf/chall.zip",
        "/d/Language/Python314/python solve.py",
        "cd /workspace/shared && /d/Language/Python314/python - << 'EOF'",
        # The IPC deployment tree and the privileged host mount.
        "chroot /host /bin/bash -lc id",
        "ls /host/etc/passwd",
        "cat data/artifacts/writeups/proj_1.md",
        "cat data/artifacts/writeups/proj_104.md",
        "ls .qa-artifacts",
        ("p='D:/Desktop/Codex/IPC_CTFAgent/.qa-artifacts/isctf-real-20260927-150115"
         "/artifacts/projects/proj_104/sandbox/shared/work_i001/ISCTF2025-WriteUp.pdf'"),
    ],
)
def test_host_path_rule_blocks_and_keeps_the_original_reason(command):
    """The message must stay identical: tests and the prompt quote it."""
    decision = command_guard.check(command)

    assert decision.blocked is True
    assert decision.rule == "host_path"
    assert decision.enforced is True
    assert decision.reason == host_path_violation(command)
    assert "task container" in decision.reason
    assert "command blocked" not in decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "ls -la /workspace/shared",
        "cd /workspace/shared && ls -la cover.png",
        "cat /flag",
        "python3 -c 'print(1)'",
        "python3 -c 'import numpy'",
        "cd /tmp/i031 && mkdir -p pg && python3 solve.py",
        "grep -ra flag /workspace/attachments",
        "pip install pymupdf",
        "curl -s http://10.0.3.15:8080/admin",
        # 081 PHP Deserialization: s:%d:"%s" used to be read as the drive d:.
        'python3 -c \'s="O:8:\\"stdClass\\":1:{s:8:\\"username\\";s:%d:\\"%s\\";}"\'',
        'php -r \'echo unserialize("O:8:\\"stdClass\\":1:{s:8:\\"u\\";s:4:\\"d:\\\\x\\";}");\'',
        'printf \'%d:\\"%s\\"\' 5 hello',
        'echo \'s:4:"d:\\x"\' | base64',
    ],
)
def test_container_commands_are_clean(command):
    """A deliverable-looking payload must not be mistaken for a host path."""
    decision = command_guard.check(command)

    assert decision.blocked is False
    assert decision.rule == ""
    assert decision.warned is False
    assert host_path_violation(command) is None


def test_a_serialized_prefix_does_not_excuse_a_real_host_path():
    """The payload exception covers the data token only, not the rest of the line."""

    command = 'echo \'s:4:"d:\\x"\' ; type C:\\Windows\\win.ini'
    assert host_path_violation(command) is not None
    assert host_path_violation('echo \'s:4:"d:\\x"\' ; cat data/artifacts/writeups/x.md')


def test_destructive_is_a_warning_until_the_mode_is_promoted():
    """A quoted payload string must not end a solve in the default mode."""

    command = "curl -s -d 'cmd=shutdown -h now' http://target.test/api"

    warning = Guard(mode="warn").check(command)
    assert warning.blocked is False
    assert warning.rule == "destructive"
    assert warning.warned is True

    enforced = Guard(mode="enforce").check(command)
    assert enforced.blocked is True
    assert enforced.rule == "destructive"
    assert enforced.enforced is True
    assert "destructive" in enforced.reason


def test_the_destructive_table_is_not_duplicated_in_the_sandbox():
    """One pattern source: backend.pentest.guard owns the signatures."""

    import backend.sandbox.guard as sandbox_guard

    with open(sandbox_guard.__file__, encoding="utf-8") as handle:
        source = handle.read()
    assert "mkfs" not in source
    assert "fork bomb" not in source


def test_an_empty_or_missing_command_is_allowed_through():
    """Both layers must treat a missing command as nothing to judge."""

    assert command_guard.check("").blocked is False
    assert command_guard.check(None).blocked is False
    assert host_path_violation("") is None
    assert host_path_violation(None) is None


@pytest.mark.parametrize(
    ("manager", "packages", "rule"),
    [
        ("curl | sh", ["x"], "install_manager"),
        ("pip", [], "install_packages"),
        ("pip", ["ok"] * 13, "install_packages"),
        ("pip", ["bad name"], "install_packages"),
    ],
)
def test_install_rule_rejects(manager, packages, rule):
    decision = command_guard.check_install(manager, packages)

    assert decision.blocked is True
    assert decision.rule == rule
    assert decision.reason


@pytest.mark.parametrize(
    ("manager", "packages"),
    [
        ("pip", ["pymupdf"]),
        ("apt", ["jq", "curl"]),
        ("npm", ["@scope/pkg"]),
    ],
)
def test_install_rule_accepts(manager, packages):
    decision = command_guard.check_install(manager, packages)
    assert decision.blocked is False
    assert command_guard.install_command(manager, packages).endswith(" ".join(packages))


def test_install_command_quotes_shell_metacharacters():
    """The name regex allows > and =, so an unquoted install would redirect."""

    assert PACKAGE_NAME_RE.fullmatch("pkg>shadow") is not None
    command = command_guard.install_command("pip", ["pkg>shadow"])
    assert "'pkg>shadow'" in command


class ExplodingStore:
    def start(self, *args, **kwargs):  # pragma: no cover - the assertion is the test
        raise AssertionError("the policy check must run before the job is recorded")


class ExplodingSandbox:
    def exec_detached(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("a blocked command reached the container")


def test_a_refused_job_never_reaches_the_container():
    service = JobService(ExplodingStore(), ExplodingSandbox(), "session-1")

    result = service.start("cat /host/etc/shadow")

    assert result["ok"] is False
    assert "blocked" in result["error"]


def test_a_refused_job_error_carries_the_rule_reason():
    service = JobService(ExplodingStore(), ExplodingSandbox(), "session-1")

    result = service.start("/d/Language/Python314/python solve.py")

    assert "host" in result["error"].lower()


# --- containment: the host-backed sandbox is opt-in only ---


def _config_dir(tmp_path: Path, backend: str) -> Path:
    directory = tmp_path / "config"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "config.yaml").write_text(
        "diamond:\n  api_format: mock\nruntime:\n"
        f"  sandbox_backend: {backend}\n",
        encoding="utf-8",
    )
    source = Path(__file__).resolve().parents[2] / "backend" / "config"
    for name in ("models.yaml", "limits.yaml"):
        shutil.copy(source / name, directory / name)
    return directory


def test_local_sandbox_backend_is_upgraded_to_docker(tmp_path, monkeypatch):
    monkeypatch.delenv(LOCAL_SANDBOX_ENV, raising=False)
    config = load_config(_config_dir(tmp_path, "local"))
    assert config.runtime.sandbox_backend == "docker"
    assert config.runtime.sandbox_backend_forced is True
    assert any("upgraded to 'docker'" in warning for warning in config.startup_warnings())
    assert not any("sandbox" in error for error in config.startup_errors())


def test_local_sandbox_backend_requires_an_explicit_opt_in(tmp_path, monkeypatch):
    monkeypatch.setenv(LOCAL_SANDBOX_ENV, "1")
    config = load_config(_config_dir(tmp_path, "local"))
    assert config.runtime.sandbox_backend == "local"
    assert config.runtime.sandbox_backend_forced is False
    assert config.startup_warnings() == []


def test_docker_sandbox_backend_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.delenv(LOCAL_SANDBOX_ENV, raising=False)
    config = load_config(_config_dir(tmp_path, "docker"))
    assert config.runtime.sandbox_backend == "docker"
    assert config.runtime.sandbox_backend_forced is False
    assert config.startup_warnings() == []
