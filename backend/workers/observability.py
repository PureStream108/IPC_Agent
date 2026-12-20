from __future__ import annotations

from typing import Any

from backend.workers import diamond_observer


def display_state(status: str, turn_active: bool) -> str:
    if status == 'active':
        return 'working' if turn_active else 'ready'
    return {
        'waiting': 'waiting_external',
        'blocked': 'blocked',
        'stalled': 'stalled_waiting_advice',
        'needs_operator': 'needs_operator',
        'stopped': 'stopped',
    }.get(status, status)


def _number(value, default=None):
    if value is None:
        return default
    try:
        return float(value) if not isinstance(value, int) else value
    except (TypeError, ValueError):
        return default


def _rate(numerator: int, denominator: int):
    return None if not denominator else round(numerator / denominator, 4)


def _group_counts(rows, key='kind'):
    return {row[key]: int(row['n']) for row in rows}


def _workers_view(conn, project_id: str):
    rows = conn.execute(
        """SELECT s.*, r.member AS member, f.item_key AS current_work_item_key,
                  f.lease_expires_at AS current_work_lease_expires_at,
                  COALESCE(inbox.unread, 0) AS unread,
                  COALESCE(outcomes.n, 0) AS outcome_count
           FROM worker_states s JOIN worker_runs r ON r.id=s.worker_id
           LEFT JOIN foundation_work f ON f.id=s.current_work_id
           LEFT JOIN (
               SELECT worker_slot AS slot,
                      count(*) FILTER (WHERE status='unread') AS unread
               FROM worker_inbox WHERE project_id=%s GROUP BY worker_slot
           ) inbox ON inbox.slot=s.slot
           LEFT JOIN (
               SELECT slot, count(*) AS n FROM worker_outcomes
               WHERE project_id=%s GROUP BY slot
           ) outcomes ON outcomes.slot=s.slot
           WHERE s.project_id=%s ORDER BY s.slot""",
        (project_id, project_id, project_id),
    ).fetchall()
    fields = (
        'slot', 'member', 'worker_id', 'generation', 'phase', 'phase_revision', 'revision',
        'focus_question', 'next_action', 'blockers', 'waiting_reason', 'status', 'turn_active',
        'turn_started_at', 'last_turn_completed_at', 'turns_total', 'idle_turns',
        'last_outcome_at', 'last_outcome_watermark', 'current_work_id',
        'current_work_item_key', 'current_work_lease_expires_at',
        'consecutive_stall_episodes', 'last_advisor_at', 'next_advisor_eligible_at',
        'initial_brief_consumed_at', 'created_at', 'updated_at',
    )
    workers = []
    for raw in rows:
        row = dict(raw)
        item = {key: row.get(key) for key in fields}
        item['display_state'] = display_state(row['status'], bool(row['turn_active']))
        item['has_work_claim'] = bool(row.get('lease_state'))
        item['unread_briefs'] = int(row.get('unread') or 0)
        item['outcome_count'] = int(row.get('outcome_count') or 0)
        item['needs_attention'] = row['status'] in ('blocked', 'stalled', 'needs_operator')
        workers.append(item)
    return workers


