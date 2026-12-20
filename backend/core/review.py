"""Project review over the contract, observation and judgment layers."""

from __future__ import annotations

import base64
import json
from datetime import datetime

from backend.foundation import store as foundation_store
from backend.foundation.evaluator import aggregate, evaluate

TERMINAL = frozenset({"solved", "completed", "stopped", "timeout", "failed", "infra_error"})


def _ts(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


class NotTerminal(Exception):
    """The project has not reached a terminal status yet."""


def _load(conn, project_id: str):
    row = conn.execute(
        "SELECT status, completion_policy FROM projects WHERE id = %s", (project_id,)
    ).fetchone()
    if row is None:
        return None
    contract, items = foundation_store.current_contract(conn, project_id)
    return row, contract, items, foundation_store.observations(conn, project_id)


def review(db, project_id: str, *, with_events: bool = True) -> dict | None:
    with db.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        loaded = _load(conn, project_id)
    if loaded is None:
        return None
    row, contract, items, observations = loaded
    if row["status"] not in TERMINAL:
        raise NotTerminal(project_id)
    judgments = evaluate(contract, items, observations)
    verdict = aggregate(items, judgments)
    checks = [
        {
            "item": judgment.item_key,
            "result": judgment.result,
            "refs": sorted(judgment.refs),
            "gaps": sorted(judgment.gaps),
        }
        for judgment in judgments
    ]
    payload = {
        "version": 1,
        "run_status": row["status"],
        "completion_policy": row["completion_policy"] or "unknown",
        "assessed_policy": contract.policy if contract else "unknown",
        "result": verdict or "insufficient",
        "checks": checks,
    }
    if with_events:
        events = [
            {
                "ref": observation.ref,
                "kind": observation.kind,
                "ts": _ts(observation.observed_at),
                "source": observation.source_kind,
            }
            for observation in observations
        ]
        ordered = sorted(events, key=lambda item: (str(item["ts"] or ""), item["ref"]))
        payload["events"] = [item for item in ordered if item["ts"]]
        payload["unknown_time"] = [item for item in ordered if not item["ts"]]
    return payload


def timeline(payload: dict) -> str:
    lines = []
    for event in payload.get("events", []):
        lines.append(f"[{event['ts']}] {str(event['kind']).upper()} {event['ref']}".rstrip())
        if event.get("source"):
            lines.append(f"  source={event['source']}")
    return "\n".join(lines) + "\n"


def _decode_cursor(cursor: str, project_id: str, bucket: str):
    if cursor is None:
        return None, None, None
    try:
        project, section, ts, kind, ref = json.loads(
            base64.b64decode(cursor, altchars=b"-_", validate=True)
        )
        if project != project_id or section != bucket:
            raise ValueError
        if not isinstance(kind, str) or not isinstance(ref, str):
            raise ValueError
        if (ts is None) != (bucket == "unknown_time"):
            raise ValueError
        moment = datetime.fromisoformat(ts) if ts is not None else None
        if moment is not None and moment.tzinfo is None:
            raise ValueError
        return moment, kind, ref
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid review cursor") from exc


def event_page(db, project_id: str, bucket: str, cursor: str | None, limit: int) -> dict | None:
    after = _decode_cursor(cursor, project_id, bucket)
    with db.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        row = conn.execute("SELECT status FROM projects WHERE id = %s", (project_id,)).fetchone()
        if row is None:
            return None
        if row["status"] not in TERMINAL:
            raise NotTerminal(project_id)
        rows: list[dict] = []
        if bucket == "events":
            moment, kind, ref = after
            statement = """
                SELECT observed_at AS ts, kind || '/' || id::text AS ref, kind,
                       source_kind AS source
                FROM foundation_observations
                WHERE project_id = %s
            """
            params: list = [project_id]
            if moment is not None:
                statement += " AND (observed_at, kind || '/' || id::text, kind) > (%s, %s, %s)"
                params.extend([moment, ref, kind])
            statement += " ORDER BY observed_at, ref, kind LIMIT %s"
            params.append(limit + 1)
            rows = conn.execute(statement, tuple(params)).fetchall()
    items = [dict(row) for row in rows[:limit]]
    for item in items:
        item["ts"] = _ts(item["ts"])
    next_cursor = None
    if len(rows) > limit:
        last = items[-1]
        data = [project_id, bucket, str(last["ts"]), last["kind"], last["ref"]]
        next_cursor = base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
    return {"items": items, "next_cursor": next_cursor}
