from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable

from psycopg.types.json import Jsonb

from backend.workers.models import ACTIVE, NEEDS_OPERATOR, STALLED, WorkerState
from backend.workers.service import DEFAULT_COOLDOWN_SECONDS, DEFAULT_STALL_EPISODES, DEFAULT_STALL_SECONDS, DEFAULT_STALL_TURNS, WorkerService

ADVICE_FORBIDDEN = {'actions', 'action', 'command', 'goal', 'kind', 'add_goal', 'plan_work', 'add_intent', 'dispatch_member', 'stop_member', 'goaler', 'planner'}
BRIEF_KINDS = ('bootstrap', 'stall')


class AdviceError(ValueError):
    pass


SYSTEM_PROMPT = '''你是受门控的探索顾问，不是调度器。你只能给一个或多个 worker 提供待验证的数据与建议。
不得输出或执行派工、停止 worker、写 Foundation、修改 State、修改合同或宣布完成。
只输出一个 JSON 对象，不要 Markdown：
{"reason":"...","workers":[{"slot":0,"direction":"...","hypotheses":[{"claim":"...","why":"...","refs":["现有 ref"]}],"probes":[{"probe":"...","why":"...","refs":["..."]}],"dead_ends":[{"path":"...","why":"...","refs":["..."]}],"goal_proposals":[{"change":"...","reason":"...","refs":["..."]}],"next_question":"..."}]}
规则：每个需要建议的 worker 恰好一个条目；bootstrap 要给每个已有 slot 不同且具体的初始方向 direction。
建议只是建议：引用 snapshot 里真实存在的 id/ref，不编造证据；hypotheses 不是事实，goal_proposals 不是已批准的合同修订。
不要重新接管队列，不要输出 workers 之外的动作，不要把工具数/消息数当进展。拒绝对范围外目标或评测平台的探测。
如果 snapshot 的 Foundation 没证明，就不要写已证明。尽量简短。'''


def _text(value: Any) -> str:
    return str(value or '').strip()


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _refs(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise AdviceError('refs must be a list')
    return [_text(item) for item in value if _text(item)][:12]


def _forbidden_in(value: Any, path: str = '') -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in ADVICE_FORBIDDEN:
                found.append(f'{path}.{key}' if path else str(key))
            found.extend(_forbidden_in(item, f'{path}.{key}' if path else str(key)))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_forbidden_in(item, f'{path}[{index}]'))
    return found


def _claim_list(value: Any, name: str, fields: tuple[str, ...], limit: int = 8) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise AdviceError(f'{name} must be a list')
    result: list[dict] = []
    for index, item in enumerate(value[:limit]):
        if not isinstance(item, dict):
            raise AdviceError(f'{name}[{index}] must be an object')
        clean: dict[str, Any] = {}
        for key in fields:
            value_text = _text(item.get(key))
            if not value_text:
                raise AdviceError(f'{name}[{index}].{key} is required')
            clean[key] = value_text[:1000]
        clean['refs'] = _refs(item.get('refs') or [])
        result.append(clean)
    return result


