from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from psycopg.types.json import Jsonb

from backend.foundation import store as foundation_store
from backend.workers.models import (
    ACTIVE, EXPLORER, NEEDS_OPERATOR, STALLED, STOPPED,
    StateConflict, WorkerState, coerce_worker_state, plan_errors,
    candidate_errors, transition_errors, CONCLUSIONS,
)

DEFAULT_SLOTS = 3
DEFAULT_STALL_SECONDS = 1800
DEFAULT_STALL_TURNS = 6
DEFAULT_COOLDOWN_SECONDS = 1800
DEFAULT_STALL_EPISODES = 3
DEFAULT_WORK_LEASE_SECONDS = 1800


class LeaseLost(RuntimeError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _text(value: Any) -> str:
    return str(value or '').strip()


def _refs(value: Any) -> list:
    if not isinstance(value, list):
        return []
    return [item for item in value if item is not None and str(item).strip()]


class WorkerService:
    """Database-backed worker lifecycle. It never calls Diamond or an LLM."""

    def __init__(self, db, config=None, *, clock: Callable[[], datetime] | None = None,
                 owner: str | None = None, active_jobs_probe: Callable[[str, str, str], bool] | None = None):
        self.db = db
        self.config = config
        self.clock = clock or _now
        self.owner = owner or f'worker-loop:{uuid.uuid4().hex[:10]}'
        self.active_jobs_probe = active_jobs_probe

    def _runtime(self, name: str, default: Any) -> Any:
        runtime = getattr(self.config, 'runtime', None)
        value = getattr(runtime, name, default) if runtime is not None else default
        return default if value is None else value

    # -- bootstrap -------------------------------------------------------
    def bootstrap(self, project_id: str, member_names: list[str], *, capacity: int | None = None) -> dict:
        now = self.clock()
        configured = int(self._runtime('worker_capacity', self._runtime('max_members_per_project', DEFAULT_SLOTS)))
        usable = list(dict.fromkeys(str(name).strip() for name in member_names if str(name).strip()))
        cap = DEFAULT_SLOTS if capacity is None else int(capacity)
        cap = max(0, min(cap, configured, len(usable), DEFAULT_SLOTS))
        reason = None
        if configured < DEFAULT_SLOTS:
            reason = f'configured capacity is {configured}, fewer than {DEFAULT_SLOTS}'
        elif len(usable) < DEFAULT_SLOTS:
            reason = f'only {len(usable)} usable members are available'
        shortfall = [{'wanted': DEFAULT_SLOTS, 'capacity': cap, 'reason': reason or 'caller_capacity_below_three'}] if cap < DEFAULT_SLOTS else []
        with self.db.connect() as conn:
            inserted = conn.execute(
                '''INSERT INTO worker_bootstraps(project_id,status,capacity,started_slots,shortfall,created_at,updated_at)
                   VALUES (%s,'pending',%s,%s,%s,%s,%s) ON CONFLICT (project_id) DO NOTHING RETURNING project_id''',
                (project_id, cap, Jsonb([]), Jsonb(shortfall), now, now),
            ).fetchone()
            if not inserted:
                return self.bootstrap_row(conn, project_id) or {}
            started_slots = []
            for slot, member in enumerate(usable[:cap]):
                run = conn.execute(
                    '''INSERT INTO worker_runs(project_id,slot,generation,member,status,created_at,updated_at)
                       VALUES (%s,%s,1,%s,'active',%s,%s) ON CONFLICT (project_id,slot) DO NOTHING RETURNING id''',
                    (project_id, slot, member, now, now),
                ).fetchone()
                if not run:
                    continue
                state = conn.execute(
                    '''INSERT INTO worker_states(worker_id,project_id,slot,generation,phase,phase_revision,revision,status,created_at,updated_at)
                       VALUES (%s,%s,%s,1,'EXPLORER',1,1,'active',%s,%s) ON CONFLICT (project_id,slot) DO NOTHING RETURNING worker_id''',
                    (run['id'], project_id, slot, now, now),
                ).fetchone()
                if state:
                    started_slots.append(slot)
            conn.execute(
                'UPDATE worker_bootstraps SET started_slots=%s, updated_at=%s WHERE project_id=%s',
                (Jsonb(started_slots), now, project_id),
            )
            self._event(conn, project_id, None, None, 'bootstrap_created',
                        {'capacity': cap, 'shortfall': shortfall}, now)
            return self.bootstrap_row(conn, project_id) or {}

    def bootstrap_row(self, conn, project_id: str) -> dict | None:
        return conn.execute('SELECT * FROM worker_bootstraps WHERE project_id=%s', (project_id,)).fetchone()

    def get_bootstrap(self, project_id: str) -> dict | None:
        with self.db.connect() as conn:
            return self.bootstrap_row(conn, project_id)

    # -- upgrade adoption ------------------------------------------------
    def legacy_candidates(self, project_id: str) -> list[dict]:
        now = self.clock()
        with self.db.connect() as conn:
            return self._legacy_candidates(conn, project_id, now)

    def _legacy_candidates(self, conn, project_id: str, now: datetime) -> list[dict]:
        found: dict[str, dict] = {}

        def add(member, **values):
            name = _text(member)
            if not name:
                return
            item = found.setdefault(name, {'member': name, 'work_id': None, 'question': ''})
            for key, value in values.items():
                if value not in (None, '') and not item.get(key):
                    item[key] = value

        rows = conn.execute(
            """SELECT id, member, question, lease_owner, lease_token
               FROM foundation_work WHERE project_id=%s AND status='claimed' AND member IS NOT NULL
               ORDER BY CASE WHEN lease_expires_at>%s THEN 0 ELSE 1 END,
                        lease_expires_at DESC NULLS LAST, id DESC""",
            (project_id, now),
        ).fetchall()
        for row in rows:
            add(row['member'], work_id=int(row['id']), question=_text(row.get('question'))[:1000],
                lease_owner=row.get('lease_owner'), lease_token=row.get('lease_token'))
        rows = conn.execute(
            """SELECT member, intent_id FROM agent_jobs
               WHERE project_id=%s AND state IN ('starting','running') AND member IS NOT NULL
               ORDER BY id DESC""",
            (project_id,),
        ).fetchall()
        for row in rows:
            if not _text(row.get('intent_id')).startswith('worker:'):
                add(row['member'])
        prefix = f'member:{project_id}:'
        rows = conn.execute(
            """SELECT s.task_key FROM agent_sessions s
               WHERE s.kind='project' AND s.task_key LIKE %s
                 AND EXISTS (SELECT 1 FROM agent_session_writers w
                             WHERE w.session_id=s.id AND w.worker_kind='member'
                               AND w.lease_expires_at>%s)
               ORDER BY s.updated_at DESC""",
            (prefix + '%', now),
        ).fetchall()
        for row in rows:
            rest = _text(row.get('task_key'))[len(prefix):]
            add(rest.split(':', 1)[0])
        return list(found.values())

    def adopt_legacy(self, project_id: str, candidates: list[dict]) -> dict | None:
        now = self.clock()
        clean = []
        seen = set()
        for candidate in candidates or []:
            member = _text(candidate.get('member'))
            if member and member not in seen:
                seen.add(member)
                clean.append(dict(candidate, member=member))
        configured = int(self._runtime('worker_capacity', self._runtime('max_members_per_project', DEFAULT_SLOTS)))
        clean = clean[:max(0, min(configured, DEFAULT_SLOTS))]
        if not clean:
            return None
        with self.db.connect() as conn:
            existing = self.bootstrap_row(conn, project_id)
            if existing:
                return existing
            inserted = conn.execute(
                """INSERT INTO worker_bootstraps(project_id,status,capacity,started_slots,shortfall,
                                                   fallback,adopted,created_at,updated_at)
                   VALUES (%s,'complete',%s,%s,'[]'::jsonb,FALSE,TRUE,%s,%s)
                   ON CONFLICT (project_id) DO NOTHING RETURNING project_id""",
                (project_id, len(clean), Jsonb(list(range(len(clean)))), now, now),
            ).fetchone()
            if not inserted:
                return self.bootstrap_row(conn, project_id)
            for slot, candidate in enumerate(clean):
                member = candidate['member']
                run = conn.execute(
                    """INSERT INTO worker_runs(project_id,slot,generation,member,status,created_at,updated_at)
                       VALUES (%s,%s,1,%s,'active',%s,%s) RETURNING id""",
                    (project_id, slot, member, now, now),
                ).fetchone()
                work_id = None
                lease_state = {}
                if candidate.get('work_id') is not None:
                    live = conn.execute(
                        """SELECT id,lease_owner,lease_token FROM foundation_work
                           WHERE project_id=%s AND id=%s AND member=%s AND status='claimed'
                             AND lease_token IS NOT NULL AND lease_expires_at>%s""",
                        (project_id, int(candidate['work_id']), member, now),
                    ).fetchone()
                    if live:
                        work_id = int(live['id'])
                        lease_state = {
                            'lease_owner': live['lease_owner'], 'lease_token': live['lease_token'],
                            'work_id': work_id, 'slot': slot, 'generation': 1,
                        }
                focus = (candidate.get('question') or
                         'Continue the existing investigation from the current Foundation gaps and State frontier')[:1000]
                conn.execute(
                    """INSERT INTO worker_states(worker_id,project_id,slot,generation,phase,phase_revision,revision,
                                                 focus_question,next_action,status,current_work_id,lease_state,
                                                 initial_brief_consumed_at,created_at,updated_at)
                       VALUES (%s,%s,%s,1,'EXPLORER',1,1,%s,%s,'active',%s,%s,%s,%s,%s)""",
                    (run['id'], project_id, slot, focus,
                     'Read current Foundation and State, then continue or revise the adopted assignment; no new initial plan was issued',
                     work_id, Jsonb(lease_state), now, now, now),
                )
                self._event(conn, project_id, run['id'], slot, 'legacy_worker_adopted',
                            {'member': member, 'work_id': work_id, 'had_live_lease': bool(work_id)}, now)
            self._event(conn, project_id, None, None, 'legacy_adopted',
                        {'workers': len(clean), 'source_count': len(candidates or [])}, now)
            return self.bootstrap_row(conn, project_id)

    def _event(self, conn, project_id: str, worker_id: int | None, slot: int | None, kind: str, payload: dict, now: datetime) -> None:
        conn.execute(
            'INSERT INTO worker_events(project_id,worker_id,slot,kind,payload,created_at) VALUES (%s,%s,%s,%s,%s,%s)',
            (project_id, worker_id, slot, kind, Jsonb(payload), now),
        )

    def events(self, project_id: str, *, limit: int = 100) -> list[dict]:
        with self.db.connect() as conn:
            return conn.execute('SELECT * FROM worker_events WHERE project_id=%s ORDER BY id DESC LIMIT %s', (project_id, limit)).fetchall()

    # -- state reads -----------------------------------------------------
    def _state(self, conn, project_id: str, slot: int, *, lock: bool = False) -> dict | None:
        suffix = ' FOR UPDATE' if lock else ''
        return conn.execute(
            'SELECT s.*, r.member AS member, r.status AS run_status, r.session_ref AS session_ref FROM worker_states s JOIN worker_runs r ON r.id=s.worker_id WHERE s.project_id=%s AND s.slot=%s' + suffix,
            (project_id, int(slot)),
        ).fetchone()

    def get_state(self, project_id: str, slot: int) -> WorkerState:
        with self.db.connect() as conn:
            row = self._state(conn, project_id, slot)
        if not row:
            raise KeyError(f'worker slot {slot} not found')
        return coerce_worker_state(row)

    def list_states(self, project_id: str, *, conn=None) -> list[WorkerState]:
        def _read(connection):
            rows = connection.execute(
                'SELECT s.*, r.member AS member, r.status AS run_status FROM worker_states s JOIN worker_runs r ON r.id=s.worker_id WHERE s.project_id=%s ORDER BY s.slot',
                (project_id,),
            ).fetchall()
            return [coerce_worker_state(row) for row in rows]
        if conn is not None:
            return _read(conn)
        with self.db.connect() as own:
            return _read(own)

    # -- turn boundaries -------------------------------------------------
    def begin_turn(self, project_id: str, slot: int) -> WorkerState | None:
        now = self.clock()
        with self.db.connect() as conn:
            row = self._state(conn, project_id, slot, lock=True)
            if not row or row['status'] != ACTIVE or row['turn_active'] or row.get('run_status') != 'active':
                return None
            if self._has_active_jobs(project_id, row):
                return None
            mark = conn.execute('SELECT COALESCE(max(id),0) AS mark FROM worker_outcomes WHERE project_id=%s', (project_id,)).fetchone()['mark']
            conn.execute('UPDATE worker_runs SET generation=generation+1, updated_at=%s WHERE id=%s', (now, row['worker_id']))
            conn.execute(
                '''UPDATE worker_states SET generation=generation+1, turn_active=TRUE, turn_started_at=%s,
                   turn_start_outcome_id=%s, revision=revision+1, updated_at=%s WHERE worker_id=%s''',
                (now, mark, now, row['worker_id']),
            )
            row = self._state(conn, project_id, slot)
            row = self._drop_dead_lease(conn, row, now)
            self._event(conn, project_id, row['worker_id'], slot, 'turn_started', {'generation': row['generation']}, now)
            return coerce_worker_state(row)

    def _has_active_jobs(self, project_id: str, row: dict) -> bool:
        if self.active_jobs_probe is not None:
            return bool(self.active_jobs_probe(project_id, str(row.get('member') or ''), f"worker:{row['slot']}"))
        try:
            with self.db.connect() as conn:
                hit = conn.execute(
                    """SELECT 1 FROM agent_jobs WHERE project_id=%s AND member=%s AND intent_id=%s AND state IN ('starting','running') LIMIT 1""",
                    (project_id, str(row.get('member') or ''), f"worker:{row['slot']}"),
                ).fetchone()
            return hit is not None
        except Exception:
            return False

    def _drop_dead_lease(self, conn, row: dict, now: datetime) -> dict:
        work_id = row.get('current_work_id')
        if not work_id:
            return row
        lease = row.get('lease_state') or {}
        live = conn.execute(
            '''SELECT id FROM foundation_work WHERE project_id=%s AND id=%s AND status='claimed' AND lease_owner=%s AND lease_token=%s AND lease_expires_at>%s''',
            (row['project_id'], int(work_id), lease.get('lease_owner'), lease.get('lease_token'), now),
        ).fetchone()
        if live:
            return row
        conn.execute('UPDATE worker_states SET current_work_id=NULL, lease_state=%s::jsonb, revision=revision+1, updated_at=%s WHERE worker_id=%s', (json.dumps({}), now, row['worker_id']))
        self._event(conn, row['project_id'], row['worker_id'], row['slot'], 'lease_lost', {'work_id': int(work_id)}, now)
        return self._state(conn, row['project_id'], row['slot'])

    def finish_turn(self, project_id: str, slot: int, generation: int, *, completed: bool = True, error: str = '') -> WorkerState | None:
        now = self.clock()
        with self.db.connect() as conn:
            row = self._state(conn, project_id, slot, lock=True)
            if not row or int(row['generation']) != int(generation):
                return None
            if not row.get('turn_active'):
                return coerce_worker_state(row)
            outcomes = conn.execute(
                'SELECT count(*) AS n FROM worker_outcomes WHERE project_id=%s AND worker_id=%s AND id>%s',
                (project_id, row['worker_id'], int(row['turn_start_outcome_id'] or 0)),
            ).fetchone()['n']
            turns = int(row['turns_total'] or 0)
            idle = int(row['idle_turns'] or 0)
            if completed:
                turns += 1
                idle = 0 if int(outcomes) > 0 else idle + 1
                conn.execute('INSERT INTO worker_turns(project_id,worker_id,slot,outcome_count,completed_at) VALUES (%s,%s,%s,%s,%s)', (project_id, row['worker_id'], slot, int(outcomes), now))
            conn.execute(
                '''UPDATE worker_states SET turn_active=FALSE, turns_total=%s, idle_turns=%s, last_turn_completed_at=%s, revision=revision+1, updated_at=%s WHERE worker_id=%s''',
                (turns, idle, now if completed else row.get('last_turn_completed_at'), now, row['worker_id']),
            )
            self._event(conn, project_id, row['worker_id'], slot, 'turn_finished', {'completed': bool(completed), 'outcomes': int(outcomes), 'error': _text(error)[:500]}, now)
            return coerce_worker_state(self._state(conn, project_id, slot))

    def recover_turn_flags(self, project_id: str | None = None) -> int:
        with self.db.connect() as conn:
            if project_id:
                result = conn.execute('UPDATE worker_states SET turn_active=FALSE, updated_at=%s WHERE project_id=%s AND turn_active=TRUE RETURNING worker_id', (self.clock(), project_id)).fetchall()
            else:
                result = conn.execute('UPDATE worker_states SET turn_active=FALSE, updated_at=%s WHERE turn_active=TRUE RETURNING worker_id', (self.clock(),)).fetchall()
            return len(result)

    def _actor(self, row: dict | None, generation: int | None, *, turn: bool = True) -> dict:
        if not row:
            raise StateConflict('worker state missing')
        if generation is not None and int(row['generation']) != int(generation):
            raise StateConflict('stale worker generation')
        if turn and not row.get('turn_active'):
            raise StateConflict('worker turn is not active')
        return row

    # -- state tools -----------------------------------------------------
    def transition(self, project_id: str, slot: int, generation: int, target: str, *,
                   expected_revision: int, artifact: dict | None = None, candidates: Any = None,
                   plan: Any = None, focus_question: str | None = None, next_action: str | None = None,
                   exit_conditions: list | None = None) -> WorkerState:
        now = self.clock()
        with self.db.connect() as conn:
            row = self._actor(self._state(conn, project_id, slot, lock=True), generation)
            if int(expected_revision) != int(row['revision']):
                raise StateConflict(f"stale worker revision {expected_revision}; current is {row['revision']}")
            state = coerce_worker_state(row)
            errors = transition_errors(state, target, artifact=artifact, candidates=candidates, plan=plan)
            if errors:
                raise ValueError('; '.join(errors))
            new_candidates = state.candidates if candidates is None else candidates
            new_plan = state.plan if plan is None else plan
            conn.execute(
                '''UPDATE worker_states SET phase=%s, phase_revision=phase_revision+1, revision=revision+1,
                   candidates=%s, plan=%s, phase_artifact=%s, focus_question=%s, next_action=%s,
                   exit_conditions=%s, updated_at=%s WHERE worker_id=%s''',
                (target, Jsonb(new_candidates), Jsonb(new_plan), Jsonb(artifact or {}),
                 state.focus_question if focus_question is None else _text(focus_question),
                 state.next_action if next_action is None else _text(next_action),
                 Jsonb(state.exit_conditions if exit_conditions is None else list(exit_conditions)), now, row['worker_id']),
            )
            self._event(conn, project_id, row['worker_id'], slot, 'phase_transition', {'from': state.phase, 'to': target, 'revision': int(row['revision']) + 1}, now)
            return coerce_worker_state(self._state(conn, project_id, slot))

    def set_focus(self, project_id: str, slot: int, generation: int, *, expected_revision: int,
                  focus_question: str | None = None, next_action: str | None = None,
                  exit_conditions: list | None = None, candidates: Any = None, plan: Any = None) -> WorkerState:
        now = self.clock()
        with self.db.connect() as conn:
            row = self._actor(self._state(conn, project_id, slot, lock=True), generation)
            if int(expected_revision) != int(row['revision']):
                raise StateConflict(f"stale worker revision {expected_revision}; current is {row['revision']}")
            state = coerce_worker_state(row)
            if candidates is not None:
                errors = candidate_errors(candidates)
                if errors:
                    raise ValueError('; '.join(errors))
            if plan is not None:
                errors = plan_errors(plan)
                if errors:
                    raise ValueError('; '.join(errors))
            conn.execute(
                '''UPDATE worker_states SET revision=revision+1, phase_revision=phase_revision+1, focus_question=%s,
                   next_action=%s, exit_conditions=%s, candidates=%s, plan=%s, updated_at=%s WHERE worker_id=%s''',
                (_text(focus_question) if focus_question is not None else state.focus_question,
                 _text(next_action) if next_action is not None else state.next_action,
                 Jsonb(state.exit_conditions if exit_conditions is None else list(exit_conditions)),
                 Jsonb(state.candidates if candidates is None else candidates),
                 Jsonb(state.plan if plan is None else plan), now, row['worker_id']),
            )
            self._event(conn, project_id, row['worker_id'], slot, 'focus_updated', {'focus_question': _text(focus_question)[:500], 'next_action': _text(next_action)[:500]}, now)
            return coerce_worker_state(self._state(conn, project_id, slot))

    def set_status(self, project_id: str, slot: int, generation: int, status: str, *,
                   expected_revision: int, reason: str = '') -> WorkerState:
        now = self.clock()
        if status not in ('active', 'waiting', 'blocked'):
            raise ValueError('worker tools may only report active, waiting or blocked')
        with self.db.connect() as conn:
            row = self._actor(self._state(conn, project_id, slot, lock=True), generation)
            if int(expected_revision) != int(row['revision']):
                raise StateConflict('stale worker revision')
            conn.execute('UPDATE worker_states SET status=%s, waiting_reason=%s, blockers=%s, revision=revision+1, updated_at=%s WHERE worker_id=%s', (status, _text(reason), Jsonb([_text(reason)] if status == 'blocked' and reason else []), now, row['worker_id']))
            self._event(conn, project_id, row['worker_id'], slot, 'status_changed', {'status': status, 'reason': _text(reason)[:500]}, now)
            return coerce_worker_state(self._state(conn, project_id, slot))

    # -- leases ----------------------------------------------------------
    def _lease_is_live(self, conn, project_id: str, work_id: int, lease: dict) -> bool:
        return conn.execute(
            '''SELECT id FROM foundation_work WHERE project_id=%s AND id=%s AND status='claimed' AND lease_owner=%s AND lease_token=%s AND lease_expires_at>%s''',
            (project_id, int(work_id), lease.get('lease_owner'), lease.get('lease_token'), self.clock()),
        ).fetchone() is not None

    def claim_work(self, project_id: str, slot: int, generation: int, *, work_id: int | None = None) -> dict:
        now = self.clock()
        with self.db.connect() as conn:
            row = self._actor(self._state(conn, project_id, slot, lock=True), generation)
            current = row.get('current_work_id')
            if current and self._lease_is_live(conn, project_id, int(current), row.get('lease_state') or {}):
                work = foundation_store.work_row(conn, project_id, current)
                lease = dict(row.get('lease_state') or {})
                return {'work_id': int(current), 'item_key': getattr(work, 'item_key', ''), 'question': getattr(work, 'question', ''),
                        'lease_owner': lease.get('lease_owner'), 'lease_token': lease.get('lease_token'), 'already_held': True}
            if current:
                conn.execute('UPDATE worker_states SET current_work_id=NULL, lease_state=%s::jsonb WHERE worker_id=%s', (json.dumps({}), row['worker_id']))
            foundation_store.expire_work(conn, project_id)
            candidates = []
            if work_id is not None:
                wanted = foundation_store.work_row(conn, project_id, work_id)
                if wanted is None:
                    raise ValueError('work item not found')
                candidates = [wanted]
            else:
                candidates = foundation_store.open_work(conn, project_id)
            timeout = int(self._runtime('worker_work_lease_seconds', DEFAULT_WORK_LEASE_SECONDS))
            for work in candidates:
                if work.status not in ('open', 'claimed'):
                    continue
                owner = f"{self.owner}:{project_id}:{slot}:{generation}:{uuid.uuid4().hex[:8]}"
                token = foundation_store.claim_work(conn, project_id, work.id, row.get('member') or f'worker-{slot}', lease_owner=owner, timeout=timeout)
                if not token:
                    continue
                lease = {'lease_owner': owner, 'lease_token': token, 'work_id': int(work.id), 'slot': slot, 'generation': int(generation)}
                conn.execute('UPDATE worker_states SET current_work_id=%s, lease_state=%s, revision=revision+1, updated_at=%s WHERE worker_id=%s', (int(work.id), Jsonb(lease), now, row['worker_id']))
                self._event(conn, project_id, row['worker_id'], slot, 'work_claimed', {'work_id': int(work.id), 'item_key': work.item_key}, now)
                return {'work_id': int(work.id), 'item_key': work.item_key, 'question': work.question, 'lease_owner': owner, 'lease_token': token, 'already_held': False}
            raise ValueError('no claimable Foundation work is available')

    def release_work(self, project_id: str, slot: int, generation: int) -> WorkerState:
        now = self.clock()
        with self.db.connect() as conn:
            row = self._actor(self._state(conn, project_id, slot, lock=True), generation)
            current = row.get('current_work_id')
            lease = row.get('lease_state') or {}
            if current:
                foundation_store.release_work(conn, project_id, int(current), lease_owner=lease.get('lease_owner') or '', lease_token=lease.get('lease_token') or '', status='open')
                conn.execute('UPDATE worker_states SET current_work_id=NULL, lease_state=%s::jsonb, revision=revision+1, updated_at=%s WHERE worker_id=%s', (json.dumps({}), now, row['worker_id']))
                self._event(conn, project_id, row['worker_id'], slot, 'work_released', {'work_id': int(current)}, now)
            return coerce_worker_state(self._state(conn, project_id, slot))

    def heartbeat_work(self, project_id: str, slot: int, generation: int) -> bool:
        with self.db.connect() as conn:
            row = self._state(conn, project_id, slot, lock=True)
            self._actor(row, generation)
            current = row.get('current_work_id')
            if not current:
                return True
            lease = row.get('lease_state') or {}
            timeout = int(self._runtime('worker_work_lease_seconds', DEFAULT_WORK_LEASE_SECONDS))
            ok = foundation_store.heartbeat_work(conn, project_id, int(current), lease_owner=lease.get('lease_owner') or '', lease_token=lease.get('lease_token') or '', timeout=timeout)
            if not ok:
                conn.execute('UPDATE worker_states SET current_work_id=NULL, lease_state=%s::jsonb, revision=revision+1, updated_at=%s WHERE worker_id=%s', (json.dumps({}), self.clock(), row['worker_id']))
                self._event(conn, project_id, row['worker_id'], slot, 'lease_lost', {'work_id': int(current)}, self.clock())
            return bool(ok)

    def current_lease(self, project_id: str, slot: int) -> dict:
        state = self.get_state(project_id, slot)
        return dict(state.lease_state or {})

    # -- outcome ledger --------------------------------------------------
    def _apply_outcome(self, conn, out: dict, now: datetime) -> None:
        conn.execute(
            '''UPDATE worker_states SET idle_turns=0, last_outcome_at=%s, last_outcome_watermark=%s, consecutive_stall_episodes=0,
               next_advisor_eligible_at=NULL, status=CASE WHEN status='stalled' THEN 'active' ELSE status END, revision=revision+1, updated_at=%s
               WHERE worker_id=%s''',
            (now, int(out.get('observation_id') or 0), now, out['worker_id']),
        )
        conn.execute("UPDATE advisor_requests SET status='abandoned', updated_at=%s WHERE project_id=%s AND worker_id=%s AND reason='stall' AND status='pending'", (now, out['project_id'], out['worker_id']))
        self._event(conn, out['project_id'], out['worker_id'], out['slot'], 'outcome_recorded', {'outcome_id': int(out['id']), 'kind': out['kind'], 'source_ref': out['source_ref']}, now)

    def _insert_outcome(self, conn, *, project_id: str, worker_id: int, slot: int, kind: str, source_kind: str, source_ref: str, observation_id: int | None, dedupe_key: str, payload: dict | None = None, now: datetime) -> bool:
        row = conn.execute(
            '''INSERT INTO worker_outcomes(project_id,worker_id,slot,kind,source_kind,source_ref,observation_id,dedupe_key,payload,occurred_at,created_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (project_id,dedupe_key) DO NOTHING RETURNING *''',
            (project_id, worker_id, slot, kind, source_kind, source_ref, observation_id, dedupe_key, Jsonb(payload or {}), now, now),
        ).fetchone()
        if row:
            self._apply_outcome(conn, row, now)
            return True
        return False

    def record_coverage_outcome(self, project_id: str, slot: int, generation: int, record_id: str) -> bool:
        now = self.clock()
        with self.db.connect() as conn:
            row = self._actor(self._state(conn, project_id, slot, lock=True), generation)
            record = conn.execute("SELECT id,state,data FROM pentest_records WHERE project_id=%s AND kind='coverage' AND id=%s", (project_id, str(record_id))).fetchone()
            if not record or str(record.get('state')) != 'tested':
                return False
            data = record.get('data') or {}
            if not _refs(data.get('evidence_ids') or data.get('evidence')):
                return False
            return self._insert_outcome(conn, project_id=project_id, worker_id=row['worker_id'], slot=slot, kind='coverage_tested', source_kind='pentest_record', source_ref=str(record['id']), observation_id=None, dedupe_key=f"coverage:{record['id']}", payload={'state': 'tested', 'asset_id': data.get('asset_id'), 'test': data.get('test')}, now=now)

    def reconcile_outcomes(self, project_id: str, worker_id: int | None = None) -> list[dict]:
        now = self.clock()
        inserted: list[dict] = []
        with self.db.connect() as conn:
            clause = ' AND l.worker_id=%s' if worker_id is not None else ''
            params: list[Any] = [project_id] + ([int(worker_id)] if worker_id is not None else [])
            observations = conn.execute(
                '''SELECT o.id,o.kind,o.source_kind,o.source_ref,o.payload,l.worker_id,l.project_id,w.slot
                   FROM worker_observation_links l JOIN foundation_observations o ON o.id=l.observation_id AND o.project_id=l.project_id
                   JOIN worker_runs w ON w.id=l.worker_id
                   WHERE l.project_id=%s AND o.kind IN ('evidence_recorded','finding_recorded','finding_rejected','flag_accepted')''' + clause,
                tuple(params),
            ).fetchall()
            for obs in observations:
                kind = obs['kind']
                payload = obs.get('payload') or {}
                if kind == 'evidence_recorded' and not _text(payload.get('digest')):
                    continue
                if kind == 'finding_recorded' and _text(payload.get('state')).lower() not in ('confirmed', 'verified'):
                    continue
                outcome_kind = {'evidence_recorded': 'new_evidence', 'finding_recorded': 'finding_confirmed', 'finding_rejected': 'finding_rejected', 'flag_accepted': 'flag_accepted'}[kind]
                if self._insert_outcome(conn, project_id=project_id, worker_id=obs['worker_id'], slot=obs['slot'], kind=outcome_kind, source_kind='foundation_observation', source_ref=str(obs['source_ref']), observation_id=obs['id'], dedupe_key=f"obs:{obs['id']}:{kind}", payload={'observation_kind': kind, 'digest': payload.get('digest')}, now=now):
                    inserted.append({'worker_id': obs['worker_id'], 'kind': outcome_kind, 'source_ref': str(obs['source_ref']), 'observation_id': obs['id']})
            supported = conn.execute(
                '''SELECT j.item_key,j.watermark,l.worker_id,l.project_id,w.slot FROM foundation_judgments j
                    JOIN foundation_items i ON i.project_id=j.project_id AND i.item_key=j.item_key AND i.required=TRUE
                   JOIN worker_observation_links l ON l.observation_id=j.watermark AND l.project_id=j.project_id
                   JOIN worker_runs w ON w.id=l.worker_id
                   WHERE j.project_id=%s AND j.result='supported' AND j.watermark>0''' + clause,
                tuple(params),
            ).fetchall()
            for item in supported:
                if self._insert_outcome(conn, project_id=project_id, worker_id=item['worker_id'], slot=item['slot'], kind='required_item_supported', source_kind='foundation_judgment', source_ref=str(item['item_key']), observation_id=int(item['watermark']), dedupe_key=f"judgment:{item['item_key']}:{item['watermark']}", payload={'item_key': item['item_key']}, now=now):
                    inserted.append({'worker_id': item['worker_id'], 'kind': 'required_item_supported', 'source_ref': str(item['item_key']), 'observation_id': int(item['watermark'])})
        return inserted

    def outcomes(self, project_id: str, *, worker_id: int | None = None, limit: int = 200) -> list[dict]:
        with self.db.connect() as conn:
            if worker_id is None:
                return conn.execute('SELECT * FROM worker_outcomes WHERE project_id=%s ORDER BY id DESC LIMIT %s', (project_id, limit)).fetchall()
            return conn.execute('SELECT * FROM worker_outcomes WHERE project_id=%s AND worker_id=%s ORDER BY id DESC LIMIT %s', (project_id, worker_id, limit)).fetchall()

    def outcome_watermark(self, conn, project_id: str, worker_id: int | None = None) -> int:
        if worker_id is None:
            row = conn.execute('SELECT COALESCE(max(id),0) AS mark FROM worker_outcomes WHERE project_id=%s', (project_id,)).fetchone()
        else:
            row = conn.execute('SELECT COALESCE(max(id),0) AS mark FROM worker_outcomes WHERE project_id=%s AND worker_id=%s', (project_id, worker_id)).fetchone()
        return int(row['mark'] if row else 0)

    # -- inbox -----------------------------------------------------------
    def inbox(self, project_id: str, slot: int, *, status: str = 'unread', conn=None) -> list[dict]:
        def _read(connection):
            return connection.execute(
                '''SELECT i.*, b.kind AS brief_kind, b.payload AS brief_payload FROM worker_inbox i JOIN advisor_briefs b ON b.id=i.brief_id
                   WHERE i.project_id=%s AND i.worker_slot=%s AND i.status=%s ORDER BY i.id''',
                (project_id, int(slot), status),
            ).fetchall()
        if conn is not None:
            return _read(conn)
        with self.db.connect() as own:
            return _read(own)

    def decide_brief(self, project_id: str, slot: int, generation: int, inbox_id: int, *,
                     decision: str, reason: str = '', expected_revision: int | None = None,
                     initial_question: str | None = None, next_action: str | None = None) -> WorkerState:
        now = self.clock()
        if decision not in ('accepted', 'declined', 'continue_own', 'replaced_question'):
            raise ValueError('decision must be accepted, declined, continue_own or replaced_question')
        if decision in ('declined', 'continue_own', 'replaced_question') and not _text(reason):
            raise ValueError('declining or adapting advice needs a reason')
        with self.db.connect() as conn:
            row = self._actor(self._state(conn, project_id, slot, lock=True), generation)
            if expected_revision is not None and int(expected_revision) != int(row['revision']):
                raise StateConflict('stale worker revision')
            inbox = conn.execute('SELECT * FROM worker_inbox WHERE project_id=%s AND worker_slot=%s AND id=%s', (project_id, slot, inbox_id)).fetchone()
            if not inbox:
                raise ValueError('brief not in this worker inbox')
            if inbox['status'] == 'consumed':
                decision_value = inbox.get('decision')
                if decision_value == decision:
                    return coerce_worker_state(row)
                raise StateConflict('brief was already decided')
            brief = conn.execute('SELECT * FROM advisor_briefs WHERE id=%s', (inbox['brief_id'],)).fetchone()
            brief_payload = brief.get('payload') or {}
            consumed = list(row.get('consumed_brief_ids') or [])
            if inbox['brief_id'] not in consumed:
                consumed.append(inbox['brief_id'])
            conn.execute('UPDATE worker_inbox SET status=%s, decision=%s, decision_reason=%s, consumed_at=%s WHERE id=%s', ('dismissed' if decision in ('declined', 'continue_own', 'replaced_question') else 'consumed', decision, _text(reason)[:1000], now, inbox_id))
            if brief.get('kind') == 'bootstrap' and not row.get('initial_brief_consumed_at'):
                conn.execute('UPDATE worker_states SET initial_brief_consumed_at=%s WHERE worker_id=%s', (now, row['worker_id']))
            focus = _text(initial_question or brief_payload.get('initial_question') or brief_payload.get('direction')) if decision != 'declined' else _text(row.get('focus_question'))
            nxt = _text(next_action) if next_action is not None else _text(row.get('next_action'))
            if decision not in ('declined',) and (initial_question or brief.get('kind') == 'bootstrap'):
                # Advice becomes the worker's own open question, not a Foundation fact.
                conn.execute('UPDATE worker_states SET focus_question=%s, next_action=%s, consumed_brief_ids=%s, revision=revision+1, updated_at=%s WHERE worker_id=%s', (focus or row.get('focus_question'), nxt, Jsonb(consumed), now, row['worker_id']))
            else:
                conn.execute('UPDATE worker_states SET consumed_brief_ids=%s, revision=revision+1, updated_at=%s WHERE worker_id=%s', (Jsonb(consumed), now, row['worker_id']))
            self._event(conn, project_id, row['worker_id'], slot, 'brief_decided', {'brief_id': inbox['brief_id'], 'decision': decision, 'reason': _text(reason)[:500]}, now)
            return coerce_worker_state(self._state(conn, project_id, slot))

    def brief_metrics(self, project_id: str) -> list[dict]:
        with self.db.connect() as conn:
            return conn.execute("SELECT decision, count(*) AS n FROM worker_inbox WHERE project_id=%s AND status<>'unread' GROUP BY decision ORDER BY decision", (project_id,)).fetchall()
