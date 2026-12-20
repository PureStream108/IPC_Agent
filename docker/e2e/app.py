"""Test-only entrypoint: production orchestration with scripted mock Members."""

import json
from contextlib import asynccontextmanager

from backend.core.config import MEMBER_NAMES
from backend.core.orchestrator import Orchestrator
from backend.projects import store as project_store
from backend.server.app import create_app
from backend.workers import diamond_observer

SCRIPT = [
    {"action": "bash", "command": "sleep 2; printf 'e2e-sandbox-command-ok\\n'"},
    {"action": "tool", "server": "memory", "tool": "memory_catalog", "args": {}},
    {"action": "flag", "flag": "flag{e2e-deterministic}",
     "description": "Reproduced sandbox command and memory MCP evidence in the acceptance fixture."},
]


class FixtureScripts(dict):
    """Choose the next deterministic turn from durable platform progress."""
    def __init__(self, state):
        super().__init__({name: SCRIPT for name in MEMBER_NAMES})
        self.state = state

    def get(self, key, default=None):
        if isinstance(key, tuple):
            worker_action = self._worker_action(*key)
            if worker_action:
                return [worker_action]
            with self.state.db.connect() as conn:
                row = conn.execute(
                    "SELECT p.platform,c.metadata FROM projects p JOIN competition_challenges c ON c.project_id=p.id WHERE p.id=%s",
                    (key[0],),
                ).fetchone()
            if row and row["platform"] == "tsecbench":
                count = (row["metadata"].get("flag_progress") or {}).get("correct_flag_count", 0)
                flag = "flag{e2e-tsec-two}" if count else "flag{e2e-tsec-one}"
                return [*SCRIPT[:-1], {"action": "flag", "flag": flag, "description": "Verified the next deterministic benchmark objective."}]
        return super().get(key, default)

    def _worker_action(self, project_id, member):
        """One accepted action per worker turn, derived from durable state only."""
        runtime = self.state.orchestrator.worker_runtime
        state = next((row for row in runtime.service.list_states(project_id) if row.member == member), None)
        if state is None:
            return None
        if state.status != "active":
            return {"action": "worker_state_get", "thought": "No automatic work while this worker is parked."}
        unread = runtime.service.inbox(project_id, state.slot)
        if unread:
            brief = unread[0]
            payload = brief.get("brief_payload") or {}
            if isinstance(payload, str):
                payload = json.loads(payload)
            question = payload.get("next_question") or payload.get("direction") or "Check the controlled evidence path."
            return {
                "action": "worker_brief_decide", "inbox_id": brief["id"], "decision": "accepted",
                "expected_revision": state.revision, "initial_question": question,
                "next_action": "Advance the controlled read-only evidence check",
                "thought": "Treat the advisor brief as advice and choose my own next step.",
            }
        if state.phase_revision > 4:
            if state.slot == 0 and state.consecutive_stall_episodes == 0:
                return {"action": "worker_state_get", "thought": "Idle safe turn: the controlled bridge is already recorded."}
            return {
                "action": "worker_state_status", "status": "waiting",
                "reason": "Controlled E2E finished its four-phase cycle; waiting for operator review.",
                "expected_revision": state.revision, "thought": "The cycle is closed honestly; do not spin.",
            }
        if state.phase == "EXPLORER":
            return {
                "action": "worker_state_transition", "target": "PLAN", "expected_revision": state.revision,
                "candidates": [
                    {"claim": "A read-only HTTP check exposes the gate", "why": "It is the least invasive first probe", "refs": ["state:0"]},
                    {"claim": "A local fixture file exposes the gate", "why": "It avoids touching the target", "refs": ["foundation"]},
                ],
                "focus_question": "Which read-only probe can distinguish the two candidate paths?",
                "next_action": "Write a concrete probe plan with a stop condition.",
                "thought": "Explorer has at least two candidate explanations.",
            }
        if state.phase == "PLAN":
            return {
                "action": "worker_state_transition", "target": "EXECUTE", "expected_revision": state.revision,
                "plan": {
                    "action": "Inspect the controlled evidence path without mutating target state",
                    "expected_observation": "A stable read-only observation is returned",
                    "success": "The observation distinguishes candidate one from candidate two",
                    "failure": "No usable observation is available",
                    "stop_condition": "Stop after the single controlled read-only probe",
                },
                "next_action": "Execute the single read-only probe described in my plan.",
                "thought": "The plan is concrete and falsifiable.",
            }
        if state.phase == "EXECUTE":
            return {
                "action": "worker_state_transition", "target": "RESEARCH", "expected_revision": state.revision,
                "artifact": {
                    "receipt": f"controlled-e2e-receipt-slot-{state.slot}",
                    "observation_refs": ["observation:controlled-e2e"],
                    "evidence_refs": ["evidence:controlled-e2e"],
                },
                "next_action": "Interpret the controlled observation without asserting a Foundation fact.",
                "thought": "Record the real turn receipt and separate observation from conclusion.",
            }
        return {
            "action": "worker_state_transition", "target": "EXPLORER", "expected_revision": state.revision,
            "artifact": {
                "conclusion": "inconclusive", "evidence_refs": ["evidence:controlled-e2e"],
                "impact": "Keeps the Foundation flag item open; only a read-only loop observation was made.",
            },
            "focus_question": "What new evidence would distinguish the remaining hypotheses?",
            "next_action": "Wait for a new direction after this inconclusive cycle.",
            "thought": "Keep the calibrated conclusion inconclusive and do not claim the flag.",
        }


