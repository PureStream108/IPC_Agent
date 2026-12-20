from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

_worker_context: ContextVar[dict | None] = ContextVar('ipc_worker_observation_owner', default=None)


def current_worker() -> dict | None:
    return _worker_context.get()


@contextmanager
def worker_observation_scope(project_id: str, worker_id: int, slot: int, generation: int):
    token = _worker_context.set({'project_id': str(project_id), 'worker_id': int(worker_id), 'slot': int(slot), 'generation': int(generation)})
    try:
        yield
    finally:
        _worker_context.reset(token)


def link_observation(conn, project_id: str, observation_id: int) -> None:
    owner = current_worker()
    if not owner or owner['project_id'] != str(project_id):
        return
    conn.execute(
        '''INSERT INTO worker_observation_links(observation_id,worker_id,project_id) VALUES (%s,%s,%s) ON CONFLICT (observation_id,worker_id) DO NOTHING''',
        (int(observation_id), owner['worker_id'], project_id),
    )