def validate_advice(data: Any, *, slots: list[int], bootstrap: bool) -> dict:
    if not isinstance(data, dict):
        raise AdviceError('advice must be a JSON object')
    forbidden = _forbidden_in(data)
    if forbidden:
        raise AdviceError('action fields are not allowed in advice: ' + ', '.join(forbidden[:5]))
    workers = data.get('workers')
    if not isinstance(workers, list):
        raise AdviceError('workers must be a list')
    cleaned: dict[int, dict] = {}
    for item in workers:
        if not isinstance(item, dict):
            raise AdviceError('worker advice must be an object')
        try:
            slot = int(item.get('slot'))
        except (TypeError, ValueError):
            raise AdviceError('worker advice needs an integer slot') from None
        if slot not in slots or slot in cleaned:
            raise AdviceError(f'unexpected or duplicate slot {slot}')
        direction = _text(item.get('direction') or item.get('initial_question') or item.get('next_question'))
        if not direction:
            raise AdviceError('advice needs a concrete direction')
        cleaned[slot] = {
            'slot': slot,
            'direction': direction[:2000],
            'next_question': _text(item.get('next_question') or direction)[:2000],
            'hypotheses': _claim_list(item.get('hypotheses'), 'hypotheses', ('claim', 'why')),
            'probes': _claim_list(item.get('probes'), 'probes', ('probe', 'why')),
            'dead_ends': _claim_list(item.get('dead_ends'), 'dead_ends', ('path', 'why')),
            'goal_proposals': _claim_list(item.get('goal_proposals'), 'goal_proposals', ('change', 'reason')),
        }
    if sorted(cleaned) != sorted(slots):
        raise AdviceError(f'advice must include exactly slots {sorted(slots)}')
    if bootstrap and len({cleaned[slot]['direction'] for slot in slots}) != len(slots):
        raise AdviceError('bootstrap directions must be distinct')
    return {'reason': _text(data.get('reason'))[:1000], 'workers': cleaned}


def parse_advice(raw: str, *, slots: list[int], bootstrap: bool) -> dict:
    text = (raw or '').strip()
    if not text:
        raise AdviceError('empty response')
    fence = re.search(r'```(?:json)?\s*(.*?)```', text, re.S)
    if fence:
        text = fence.group(1).strip()
    start, end = text.find('{'), text.rfind('}')
    if start < 0 or end <= start:
        raise AdviceError('response has no JSON object')
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise AdviceError(f'invalid JSON: {exc}') from None
    return validate_advice(data, slots=slots, bootstrap=bootstrap)


