from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.core.config import load_config
from backend.core.start_mode import current_start_mode, normalize_start_mode, workspace_modes
from backend.ops.tools import _host_helper_image
from backend.persistence import startup
from backend.server import entrypoint
from tests.support.config import write_mock_config


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "pentest"),
        ("", "pentest"),
        ("   ", "pentest"),
        ("ALL", "all"),
        ("CTF", "ctf"),
        ("Pentest", "pentest"),
        (" ctF ", "ctf"),
    ],
)
def test_normalize_start_mode(raw, expected):
    assert normalize_start_mode(raw) == expected


def test_start_mode_reads_env_and_defaults_to_pentest(monkeypatch):
    monkeypatch.delenv("START_MODE", raising=False)
    assert current_start_mode() == "pentest"
    monkeypatch.setenv("START_MODE", "ALL")
    assert current_start_mode() == "all"
    assert workspace_modes() == ("ctf", "pentest")
    assert workspace_modes("CTF") == ("ctf",)
    assert workspace_modes("Pentest") == ("pentest",)


@pytest.mark.parametrize("raw", ["bogus", "ctf,pentest", "off"])
def test_invalid_start_mode_is_rejected(raw):
    with pytest.raises(ValueError, match="START_MODE must be ALL, CTF, or Pentest"):
        normalize_start_mode(raw)


def test_load_config_rejects_invalid_start_mode(tmp_path, monkeypatch):
    config_dir = write_mock_config(tmp_path / "config")
    monkeypatch.setenv("START_MODE", "bogus")
    with pytest.raises(ValueError, match="START_MODE"):
        load_config(config_dir)


def test_migration_heads_match_alembic():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[2]
    expected = set(ScriptDirectory.from_config(Config(str(root / "alembic.ini"))).get_heads())
    assert startup.migration_heads() == expected


class _FakeConnection:
    def __init__(self, rows=None, error=None):
        self.rows = rows if rows is not None else []
        self.error = error

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql):
        if self.error is not None:
            raise self.error
        return SimpleNamespace(fetchall=lambda: list(self.rows))


def _fake_psycopg(connection):
    return SimpleNamespace(connect=lambda *args, **kwargs: connection)


def test_schema_is_current_requires_the_single_head(monkeypatch):
    monkeypatch.setattr(startup, "migration_heads", lambda: {"head-a"})
    connection = _FakeConnection(rows=[("head-a",)])
    monkeypatch.setattr("psycopg.connect", lambda *args, **kwargs: connection)
    assert startup.schema_is_current() is True


def test_schema_is_current_rejects_old_or_multiple_versions(monkeypatch):
    monkeypatch.setattr(startup, "migration_heads", lambda: {"head-a"})
    monkeypatch.setattr("psycopg.connect", lambda *args, **kwargs: _FakeConnection(rows=[("old",)]))
    assert startup.schema_is_current() is False
    monkeypatch.setattr(startup, "migration_heads", lambda: {"head-a", "head-b"})
    assert startup.schema_is_current() is False


def test_schema_is_current_is_false_when_the_database_cannot_answer(monkeypatch):
    monkeypatch.setattr(startup, "migration_heads", lambda: {"head-a"})
    monkeypatch.setattr(
        "psycopg.connect", lambda *args, **kwargs: _FakeConnection(error=RuntimeError("no db"))
    )
    assert startup.schema_is_current() is False


def test_migrate_if_needed_skips_alembic_at_head(monkeypatch):
    monkeypatch.setattr(entrypoint, "schema_is_current", lambda: True)
    assert entrypoint.migrate_if_needed() is False


def test_migrate_if_needed_upgrades_on_the_slow_path(monkeypatch):
    monkeypatch.setattr(entrypoint, "schema_is_current", lambda: False)
    from alembic import command

    calls = []
    monkeypatch.setattr(command, "upgrade", lambda config, revision: calls.append((config.config_file_name, revision)))
    assert entrypoint.migrate_if_needed() is True
    assert calls == [(str(entrypoint.ALEMBIC_INI), "head")]


def test_main_starts_uvicorn_after_the_migration_check(monkeypatch):
    seen = {}
    monkeypatch.setattr(entrypoint, "migrate_if_needed", lambda: True)
    fake = SimpleNamespace(run=lambda target, **kwargs: seen.update(target=target, **kwargs))
    monkeypatch.setitem(__import__("sys").modules, "uvicorn", fake)
    assert entrypoint.main() == 0
    assert seen == {"target": "backend.server.app:app", "host": "0.0.0.0", "port": 8000}


def test_main_fails_closed_when_migration_fails(monkeypatch):
    monkeypatch.setattr(entrypoint, "migrate_if_needed", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert entrypoint.main() == 1


def test_host_helper_image_uses_the_mode_task_image(monkeypatch):
    monkeypatch.setenv("IPC_TASK_IMAGE", "ipc-task:CTF")
    monkeypatch.delenv("IPC_HOST_EXEC_IMAGE", raising=False)
    assert _host_helper_image(None) == "ipc-task:CTF"
