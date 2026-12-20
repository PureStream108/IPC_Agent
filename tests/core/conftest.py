"""Shared fixtures for the core domain."""

from __future__ import annotations

import pytest

from backend.core.state import AppState
from tests.support.config import write_mock_config


@pytest.fixture
def state(tmp_path):
    """An AppState rooted in tmp_path with the hermetic all-mock config.

    Database-backed core tests carry the ``postgres`` marker, so the root
    conftest empties the worker schema and exports IPC_DATABASE_URL before this
    fixture builds the pool.  The orchestrator is shut down before the state so
    no scheduler thread or pool outlives the test.
    """

    config_dir = write_mock_config(tmp_path / "config")
    app_state = AppState(root=tmp_path, config_dir=config_dir)
    app_state.pool.backend = "local"
    app_state.network.backend = "local"
    try:
        yield app_state
    finally:
        if app_state.orchestrator is not None:
            app_state.orchestrator.shutdown()
        app_state.close()