def _advisor_view(conn, project_id: str, request_limit: int):
    rows = conn.execute(
        """SELECT r.reason, r.status, count(*) AS n,
                  COALESCE(SUM(r.attempt_count), 0) AS attempts,
                  COALESCE(SUM(EXTRACT(EPOCH FROM (r.delivered_at-r.created_at))) FILTER
                      (WHERE r.reason='stall' AND r.delivered_at IS NOT NULL), 0) AS stall_wait_seconds,
                  MAX(EXTRACT(EPOCH FROM (r.delivered_at-r.created_at))) FILTER
                      (WHERE r.reason='stall' AND r.delivered_at IS NOT NULL) AS max_stall_wait_seconds,
                  count(*) FILTER (WHERE r.delivered_at IS NOT NULL) AS delivered,
                  count(*) FILTER (WHERE r.delivered_at IS NOT NULL AND EXISTS(
                      SELECT 1 FROM worker_outcomes o
                      WHERE o.project_id=r.project_id AND o.occurred_at > r.delivered_at
                        AND (r.worker_slot < 0 OR o.slot=r.worker_slot)
                  )) AS with_outcome
           FROM advisor_requests r WHERE r.project_id=%s GROUP BY r.reason, r.status""",
        (project_id,),
    ).fetchall()
    by_reason = {'bootstrap': 0, 'stall': 0}
    by_status = {'pending': 0, 'running': 0, 'delivered': 0, 'failed': 0, 'abandoned': 0}
    delivered_by_reason = {'bootstrap': 0, 'stall': 0}
    with_outcome_by_reason = {'bootstrap': 0, 'stall': 0}
    total = 0
    attempts = 0
    stall_wait_seconds = 0.0
    max_stall_wait = None
    for row in rows:
        count = int(row['n'])
        total += count
        attempts += int(row['attempts'] or 0)
        by_reason[row['reason']] = by_reason.get(row['reason'], 0) + count
        by_status[row['status']] = by_status.get(row['status'], 0) + count
        reason = row['reason']
        if row['delivered']:
            delivered_by_reason[reason] = delivered_by_reason.get(reason, 0) + int(row['delivered'])
            with_outcome_by_reason[reason] = with_outcome_by_reason.get(reason, 0) + int(row['with_outcome'])
        if row['stall_wait_seconds']:
            stall_wait_seconds += float(row['stall_wait_seconds'])
        if row['max_stall_wait_seconds'] is not None:
            value = float(row['max_stall_wait_seconds'])
            max_stall_wait = value if max_stall_wait is None else max(max_stall_wait, value)
    delivered = sum(delivered_by_reason.values())
    with_outcome = sum(with_outcome_by_reason.values())
    decision_rows = conn.execute(
        """SELECT COALESCE(decision,'pending') AS decision, count(*) AS n
           FROM worker_inbox WHERE project_id=%s GROUP BY COALESCE(decision,'pending')""",
        (project_id,),
    ).fetchall()
    decisions = {row['decision']: int(row['n']) for row in decision_rows}
    requests = conn.execute(
        """SELECT id, worker_slot, reason, episode, status, attempt_count, error,
                  created_at, updated_at, delivered_at,
                  EXTRACT(EPOCH FROM (COALESCE(delivered_at, now())-created_at)) AS waiting_seconds
           FROM advisor_requests WHERE project_id=%s ORDER BY id DESC LIMIT %s""",
        (project_id, request_limit),
    ).fetchall()
    return {
        'total': total, 'by_reason': by_reason, 'by_status': by_status,
        'attempts': attempts,
        'average_stall_wait_seconds': (stall_wait_seconds / delivered_by_reason['stall'])
            if delivered_by_reason['stall'] else None,
        'maximum_stall_wait_seconds': max_stall_wait,
        'delivered_by_reason': delivered_by_reason,
        'with_subsequent_effective_outcome': with_outcome,
        'with_subsequent_effective_outcome_by_reason': with_outcome_by_reason,
        'delivered_with_subsequent_effective_outcome_rate': _rate(with_outcome, delivered),
        'inbox_decisions': decisions,
        'recent_requests': [dict(row) for row in requests],
    }


def _diamond_view(conn, project_id: str, *, trigger_ratio: float, compaction_limit: int):
    row = conn.execute(
        """SELECT project_id, revision, checkpoint_watermark, last_journal_id,
                  context_window_tokens, compaction_in_progress, compaction_started_at,
                  compaction_attempts, last_compaction_at, last_compaction_error,
                  created_at, updated_at
           FROM diamond_observers WHERE project_id=%s""",
        (project_id,),
    ).fetchone()
    if row is None:
        return {'initialized': False, 'revision': 0, 'compaction': {}}
    journal = conn.execute(
        """SELECT count(*) AS total,
                  count(*) FILTER (WHERE incorporated_at IS NULL) AS pending
           FROM diamond_journal WHERE project_id=%s""",
        (project_id,),
    ).fetchone()
    checkpoints = conn.execute(
        'SELECT count(*) AS n FROM diamond_checkpoints WHERE project_id=%s',
        (project_id,),
    ).fetchone()
    summary = conn.execute(
        """SELECT count(*) AS attempts,
                  count(*) FILTER (WHERE status='success') AS successes,
                  count(*) FILTER (WHERE status='failed') AS failures,
                  AVG(elapsed_ms) FILTER (WHERE status='success') AS avg_elapsed_ms,
                  MAX(elapsed_ms) AS max_elapsed_ms,
                  COALESCE(SUM(context_tokens) FILTER (WHERE status='success'),0) AS success_context_tokens
           FROM diamond_compactions WHERE project_id=%s""",
        (project_id,),
    ).fetchone()
    attempts = int(summary['attempts'])
    successes = int(summary['successes'])
    failures = int(summary['failures'])
    retries = 0
    previous_status = None
    for item in conn.execute(
        'SELECT id, status FROM diamond_compactions WHERE project_id=%s ORDER BY id',
        (project_id,),
    ).fetchall():
        if previous_status == 'failed':
            retries += 1
        previous_status = item['status']
    recent = conn.execute(
        """SELECT id, status, base_revision, base_journal_id, committed_watermark,
                  context_tokens, elapsed_ms, error, created_at
           FROM diamond_compactions WHERE project_id=%s ORDER BY id DESC LIMIT %s""",
        (project_id, compaction_limit),
    ).fetchall()
    context: dict[str, Any]
    try:
        overhead = diamond_observer.estimate_tokens({
            'instructions': diamond_observer.SUMMARY_INSTRUCTIONS,
            'output_schema': diamond_observer.SUMMARY_SCHEMA,
        })
        measured = diamond_observer.context_metrics(
            conn, project_id, fixed_overhead_tokens=overhead, trigger_ratio=trigger_ratio,
        )
        measured.pop('pending_journal_ids', None)
        context = {'available': True, **measured}
    except (diamond_observer.ContextWindowUnknown, LookupError) as exc:
        context = {'available': False, 'error': str(exc)}
    return {
        'initialized': True,
        **dict(row),
        'journal_total': int(journal['total']),
        'pending_journal_count': int(journal['pending']),
        'checkpoint_count': int(checkpoints['n']),
        'context': context,
        'compaction': {
            'attempts': attempts, 'successes': successes, 'failures': failures,
            'failure_rate': _rate(failures, attempts),
            'retries_after_failure': retries,
            'average_elapsed_ms_success': _number(summary['avg_elapsed_ms']),
            'maximum_elapsed_ms': _number(summary['max_elapsed_ms']),
        },
        'recent_compactions': [dict(item) for item in recent],
    }


