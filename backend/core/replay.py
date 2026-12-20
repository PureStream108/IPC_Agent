from __future__ import annotations

import yaml

from backend.core.redaction import redact_flag
from backend.foundation import store as foundation_store


def _load(db, project_id: str):
    with db.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        row = conn.execute("SELECT * FROM projects WHERE id = %s", (project_id,)).fetchone()
        if row is None:
            return None
        contract, items = foundation_store.current_contract(conn, project_id)
        observations = foundation_store.observations(conn, project_id)
        work = conn.execute(
            "SELECT * FROM foundation_work WHERE project_id = %s ORDER BY id", (project_id,)
        ).fetchall()
    return row, contract, items, observations, work


def export_yaml(db, project_id: str) -> str | None:
    loaded = _load(db, project_id)
    if loaded is None:
        return None
    row, contract, items, observations, work = loaded
    data: dict = {
        "project": {
            "title": row["title"],
            "category": row["category"],
            "status": row["status"],
            "verdict": row.get("verdict"),
        }
    }
    if contract is not None:
        data["contract"] = {
            "version": contract.version,
            "objective": contract.objective,
            "scope": contract.scope,
            "policy": contract.policy,
            "items": [
                {"key": item.key, "kind": item.kind, "required": item.required} for item in items
            ],
        }
    data["observations"] = [
        {
            "id": observation.id,
            "kind": observation.kind,
            "source": observation.source_kind,
            "item": observation.item_key,
            "payload": observation.payload,
        }
        for observation in observations
    ]
    if work:
        data["work"] = [
            {"id": int(entry["id"]), "item": entry["item_key"], "status": entry["status"],
             "member": entry["member"]}
            for entry in work
        ]
    return yaml.dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)


def build_timeline(db, project_id: str) -> list[dict] | None:
    loaded = _load(db, project_id)
    if loaded is None:
        return None
    row, contract, items, observations, work = loaded
    events: list[dict] = [
        {
            "ts": row["created_at"],
            "kind": "project_created",
            "label": row["title"],
            "detail": f"category={row['category']}",
            "order": 0,
        }
    ]
    if contract is not None:
        events.append(
            {
                "ts": contract.created_at,
                "kind": "contract_declared",
                "label": f"v{contract.version}",
                "detail": contract.objective,
                "order": 1,
            }
        )
    for entry in work:
        events.append(
            {
                "ts": entry["created_at"],
                "kind": "work_opened",
                "label": f"w{entry['id']}",
                "detail": entry["question"],
                "order": 2,
            }
        )
        if entry["status"] in ("done", "dropped"):
            events.append(
                {
                    "ts": entry["updated_at"],
                    "kind": "work_closed",
                    "label": f"w{entry['id']}",
                    "detail": entry["status"],
                    "order": 3,
                }
            )
    for observation in observations:
        events.append(
            {
                "ts": observation.observed_at,
                "kind": observation.kind,
                "label": observation.ref,
                "detail": observation.source_ref,
                "order": 4,
            }
        )
    if row["wp_path"]:
        events.append(
            {"ts": row["updated_at"], "kind": "wp_written", "label": row["wp_path"], "detail": "", "order": 5}
        )
    if row["status"] in ("solved", "completed"):
        events.append(
            {
                "ts": row["flag_verified_at"] or row["updated_at"],
                "kind": row["status"],
                "label": row["title"],
                "detail": redact_flag(row["flag"]) or "",
                "order": 6,
            }
        )
    events.sort(key=lambda event: (str(event["ts"] or ""), event["order"]))
    return events