def controlled_advice(prompt, system_prompt):
    """Deterministic model seam for the acceptance fixture; never used in production."""
    kind, _, raw = prompt.partition(":")
    snapshot = json.loads(raw)
    if kind == "bootstrap":
        workers = []
        for worker in snapshot["workers"]:
            slot = int(worker["slot"])
            workers.append({
                "slot": slot,
                "direction": f"Slot {slot}: test a distinct read-only hypothesis and record one calibrated attempt.",
                "next_question": f"Slot {slot}: which read-only observation would change the current hypothesis?",
                "probes": [{"probe": "Compare a controlled local observation with a direct state read", "why": "It avoids destructive target actions"}],
            })
    elif kind == "stall":
        slot = int(snapshot["target"]["slot"])
        workers = [{
            "slot": slot,
            "direction": f"Slot {slot}: after the quiet gap, revisit the inconclusive cycle with a different read-only check.",
            "next_question": f"Slot {slot}: can one new read-only observation reduce the remaining uncertainty?",
        }]
    else:
        raise ValueError("unexpected advisor request kind: " + kind)
    return json.dumps({"reason": "Controlled acceptance-fixture advisor response", "workers": workers})


def _summary_lines(values):
    rows = []
    for value in values or []:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        rows.append(text[:800])
    return rows[:100]


def controlled_summary(input_dict):
    """Build an exact read-only summary from the snapshot Diamond already supplies."""
    snapshot = input_dict["fresh_snapshot"]
    foundation = snapshot["foundation"]
    state = snapshot["state"]
    required = [{
        "key": item["key"], "result": item["result"], "gaps": list(item.get("gaps") or []),
        "refs": list(item.get("refs") or []), "note": "",
    } for item in foundation.get("required_items", [])]
    workers = [{
        "slot": worker["slot"],
        "summary": f"Slot {worker['slot']} is {worker['phase']} and {worker['status']} in this controlled snapshot.",
        "phase": worker["phase"], "status": worker["status"],
        "focus": worker.get("focus_question") or "", "next_action": worker.get("next_action") or "",
        "last_outcome_age_seconds": worker.get("last_outcome_age_seconds"),
        "last_outcome_watermark": int(worker.get("last_outcome_watermark") or 0),
        "refs": [f"worker:{worker['slot']}"],
    } for worker in snapshot.get("workers", [])]
    payload = {
        "foundation": {
            "contract_version": foundation.get("contract_version"), "verdict": foundation.get("verdict"),
            "required_items": required, "changes": [],
            "summary": "Controlled E2E snapshot: Foundation facts are copied exactly; no proof is invented.",
        },
        "state": {
            "summary": f"Read-only project State at revision {state.get('revision', 0)} from the controlled E2E run.",
            "topology": _summary_lines(state.get("topology")),
            "tested": [], "untested": _summary_lines(state.get("frontier")),
            "frontier": _summary_lines(state.get("frontier")), "dead_ends": [],
            "attempts": _summary_lines(state.get("attempts")),
        },
        "workers": workers,
        "open_questions": ["Which new evidence would change the remaining hypotheses?"],
        "pending_advice": [], "next_observations": ["Review the read-only probe results before making a Foundation claim."],
        "watermark": input_dict["base_watermark"], "sources": ["foundation", "state"],
    }
    return json.dumps(diamond_observer.validate_summary(payload, input_dict))


app = create_app()
original_lifespan = app.router.lifespan_context


@asynccontextmanager
async def lifespan(application):
    async with original_lifespan(application):
        state = application.state.ipc
        state.orchestrator.shutdown()
        state.orchestrator = Orchestrator(
            state, scripts=FixtureScripts(state)
        )
        runtime = state.orchestrator.worker_runtime
        runtime.advisor.generator = controlled_advice
        runtime.observer._summarize_override = controlled_summary
        state.orchestrator.start()
        yield


app.router.lifespan_context = lifespan


@app.post("/e2e/projects/{project_id}/wp")
def write_project_wp(project_id: str, body: dict):
    """Test-only fixture: publish a complete writeup snapshot for UI E2E."""
    state = app.state.ipc
    path = state.wp_dir / f"{project_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(body.get("content", "")), encoding="utf-8")
    with state.db.connect() as connection:
        project_store.set_wp_path(connection, project_id, str(path))
    return {"project_id": project_id, "wp_path": str(path)}


@app.get("/e2e/runs/{run_id}/evidence")
def evidence(run_id: str):
    """Read durable evidence. No production API or solver behavior is replaced."""
    state = app.state.ipc
    store = state.competition.store
    assignments = store.assignments(run_id)
    events = [event for session in {a["session_id"] for a in assignments}
              for event in store.events(session, limit=500)]
    tool_names = [e["payload"].get("name") for e in events if e["kind"] == "tool_call"]
    with state.db.connect() as connection:
        jobs = connection.execute(
            "SELECT status,attempts,artifact_path FROM competition_wp_jobs WHERE run_id=%s",
            (run_id,),
        ).fetchall()
        backlog = connection.execute(
            """SELECT count(*) AS count FROM competition_messages m
               LEFT JOIN competition_message_cursors c
                 ON c.session_id=m.envelope->>'receiver_session_id'
               WHERE m.run_id=%s AND m.sequence>COALESCE(c.sequence,0)""",
            (run_id,),
        ).fetchone()["count"]
    return {
        "assignments": assignments,
        "tool_names": tool_names,
        "tool_results": [e["payload"] for e in events if e["kind"] == "tool_result"],
        "wp_jobs": jobs,
        "collaboration_backlog": int(backlog),
        "run_events": store.run_events(run_id, limit=1000),
    }
