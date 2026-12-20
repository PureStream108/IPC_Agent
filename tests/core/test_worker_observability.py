from __future__ import annotations

import pytest

from backend.api.workers import read_workers
from backend.foundation import store as foundation_store
from backend.workers import observability
from tests.core.support import create_project, make_orchestrator


def _seed_contract(state, pid):
    with state.db.connect() as conn:
        foundation_store.create_contract(
            conn, pid, objective='Find the flag', scope='http://target.invalid',
            policy='Only the assigned target',
            items=[{'key': 'goal:flag', 'kind': 'flag', 'required': True,
                    'target': {'description': 'Find the flag'},
                    'criteria': {'description': 'Find the flag'}}],
        )


def _started_project(state, monkeypatch):
    state.config.runtime.diamond_context_window_tokens = 10000
    orch = make_orchestrator(state)
    pid = create_project(state, category='pentest')
    _seed_contract(state, pid)
    monkeypatch.setattr(orch, '_launch_member', lambda *args, **kwargs: True)
    assert orch.worker_runtime.dispatch(pid) == 3
    return orch, pid


@pytest.mark.postgres
def test_project_view_exposes_phase_focus_advisor_activity_and_metrics(state, monkeypatch):
    orch, pid = _started_project(state, monkeypatch)
    service = orch.worker_runtime.service
    first = service.get_state(pid, 0)
    brief = service.inbox(pid, 0)[0]
    service.decide_brief(pid, 0, first.generation, int(brief['id']), decision='accepted',
                         reason='accept the bootstrap suggestion', initial_question='Check the login flow',
                         next_action='GET /login', expected_revision=first.revision)
    with state.db.connect() as conn:
        view = observability.project_view(conn, pid)
    assert view['initialized'] and view['bootstrap']['capacity'] == 3
    assert view['bootstrap']['adopted'] is False and view['bootstrap']['fallback'] is True
    assert [w['slot'] for w in view['workers']] == [0, 1, 2]
    assert [w['member'] for w in view['workers']] == ['amber', 'agate', 'topaz']
    for worker in view['workers']:
        assert worker['phase'] == 'EXPLORER' and worker['status'] == 'active'
        assert worker['turn_active'] is True and worker['display_state'] == 'working'
        assert worker['focus_question'] == ('Check the login flow' if worker['slot'] == 0 else '')
        assert worker['unread_briefs'] == (0 if worker['slot'] == 0 else 1)
        assert worker['has_work_claim'] is False and 'lease_state' not in worker
    assert view['advisor']['total'] == 1
    assert view['advisor']['by_reason'] == {'bootstrap': 1, 'stall': 0}
    assert view['advisor']['by_status']['delivered'] == 1
    assert view['advisor']['inbox_decisions'] == {'accepted': 1, 'pending': 2}
    assert view['advisor']['recent_requests'][0]['reason'] == 'bootstrap'
    assert view['advisor']['average_stall_wait_seconds'] is None
    assert view['metrics']['planner_calls'] == {'startup': 0, 'stall': 0, 'other': 0, 'total': 0}
    assert view['metrics']['planner_calls_per_thousand_worker_turns'] == 0.0
    assert view['metrics']['completed_worker_turns'] == 0
    assert view['metrics']['advisor_requests_per_thousand_worker_turns'] is None
    assert view['metrics']['effective_outcomes'] == 0
    assert {'bootstrap_created', 'turn_started', 'brief_delivered', 'advisor_delivered'} <= set(view['event_counts_by_kind'])
    diamond = view['diamond']
    assert diamond['initialized'] is True and diamond['revision'] >= 1
    assert diamond['journal_total'] >= 1
    assert diamond['context']['available'] is True and diamond['context']['ratio'] >= 0
    assert diamond['compaction']['attempts'] == 0
    # Completing turns changes the denominator of the per-thousand-turn metric.
    for worker in orch.worker_runtime.service.list_states(pid):
        assert orch.worker_runtime.service.finish_turn(pid, worker.slot, worker.generation, completed=True)
    with state.db.connect() as conn:
        after = observability.project_view(conn, pid)
    assert all(w['display_state'] == 'ready' for w in after['workers'])
    assert after['metrics']['completed_worker_turns'] == 3
    assert after['metrics']['advisor_requests_per_thousand_worker_turns'] == 333.333
    assert after['metrics']['completed_turns_with_effective_outcome'] == 0


@pytest.mark.postgres
def test_view_reports_compaction_failures_retries_and_exposes_it_readonly(state, monkeypatch):
    orch, pid = _started_project(state, monkeypatch)
    with state.db.connect() as conn:
        for status, elapsed in [('failed', 40), ('success', 120), ('success', 80)]:
            conn.execute(
                """INSERT INTO diamond_compactions(project_id,status,base_revision,base_journal_id,
                                                  context_tokens,elapsed_ms,error)
                   VALUES (%s,%s,1,1,1000,%s,%s)""",
                (pid, status, elapsed, 'model failed' if status == 'failed' else None),
            )
    with state.db.connect() as conn:
        before = observability.project_view(conn, pid)
        data = read_workers(pid, 60, 25, 25, state)
    comp = before['diamond']['compaction']
    assert comp['attempts'] == 3 and comp['failures'] == 1 and comp['successes'] == 2
    assert comp['retries_after_failure'] == 1 and comp['failure_rate'] == 0.3333
    assert comp['average_elapsed_ms_success'] == 100.0 and comp['maximum_elapsed_ms'] == 120.0
    assert before['metrics']['diamond_compaction_failures'] == 1
    assert before['diamond']['context']['available'] is True
    assert data['project_id'] == pid and data['metrics']['planner_calls']['total'] == 0
    assert 'lease_token' not in str(data['workers']).lower()