class AdvisorService:
    """Durable, gated advice requests. Only this module invokes the advisor model."""

    def __init__(self, db, service: WorkerService, config=None, *, clock=None,
                 generator: Callable[[str, str], str] | None = None):
        self.db = db
        self.service = service
        self.config = config
        self.clock = clock or service.clock
        self.generator = generator

    def _runtime(self, name: str, default: Any) -> Any:
        runtime = getattr(self.config, 'runtime', None)
        value = getattr(runtime, name, default) if runtime is not None else default
        return default if value is None else value

    # -- snapshots -------------------------------------------------------
    def build_snapshot(self, project_id: str, *, target: WorkerState | None = None) -> tuple[dict, dict]:
        from backend.foundation import controller as foundation_controller
        from backend.workers import projector as state_reader

        with self.db.connect() as conn:
            summary = foundation_controller.summary(conn, project_id, read_only=True)
            project_state = state_reader.refresh_state(conn, project_id)
            state_doc = {
                'revision': int(project_state.get('revision') or 0),
                'topology': _list(project_state.get('topology'))[:40],
                'attempts': _list(project_state.get('attempts'))[-25:],
                'frontier': _list(project_state.get('frontier'))[:40],
            }
            workers = self.service.list_states(project_id, conn=conn)
            rows = []
            for worker in workers:
                rows.append({
                    'slot': worker.slot, 'member': getattr(worker, 'member', ''),
                    'phase': worker.phase, 'status': worker.status, 'revision': worker.revision,
                    'focus_question': worker.focus_question[:600], 'next_action': worker.next_action[:600],
                    'last_outcome_at': worker.last_outcome_at, 'idle_turns': worker.idle_turns,
                    'blockers': _list(worker.blockers)[:6],
                })
            snapshot = {'project_id': project_id, 'contract_trust': 'only Foundation judgments are facts',
                        'foundation': summary, 'state': state_doc, 'workers': rows}
            if target is not None:
                worker_row = next((row for row in rows if row['slot'] == target.slot), None)
                events = conn.execute('SELECT id,kind,payload,created_at FROM worker_events WHERE project_id=%s AND worker_id=%s ORDER BY id DESC LIMIT 18', (project_id, target.worker_id)).fetchall()
                outcomes = conn.execute('SELECT id,kind,source_ref,occurred_at FROM worker_outcomes WHERE project_id=%s AND worker_id=%s ORDER BY id DESC LIMIT 10', (project_id, target.worker_id)).fetchall()
                attempts = conn.execute('SELECT question,method,result,conclusion,evidence_refs,occurred_at FROM worker_attempts WHERE project_id=%s AND worker_id=%s ORDER BY id DESC LIMIT 10', (project_id, target.worker_id)).fetchall()
                snapshot['target'] = worker_row
                snapshot['target_history'] = {'events': list(reversed(events)), 'outcomes': list(reversed(outcomes)), 'attempts': list(reversed(attempts))}
                snapshot['target_inbox'] = [{'id': row['id'], 'kind': row.get('brief_kind'), 'status': row['status'], 'payload': row.get('brief_payload')} for row in self.service.inbox(project_id, target.slot, status='unread', conn=conn)]
            mark = self.service.outcome_watermark(conn, project_id)
            latest_observation = conn.execute('SELECT COALESCE(max(id),0) AS mark FROM foundation_observations WHERE project_id=%s', (project_id,)).fetchone()['mark']
            input_revision = {'foundation_version': summary.get('version'), 'foundation_watermark': int(latest_observation or 0),
                              'state_revision': int(project_state.get('revision') or 0), 'outcome_watermark': mark,
                              'worker_revisions': {str(worker.slot): worker.revision for worker in workers}}
            return snapshot, input_revision

    # -- request creation ------------------------------------------------
    def enqueue_bootstrap(self, project_id: str) -> int | None:
        now = self.clock()
        bootstrap = self.service.get_bootstrap(project_id)
        if not bootstrap:
            return None
        with self.db.connect() as conn:
            existing = conn.execute("SELECT id FROM advisor_requests WHERE project_id=%s AND worker_slot=-1 AND reason='bootstrap' ORDER BY id LIMIT 1", (project_id,)).fetchone()
            if existing:
                return int(existing['id'])
        snapshot, input_revision = self.build_snapshot(project_id)
        with self.db.connect() as conn:
            row = conn.execute(
                '''INSERT INTO advisor_requests(project_id,worker_slot,worker_id,reason,episode,status,snapshot,input_revision,created_at,updated_at)
                   VALUES (%s,-1,NULL,'bootstrap',0,'pending',%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id''',
                (project_id, Jsonb(snapshot), Jsonb(input_revision), now, now),
            ).fetchone()
            return int(row['id']) if row else None

    def _stall_candidates(self, project_id: str) -> list[WorkerState]:
        levels = int(self._runtime('worker_stall_turns', DEFAULT_STALL_TURNS))
        with self.db.connect() as conn:
            rows = conn.execute(
                '''SELECT s.*, r.member AS member FROM worker_states s JOIN worker_runs r ON r.id=s.worker_id
                   WHERE s.project_id=%s AND s.status='active' AND s.turn_active=FALSE AND s.idle_turns>=%s
                   ORDER BY s.slot''',
                (project_id, levels),
            ).fetchall()
        candidates = []
        for row in rows:
            state = WorkerState(**{key: value for key, value in row.items() if key in WorkerState.__dataclass_fields__})
            if self.service._has_active_jobs(project_id, {"member": state.member, "slot": state.slot}):
                continue
            candidates.append(state)
        return candidates

    def schedule_stall_requests(self, project_id: str) -> list[int]:
        """Create durable requests only at a safe boundary after a real quiescent gap."""
        now = self.clock()
        seconds = int(self._runtime('worker_stall_seconds', DEFAULT_STALL_SECONDS))
        episodes_max = int(self._runtime('worker_stall_episodes', DEFAULT_STALL_EPISODES))
        created: list[int] = []
        for state in self._stall_candidates(project_id):
            if state.last_outcome_at:
                baseline = state.last_outcome_at
            else:
                with self.db.connect() as conn:
                    row = conn.execute('SELECT updated_at FROM worker_bootstraps WHERE project_id=%s', (project_id,)).fetchone()
                baseline = row['updated_at'] if row else state.created_at
            if not baseline or _age_seconds(baseline, now) < seconds:
                continue
            with self.db.connect() as conn:
                row = conn.execute('SELECT * FROM worker_states WHERE worker_id=%s FOR UPDATE', (state.worker_id,)).fetchone()
                if not row or row['status'] != ACTIVE or row['turn_active'] or int(row['idle_turns']) < int(self._runtime('worker_stall_turns', DEFAULT_STALL_TURNS)):
                    continue
                if self.service._has_active_jobs(project_id, {"member": state.member, "slot": state.slot}):
                    continue
                if row.get('next_advisor_eligible_at') and _age_seconds(row['next_advisor_eligible_at'], now) < 0:
                    continue
                blocker = conn.execute("SELECT 1 FROM advisor_requests WHERE project_id=%s AND worker_id=%s AND reason='stall' AND status IN ('pending','running','failed') LIMIT 1", (project_id, state.worker_id)).fetchone()
                if blocker:
                    continue
                if int(row['consecutive_stall_episodes']) >= episodes_max:
                    conn.execute("UPDATE worker_states SET status='needs_operator', waiting_reason='stall advisor episodes exhausted', revision=revision+1, updated_at=%s WHERE worker_id=%s", (now, state.worker_id))
                    self.service._event(conn, project_id, state.worker_id, state.slot, 'needs_operator', {'reason': 'stall_advisor_exhausted', 'episodes': int(row['consecutive_stall_episodes'])}, now)
                    continue
            snapshot, input_revision = self.build_snapshot(project_id, target=state)
            episode = int(state.consecutive_stall_episodes or 0) + 1
            with self.db.connect() as conn:
                row = conn.execute(
                    '''INSERT INTO advisor_requests(project_id,worker_slot,worker_id,reason,episode,status,snapshot,input_revision,created_at,updated_at)
                       VALUES (%s,%s,%s,'stall',%s,'pending',%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id''',
                    (project_id, state.slot, state.worker_id, episode, Jsonb(snapshot), Jsonb(input_revision), now, now),
                ).fetchone()
                if row:
                    conn.execute("UPDATE worker_states SET status='stalled', revision=revision+1, updated_at=%s WHERE worker_id=%s AND status='active'", (now, state.worker_id))
                    self.service._event(conn, project_id, state.worker_id, state.slot, 'stall_episode', {'request_id': int(row['id']), 'episode': episode}, now)
                    created.append(int(row['id']))
        return created

    # -- request processing ----------------------------------------------
    def _claim_next(self, project_id: str) -> dict | None:
        now = self.clock()
        owner = f'advisor:{uuid.uuid4().hex[:10]}'
        timeout = int(self._runtime('worker_advisor_lease_seconds', 300))
        retry = int(self._runtime('worker_advisor_retry_seconds', 15))
        with self.db.connect() as conn:
            row = conn.execute(
                '''WITH candidate AS (
                       SELECT id FROM advisor_requests
                       WHERE project_id=%s AND (status='pending'
                         OR (status='failed' AND updated_at <= %s)
                         OR (status='running' AND lease_expires_at < %s))
                       ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
                   UPDATE advisor_requests r SET status='running', lease_owner=%s, lease_expires_at=%s,
                       attempt_count=attempt_count+1, error=NULL, updated_at=%s
                   FROM candidate c WHERE r.id=c.id RETURNING r.*''',
                (project_id, now - timedelta(seconds=retry), now, owner, now + timedelta(seconds=timeout), now),
            ).fetchone()
        return row

    def _call_model(self, prompt: str) -> str:
        if self.generator is not None:
            return str(self.generator(prompt, SYSTEM_PROMPT))
        cfg = getattr(self.config, 'diamond', None)
        if cfg is None or not getattr(cfg, 'configured', False):
            raise AdviceError('advisor model is not configured')
        from backend.members.adapters import make_adapter

        adapter = getattr(self, '_adapter', None)
        if adapter is None:
            adapter = make_adapter(cfg, name='diamond')
            self._adapter = adapter
        runtime = getattr(self.config, 'runtime', None)
        max_tokens = max(512, min(8192, int(getattr(runtime, 'max_output_tokens', 4096) or 4096)))
        return str(adapter.chat([{'role': 'user', 'content': prompt}], system_prompt=SYSTEM_PROMPT, temperature=0.2, max_tokens=max_tokens))

    def process_next(self, project_id: str) -> dict | None:
        bootstrap = self.service.get_bootstrap(project_id)
        if bootstrap and bootstrap.get('status') == 'pending':
            self.enqueue_bootstrap(project_id)
        request = self._claim_next(project_id)
        if not request:
            return None
        request_id = int(request['id'])
        slots = [state.slot for state in self.service.list_states(project_id)]
        is_bootstrap = request['reason'] == 'bootstrap'
        is_fallback = False
        parsed = None
        try:
            if not is_bootstrap and self._stale_for_outcome(request):
                self._finish_request(request_id, lease_owner=str(request.get('lease_owner') or ''), status='abandoned', error='effective outcome arrived before advice started')
                return {'id': request_id, 'status': 'abandoned'}
            if is_bootstrap and not slots:
                raw = None
                fallback_result = {'reason': 'no worker capacity', 'workers': {}}
            else:
                if is_bootstrap:
                    prompt = 'bootstrap:' + json.dumps(request.get('snapshot') or {}, ensure_ascii=False, sort_keys=True, default=str)
                    try:
                        raw = self._call_model(prompt)
                    except Exception as exc:
                        raw = None
                        fallback_result = self._fallback_bootstrap(request.get('snapshot') or {}, slots)
                        is_fallback = True
                        # A failed launch advice must not stop the three workers.
                        fallback_result['reason'] = f'advisor unavailable: {type(exc).__name__}'
                        parsed = validate_advice(fallback_result, slots=slots, bootstrap=True)
                    else:
                        parsed = parse_advice(raw, slots=slots, bootstrap=True)
                else:
                    prompt = 'stall:' + json.dumps(request.get('snapshot') or {}, ensure_ascii=False, sort_keys=True, default=str)
                    raw = self._call_model(prompt)
                    parsed = parse_advice(raw, slots=[int(request['worker_slot'])], bootstrap=False)
            if is_bootstrap and parsed is None:
                parsed = validate_advice(fallback_result, slots=slots, bootstrap=True)
            result = self._deliver(request, parsed, is_fallback=is_fallback, slots=slots)
            return result
        except Exception as exc:
            if is_bootstrap:
                # Bootstrap always falls back deterministically, even for a schema error.
                try:
                    fallback_result = self._fallback_bootstrap(request.get('snapshot') or {}, slots)
                    parsed = validate_advice(fallback_result, slots=slots, bootstrap=True)
                    return self._deliver(request, parsed, is_fallback=True, slots=slots)
                except Exception as fallback_exc:
                    self._finish_request(request_id, lease_owner=str(request.get('lease_owner') or ''), status='failed', error=f'{type(exc).__name__}: {exc}; fallback: {type(fallback_exc).__name__}'[:800])
                    return {'id': request_id, 'status': 'failed', 'error': str(fallback_exc)[:300]}
            self._finish_request(request_id, lease_owner=str(request.get('lease_owner') or ''), status='failed', error=f'{type(exc).__name__}: {exc}'[:800])
            with self.db.connect() as conn:
                self.service._event(conn, project_id, request.get('worker_id'), request['worker_slot'], 'advisor_failed', {'request_id': request_id, 'error': str(exc)[:300]}, self.clock())
            return {'id': request_id, 'status': 'failed', 'error': str(exc)[:300]}

    def _stale_for_outcome(self, request: dict) -> bool:
        worker_id = request.get('worker_id')
        if worker_id is None:
            return False
        base = int((request.get('input_revision') or {}).get('outcome_watermark') or 0)
        with self.db.connect() as conn:
            current = self.service.outcome_watermark(conn, request['project_id'], int(worker_id))
        return current > base

    def _finish_request(self, request_id: int, *, lease_owner: str, status: str, error: str = '') -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE advisor_requests SET status=%s, error=%s, lease_owner=NULL, lease_expires_at=NULL, updated_at=%s WHERE id=%s AND status='running' AND lease_owner=%s", (status, error[:800] or None, self.clock(), int(request_id), str(lease_owner or '')))

    def _deliver(self, request: dict, parsed: dict, *, is_fallback: bool, slots: list[int]) -> dict:
        now = self.clock()
        request_id = int(request['id'])
        project_id = request['project_id']
        is_bootstrap = request['reason'] == 'bootstrap'
        with self.db.connect() as conn:
            locked = conn.execute('SELECT * FROM advisor_requests WHERE id=%s FOR UPDATE', (request_id,)).fetchone()
            if not locked or locked.get('lease_owner') != request.get('lease_owner'):
                return {'id': request_id, 'status': 'lease-lost'}
            if not is_bootstrap:
                base = int((request.get('input_revision') or {}).get('outcome_watermark') or 0)
                if self.service.outcome_watermark(conn, project_id, int(request['worker_id'])) > base:
                    conn.execute("UPDATE advisor_requests SET status='abandoned', error='effective outcome arrived before delivery', lease_owner=NULL, lease_expires_at=NULL, updated_at=%s WHERE id=%s", (now, request_id))
                    return {'id': request_id, 'status': 'abandoned'}
            workers = parsed.get('workers') or {}
            for slot in slots:
                advice = workers.get(slot)
                if not advice:
                    continue
                payload = dict(advice)
                payload['untrusted_advice'] = True
                payload['source'] = 'bootstrap_fallback' if is_fallback else ('bootstrap_advisor' if is_bootstrap else 'stall_advisor')
                payload['request_id'] = request_id
                brief = conn.execute(
                    '''INSERT INTO advisor_briefs(project_id,request_id,worker_slot,kind,payload,created_at) VALUES (%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (request_id,worker_slot) DO UPDATE SET payload=EXCLUDED.payload RETURNING id''',
                    (project_id, request_id, slot, request['reason'], Jsonb(payload), now),
                ).fetchone()
                if not brief:
                    continue
                state_row = self.service._state(conn, project_id, slot, lock=True)
                if not state_row:
                    continue
                conn.execute(
                    '''INSERT INTO worker_inbox(project_id,worker_slot,worker_id,brief_id,status,delivered_at) VALUES (%s,%s,%s,%s,'unread',%s)
                       ON CONFLICT (project_id,worker_slot,brief_id) DO NOTHING''',
                    (project_id, slot, state_row['worker_id'], brief['id'], now),
                )
                if is_bootstrap:
                    conn.execute("UPDATE worker_states SET revision=revision+1, updated_at=%s WHERE worker_id=%s", (now, state_row['worker_id']))
                else:
                    cooldown = int(self._runtime('worker_stall_cooldown_seconds', DEFAULT_COOLDOWN_SECONDS))
                    conn.execute(
                        '''UPDATE worker_states SET consecutive_stall_episodes=%s, last_advisor_at=%s, next_advisor_eligible_at=%s,
                           status=CASE WHEN status='stalled' THEN 'active' ELSE status END, revision=revision+1, updated_at=%s WHERE worker_id=%s''',
                        (int(request['episode']), now, now + timedelta(seconds=cooldown), now, state_row['worker_id']),
                    )
                self.service._event(conn, project_id, state_row['worker_id'], slot, 'brief_delivered', {'request_id': request_id, 'brief_id': int(brief['id']), 'source': payload['source']}, now)
            conn.execute("UPDATE advisor_requests SET status='delivered', delivered_at=%s, lease_owner=NULL, lease_expires_at=NULL, updated_at=%s WHERE id=%s AND lease_owner=%s", (now, now, request_id, str(request.get('lease_owner') or '')))
            if is_bootstrap and slots:
                conn.execute("UPDATE worker_bootstraps SET status='complete', fallback=%s, request_id=%s, updated_at=%s WHERE project_id=%s", (bool(is_fallback), request_id, now, project_id))
            elif is_bootstrap:
                conn.execute("UPDATE worker_bootstraps SET status='complete', fallback=TRUE, request_id=%s, updated_at=%s WHERE project_id=%s", (request_id, now, project_id))
            self.service._event(conn, project_id, None, None, 'advisor_delivered', {'request_id': request_id, 'reason': request['reason'], 'fallback': bool(is_fallback), 'slots': slots if is_bootstrap else [int(request['worker_slot'])]}, now)
            return {'id': request_id, 'status': 'delivered', 'fallback': bool(is_fallback), 'slots': slots if is_bootstrap else [int(request['worker_slot'])]}

    def _fallback_bootstrap(self, snapshot: dict, slots: list[int]) -> dict:
        foundation = snapshot.get('foundation') or {}
        items = [item for item in (foundation.get('items') or []) if item.get('required', True) and item.get('result') != 'supported']
        state = snapshot.get('state') or {}
        frontier = state.get('frontier') or []
        attempts = state.get('attempts') or []
        workers = []
        for slot in slots:
            if slot == 0:
                item = items[0] if items else None
                direction = ('验证尚未证明的必需项 ' + str(item.get('key')) + '：' + str(item.get('description') or '')[:500]) if item else '先读合同和 Foundation，确认第一个尚未证明的必需项与范围。'
                next_question = str(item.get('key') or '当前合同的必需项是什么？')
            elif slot == 1:
                hint = frontier[0] if frontier else '尚无 State 投影；对范围内的入口做只读盘点。'
                direction = '从 State 的未测面选择一条能区分假设的探测：' + json.dumps(hint, ensure_ascii=False, default=str)[:800]
                next_question = '哪个未测面能以最小探测给出证据？'
            elif slot == 2:
                hint = next((row for row in reversed(attempts) if str(row.get('conclusion')) in ('inconclusive', 'refuted')), None)
                direction = ('复核已有尝试并设计反证：' + json.dumps(hint, ensure_ascii=False, default=str)[:800]) if hint else '检查现有证据与未知项，寻找可复现的反证或遗漏。'
                next_question = '哪条现有假设最值得反证？'
            else:
                direction = '根据 Foundation 缺口与 State 未测面选择自己的下一个问题。'
                next_question = '当前最不确定的是什么？'
            workers.append({'slot': slot, 'direction': direction, 'next_question': next_question, 'hypotheses': [], 'probes': [], 'dead_ends': [], 'goal_proposals': []})
        return {'reason': 'deterministic bootstrap fallback from contract, Foundation gaps and State frontier', 'workers': workers}

    def retry_pending(self, project_id: str) -> int:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT id FROM advisor_requests WHERE project_id=%s AND status IN ('pending','failed') ORDER BY id", (project_id,)).fetchall()
            return len(rows)


def _age_seconds(value: Any, now) -> float:
    if isinstance(value, str):
        try:
            value = _parse_time(value)
        except ValueError:
            return 0.0
    if not hasattr(value, 'tzinfo'):
        return 0.0
    if value.tzinfo is None:
        from datetime import timezone
        value = value.replace(tzinfo=timezone.utc)
    return (now - value).total_seconds()


def _parse_time(value: str):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))