def project_view(conn, project_id: str, *, event_limit: int = 60, request_limit: int = 25,
                 compaction_limit: int = 25, trigger_ratio: float = 0.60,
                 project_known: bool = False) -> dict[str, Any]:
    if not project_known and conn.execute(
        'SELECT 1 AS present FROM projects WHERE id=%s', (project_id,),
    ).fetchone() is None:
        raise KeyError(f'unknown project {project_id}')
    bootstrap = conn.execute('SELECT * FROM worker_bootstraps WHERE project_id=%s', (project_id,)).fetchone()
    workers = _workers_view(conn, project_id)
    event_rows = conn.execute(
        """SELECT id, worker_id, slot, kind, payload, created_at FROM worker_events
           WHERE project_id=%s ORDER BY id DESC LIMIT %s""",
        (project_id, event_limit),
    ).fetchall()
    event_counts = conn.execute(
        'SELECT kind, count(*) AS n FROM worker_events WHERE project_id=%s GROUP BY kind ORDER BY kind',
        (project_id,),
    ).fetchall()
    advisor = _advisor_view(conn, project_id, request_limit)
    diamond = _diamond_view(conn, project_id, trigger_ratio=float(trigger_ratio), compaction_limit=compaction_limit)
    turn_row = conn.execute(
        """SELECT count(*) AS completed_turns, COALESCE(SUM(outcome_count),0) AS outcomes_in_turns
           FROM worker_turns WHERE project_id=%s""",
        (project_id,),
    ).fetchone()
    completed_turns = int(turn_row['completed_turns'])
    outcome_rows = conn.execute(
        'SELECT kind, count(*) AS n FROM worker_outcomes WHERE project_id=%s GROUP BY kind ORDER BY kind',
        (project_id,),
    ).fetchall()
    outcomes_by_kind = _group_counts(outcome_rows)
    outcome_count = sum(outcomes_by_kind.values())
    advisor_requests = advisor['total']
    metrics = {
        'completed_worker_turns': completed_turns,
        'completed_turns_with_effective_outcome': int(turn_row['outcomes_in_turns']),
        'effective_outcomes': outcome_count,
        'effective_outcomes_by_kind': outcomes_by_kind,
        'planner_calls': {'startup': 0, 'stall': 0, 'other': 0, 'total': 0},
        'legacy_planner_note': 'The central planner/goaler action path is removed; advisor requests are measured separately.',
        'planner_calls_per_thousand_worker_turns': 0.0,
        'advisor_requests': advisor_requests,
        'advisor_requests_per_thousand_worker_turns': (
            None if completed_turns == 0 else round(advisor_requests / completed_turns * 1000, 3)),
        'stall_to_brief_average_seconds': advisor['average_stall_wait_seconds'],
        'stall_to_brief_maximum_seconds': advisor['maximum_stall_wait_seconds'],
        'delivered_briefs_with_effective_outcome': advisor['with_subsequent_effective_outcome'],
        'delivered_briefs_with_effective_outcome_rate': advisor['delivered_with_subsequent_effective_outcome_rate'],
        'diamond_compaction_attempts': diamond.get('compaction', {}).get('attempts', 0),
        'diamond_compaction_failures': diamond.get('compaction', {}).get('failures', 0),
        'diamond_compaction_retries': diamond.get('compaction', {}).get('retries_after_failure', 0),
    }
    return {
        'project_id': project_id,
        'initialized': bootstrap is not None,
        'bootstrap': dict(bootstrap) if bootstrap else None,
        'workers': workers,
        'events': [dict(row) for row in event_rows],
        'event_counts_by_kind': {row['kind']: int(row['n']) for row in event_counts},
        'advisor': advisor,
        'diamond': diamond,
        'metrics': metrics,
    }
