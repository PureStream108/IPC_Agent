"""Close a project only when the judgments support every required item."""

from __future__ import annotations

from backend.core.postprocess_store import enqueue_postprocess
from backend.foundation import controller
from backend.foundation.models import SUPPORTED

CLOSED_STATUSES = ("solved", "completed")


def close(connection, project_id: str) -> dict:
    state = controller.recompute(connection, project_id)
    contract = state["contract"]
    verdict = state["verdict"]
    if contract is None:
        return {"closed": False, "verdict": None, "reason": "no_contract"}
    if verdict != SUPPORTED:
        return {"closed": False, "verdict": verdict, "reason": "verdict_not_supported"}
    row = connection.execute(
        "SELECT status, flag FROM projects WHERE id = %s FOR UPDATE", (project_id,)
    ).fetchone()
    if row is None:
        return {"closed": False, "verdict": verdict, "reason": "project_missing"}
    if str(row["status"] or "") in CLOSED_STATUSES:
        return {"closed": True, "verdict": verdict, "already": True, "policy": contract.policy}
    if contract.policy == "goals":
        connection.execute(
            "UPDATE projects SET status = 'completed', terminal_reason = NULL, updated_at = now() "
            "WHERE id = %s",
            (project_id,),
        )
    else:
        flag = str(row["flag"] or "").strip()
        if not flag:
            return {"closed": False, "verdict": verdict, "reason": "flag_missing"}
        connection.execute(
            """
            UPDATE projects SET status = 'solved', terminal_reason = NULL,
                flag_verified_at = COALESCE(flag_verified_at, now()),
                postprocess_status = CASE
                    WHEN postprocess_status = 'completed' THEN postprocess_status ELSE 'pending' END,
                updated_at = now()
            WHERE id = %s
            """,
            (project_id,),
        )
    enqueue_postprocess(connection, project_id)
    flag = str(row["flag"] or "").strip()
    if contract.policy != "goals" and flag:
        from backend.projects.store import add_broadcast

        title_row = connection.execute(
            "SELECT title FROM projects WHERE id = %s", (project_id,)
        ).fetchone()
        add_broadcast(
            connection,
            project_id,
            str((title_row or {}).get("title") or project_id),
            flag,
        )
    return {"closed": True, "verdict": verdict, "policy": contract.policy, "flag": row["flag"]}