@pytest.mark.postgres
def test_view_correlates_delivered_advice_with_following_effective_outcome(state, monkeypatch):
    orch, pid = _started_project(state, monkeypatch)
    with state.db.connect() as conn:
        request = conn.execute(
            "SELECT id, worker_id, worker_slot FROM advisor_requests WHERE project_id=%s AND reason='bootstrap'",
            (pid,),
        ).fetchone()
        worker = conn.execute(
            'SELECT worker_id, slot FROM worker_states WHERE project_id=%s ORDER BY slot LIMIT 1', (pid,)
        ).fetchone()
        conn.execute(
            "UPDATE advisor_requests SET created_at=now()-interval '20 minutes', delivered_at=now()-interval '15 minutes' WHERE id=%s",
            (request['id'],),
        )
        conn.execute(
            """INSERT INTO worker_outcomes(project_id,worker_id,slot,kind,source_kind,source_ref,dedupe_key,occurred_at)
               VALUES (%s,%s,%s,'new_evidence','foundation','obs:1','manual:observability-test',now()-interval '1 minute')""",
            (pid, worker['worker_id'], worker['slot']),
        )
    with state.db.connect() as conn:
        view = observability.project_view(conn, pid)
    advisor = view['advisor']
    assert advisor['with_subsequent_effective_outcome'] == 1
    assert advisor['with_subsequent_effective_outcome_by_reason']['bootstrap'] == 1
    assert advisor['delivered_with_subsequent_effective_outcome_rate'] == 1.0
    assert advisor['average_stall_wait_seconds'] is None
    assert view['metrics']['effective_outcomes'] == 1
    assert view['metrics']['delivered_briefs_with_effective_outcome'] == 1
    assert observability.display_state('waiting', False) == 'waiting_external'
    assert observability.display_state('stalled', False) == 'stalled_waiting_advice'
    assert observability.display_state('needs_operator', False) == 'needs_operator'
    assert observability.display_state('blocked', False) == 'blocked'


@pytest.mark.postgres
def test_advisor_metrics_aggregate_every_reason_and_status_group(state, monkeypatch):
    _, pid = _started_project(state, monkeypatch)
    with state.db.connect() as conn:
        workers = conn.execute(
            'SELECT slot, worker_id FROM worker_states WHERE project_id=%s ORDER BY slot',
            (pid,),
        ).fetchall()
        conn.execute(
            """UPDATE advisor_requests SET attempt_count=1,
                      created_at=now()-interval '31 minutes',
                      delivered_at=now()-interval '30 minutes'
               WHERE project_id=%s AND reason='bootstrap'""",
            (pid,),
        )
        conn.execute(
            """INSERT INTO advisor_requests(project_id,worker_slot,worker_id,reason,episode,status,
                                               attempt_count,created_at,delivered_at)
               VALUES (%s,0,%s,'stall',1,'delivered',2,
                       now()-interval '28 minutes',now()-interval '26 minutes')""",
            (pid, workers[0]['worker_id']),
        )
        conn.execute(
            """INSERT INTO advisor_requests(project_id,worker_slot,worker_id,reason,episode,status,
                                               attempt_count,created_at,delivered_at)
               VALUES (%s,1,%s,'stall',1,'delivered',1,
                       now()-interval '24 minutes',now()-interval '21 minutes')""",
            (pid, workers[1]['worker_id']),
        )
        conn.execute(
            """INSERT INTO advisor_requests(project_id,worker_slot,reason,episode,status,
                                               attempt_count,created_at)
               VALUES (%s,2,'stall',2,'pending',0,now())""",
            (pid,),
        )
        conn.execute(
            """INSERT INTO worker_outcomes(project_id,worker_id,slot,kind,source_kind,source_ref,
                                            dedupe_key,occurred_at)
               VALUES (%s,%s,0,'new_evidence','foundation','obs:aggregate','manual:aggregate-test',
                       now()-interval '20 minutes')""",
            (pid, workers[0]['worker_id']),
        )
    with state.db.connect() as conn:
        advisor = observability.project_view(conn, pid)['advisor']
    assert advisor['total'] == 4
    assert advisor['by_reason'] == {'bootstrap': 1, 'stall': 3}
    assert advisor['by_status'] == {
        'pending': 1, 'running': 0, 'delivered': 3, 'failed': 0, 'abandoned': 0,
    }
    assert advisor['attempts'] == 4
    assert advisor['average_stall_wait_seconds'] == 150.0
    assert advisor['maximum_stall_wait_seconds'] == 180.0
    assert advisor['delivered_by_reason'] == {'bootstrap': 1, 'stall': 2}
    assert advisor['with_subsequent_effective_outcome'] == 2
    assert advisor['with_subsequent_effective_outcome_by_reason'] == {'bootstrap': 1, 'stall': 1}
    assert advisor['delivered_with_subsequent_effective_outcome_rate'] == 0.6667
