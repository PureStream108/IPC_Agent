from __future__ import annotations

import secrets
from typing import Any

from backend.filename_util import numbered_filename
from backend.foundation.models import (
    OBS_OPERATOR_HINT,
    SOURCE_OPERATOR,
    TASK_ENGINE,
)
from backend.projects.ids import next_attachment_id, next_project_id, utcnow
from backend.projects.models import (
    Attachment,
    Broadcast,
    MemberSeat,
    ProjectDetail,
    ProjectMeta,
    ProjectReason,
    ProjectSummary,
)


def get_timeouts(conn: Any) -> tuple[int, int]:
    row = conn.execute("SELECT intent_timeout, reason_timeout FROM settings WHERE id = 1").fetchone()
    return row["intent_timeout"], row["reason_timeout"]


def reason_from_row(row: Any) -> ProjectReason | None:
    if row["reason_worker"] is None:
        return None
    return ProjectReason(
        worker=row["reason_worker"],
        trigger=row["reason_trigger"],
        started_at=row["reason_started_at"],
        last_heartbeat_at=row["reason_last_heartbeat_at"],
    )


# Statuses whose project must not gain or renew a reason lease. ``release`` stays
# possible there so an operator can still clean up a leftover lease.
TERMINAL_STATUSES = ("solved", "completed", "stopped", "timeout", "infra_error", "failed")


def clear_reason(conn: Any, project_id: str, worker: str | None = None) -> bool:
    """Release the reason lease, optionally only while ``worker`` still owns it."""

    statement = (
        "UPDATE projects SET reason_worker=NULL, reason_trigger=NULL, "
        "reason_started_at=NULL, reason_last_heartbeat_at=NULL WHERE id = %s"
    )
    params: list[Any] = [project_id]
    if worker is not None:
        statement += " AND reason_worker = %s"
        params.append(worker)
    row = conn.execute(statement + " RETURNING id", tuple(params)).fetchone()
    return row is not None


def claim_reason(conn: Any, project_id: str, worker: str, trigger: str) -> ProjectReason | None:
    """Atomically take or renew the reason lease for ``worker``.

    One conditional UPDATE decides the winner. PostgreSQL re-checks the row
    qualification against the latest committed version while a concurrent
    claim waits for the row lock, so a claimant that read the lease as free
    still loses instead of overwriting the winner. Returns the stored lease,
    or None when the project is missing, terminal, or leased to another worker.
    """

    now = utcnow()
    row = conn.execute(
        """
        UPDATE projects
        SET reason_worker = %s,
            reason_trigger = %s,
            reason_started_at = CASE WHEN reason_worker = %s THEN reason_started_at ELSE %s END,
            reason_last_heartbeat_at = %s,
            updated_at = %s
        WHERE id = %s
          AND status <> ALL(%s)
          AND (reason_worker IS NULL OR reason_worker = %s)
        RETURNING *
        """,
        (
            worker,
            trigger,
            worker,
            now,
            now,
            now,
            project_id,
            list(TERMINAL_STATUSES),
            worker,
        ),
    ).fetchone()
    return reason_from_row(row) if row is not None else None


def heartbeat_reason(conn: Any, project_id: str, worker: str) -> ProjectReason | None:
    """Extend the lease only while ``worker`` still holds it."""

    now = utcnow()
    row = conn.execute(
        """
        UPDATE projects
        SET reason_last_heartbeat_at = %s, updated_at = %s
        WHERE id = %s AND reason_worker = %s AND status <> ALL(%s)
        RETURNING *
        """,
        (now, now, project_id, worker, list(TERMINAL_STATUSES)),
    ).fetchone()
    return reason_from_row(row) if row is not None else None


def reason_holder(conn: Any, project_id: str) -> ProjectReason | None:
    row = conn.execute("SELECT * FROM projects WHERE id = %s", (project_id,)).fetchone()
    return reason_from_row(row) if row is not None else None


def expire_reason_leases(conn: Any, timeout: int, project_id: str | None = None) -> None:
    query = """
        UPDATE projects SET reason_worker=NULL, reason_trigger=NULL,
            reason_started_at=NULL, reason_last_heartbeat_at=NULL
        WHERE reason_worker IS NOT NULL AND reason_last_heartbeat_at IS NOT NULL
          AND reason_last_heartbeat_at < now() - make_interval(secs => %s)
    """
    params: tuple = (timeout,)
    if project_id is not None:
        query = query.replace("WHERE ", "WHERE id = %s AND ", 1)
        params = (project_id, timeout)
    conn.execute(query, params)


def project_meta(row: Any) -> ProjectMeta:
    return ProjectMeta(
        id=row["id"],
        external_id=row["external_id"],
        title=row["title"],
        category=row["category"],
        task_engine=row.get("task_engine") or TASK_ENGINE,
        completion_policy=row.get("completion_policy", "verified_flag"),
        status=row["status"],
        postprocess_status=row.get("postprocess_status", "not_started"),
        terminal_reason=row.get("terminal_reason"),
        flag=row["flag"],
        flag_verified_at=row.get("flag_verified_at"),
        wp_path=row["wp_path"],
        log_filename=row["log_filename"],
        runtime_phase=row["runtime_phase"],
        runtime_error=row["runtime_error"],
        verdict=row.get("verdict"),
        priority=int(row.get("priority") or 0),
        queued=row.get("queued_at") is not None,
        ended_at=row.get("ended_at"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        reason=reason_from_row(row),
    )


def get_project_row(conn: Any, project_id: str):
    return conn.execute("SELECT * FROM projects WHERE id = %s", (project_id,)).fetchone()


def create_project(
    conn: Any,
    title: str,
    origin: str,
    goal: str,
    category: str,
    hints: list[tuple[str, str]] | None = None,
    external_id: str | None = None,
    platform: str | None = None,
    pentest_setup=None,
    policy_override: str | None = None,
    priority: int = 0,
) -> str:
    from backend.foundation import store as foundation_store
    from backend.foundation.contracts import flag_items, goal_items

    pid = next_project_id(conn)
    now = utcnow()
    used = [
        r["log_filename"]
        for r in conn.execute(
            "SELECT COALESCE(NULLIF(log_filename, ''), id || '.jsonl') AS log_filename FROM projects "
            "UNION ALL SELECT log_filename FROM project_file_cleanup"
        )
    ]
    used.extend(("global.jsonl", "startup.jsonl"))
    log_filename = numbered_filename(title, ".jsonl", used, fallback=pid)
    setup = None
    if category == "pentest":
        from backend.pentest.models import Setup

        setup = Setup.model_validate(pentest_setup or {})
    policy = policy_override or (
        "platform_flags" if platform else ("goals" if category == "pentest" else "verified_flag")
    )
    conn.execute(
        "INSERT INTO projects (id, external_id, platform, title, category, status, completion_policy, "
        "task_engine, log_filename, priority, created_at, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, 'created', %s, %s, %s, %s, %s, %s)",
        (pid, external_id, platform, title, category, policy, TASK_ENGINE, log_filename, int(priority), now, now),
    )
    items = (
        goal_items(list(setup.goals or [goal]))
        if setup is not None
        else flag_items(policy=policy, external_id=external_id)
    )
    foundation_store.create_contract(
        conn,
        pid,
        objective=goal,
        scope=origin,
        policy=policy,
        items=items,
        created_by="operator",
    )
    for content, creator in hints or []:
        foundation_store.record(
            conn,
            pid,
            kind=OBS_OPERATOR_HINT,
            source_kind=SOURCE_OPERATOR,
            source_ref=creator,
            payload={"content": content, "creator": creator},
        )
    if setup is not None:
        from backend.pentest.store import initialize

        initialize(conn, pid, goal, origin, setup)
    return pid


def touch_project(conn: Any, project_id: str) -> None:
    conn.execute("UPDATE projects SET updated_at = %s WHERE id = %s", (utcnow(), project_id))


def set_status(conn: Any, project_id: str, status: str) -> None:
    conn.execute(
        "UPDATE projects SET status = %s, updated_at = %s WHERE id = %s",
        (status, utcnow(), project_id),
    )


def set_priority(conn: Any, project_id: str, priority: int) -> None:
    conn.execute(
        "UPDATE projects SET priority = %s, updated_at = %s WHERE id = %s",
        (int(priority), utcnow(), project_id),
    )


def enqueue(conn: Any, project_id: str) -> None:
    conn.execute(
        "UPDATE projects SET queued_at = COALESCE(queued_at, now()), updated_at = %s WHERE id = %s",
        (utcnow(), project_id),
    )


def dequeue(conn: Any, project_id: str) -> None:
    conn.execute(
        "UPDATE projects SET queued_at = NULL, updated_at = %s WHERE id = %s",
        (utcnow(), project_id),
    )


def queued_projects(conn: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM projects WHERE queued_at IS NOT NULL "
        "AND status IN ('created', 'stopped', 'parked') "
        "ORDER BY priority DESC, created_at ASC, id ASC"
    ).fetchall()
    return [dict(row) for row in rows]


def queue_snapshot(conn: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id AS project_id, title, priority, status, runtime_phase AS phase, "
        "queued_at, created_at FROM projects WHERE queued_at IS NOT NULL "
        "AND status IN ('created', 'stopped', 'parked') "
        "ORDER BY priority DESC, created_at ASC, id ASC"
    ).fetchall()
    return [dict(row) for row in rows]


def set_runtime_phase(
    conn: Any,
    project_id: str,
    phase: str,
    error: str | None = None,
) -> None:
    safe_phase = str(phase or "idle").strip()[:80] or "idle"
    safe_error = str(error).strip()[:2_000] if error else None
    conn.execute(
        "UPDATE projects SET runtime_phase = %s, runtime_error = %s, updated_at = %s WHERE id = %s",
        (safe_phase, safe_error, utcnow(), project_id),
    )


def claim_project_lease(
    conn: Any,
    project_id: str,
    owner: str,
    *,
    token: str | None = None,
    timeout: int = 90,
) -> str | None:
    now = utcnow()
    if token:
        row = conn.execute(
            """
            UPDATE projects
            SET last_heartbeat_at = %s,
                lease_expires_at = %s::timestamptz + make_interval(secs => %s),
                updated_at = %s
            WHERE id = %s AND lease_owner = %s AND lease_token = %s
              AND lease_expires_at IS NOT NULL AND lease_expires_at > now()
            RETURNING lease_token
            """,
            (now, now, timeout, now, project_id, owner, token),
        ).fetchone()
        return row["lease_token"] if row else None
    new_token = secrets.token_urlsafe(24)
    row = conn.execute(
        """
        UPDATE projects
        SET lease_owner = %s, lease_token = %s,
            lease_version = lease_version + 1,
            last_heartbeat_at = %s,
            lease_expires_at = %s::timestamptz + make_interval(secs => %s),
            updated_at = %s
        WHERE id = %s
          AND (
              lease_owner IS NULL
              OR (lease_expires_at IS NOT NULL AND lease_expires_at <= now())
          )
        RETURNING lease_token
        """,
        (owner, new_token, now, now, timeout, now, project_id),
    ).fetchone()
    return row["lease_token"] if row else None


def release_project_lease(conn: Any, project_id: str, owner: str, token: str) -> bool:
    return conn.execute(
        """
        UPDATE projects
        SET lease_owner = NULL, lease_token = NULL, lease_expires_at = NULL,
            last_heartbeat_at = NULL, updated_at = now()
        WHERE id = %s AND lease_owner = %s AND lease_token = %s
        """,
        (project_id, owner, token),
    ).rowcount == 1


def set_flag(conn: Any, project_id: str, flag: str) -> None:
    conn.execute(
        "UPDATE projects SET flag = %s, updated_at = %s WHERE id = %s", (flag, utcnow(), project_id)
    )


def set_wp_path(conn: Any, project_id: str, wp_path: str) -> None:
    conn.execute(
        "UPDATE projects SET wp_path = %s, updated_at = %s WHERE id = %s",
        (wp_path, utcnow(), project_id),
    )


def project_log_filename(conn: Any, project_id: str) -> str | None:
    row = conn.execute("SELECT log_filename FROM projects WHERE id = %s", (project_id,)).fetchone()
    return row["log_filename"] if row else None


def reset_project_counter_if_empty(conn: Any) -> None:
    # Lock before the separate snapshot that checks for concurrent inserts.
    conn.execute("SELECT value FROM counters WHERE name = 'project' FOR UPDATE")
    row = conn.execute(
        "SELECT 1 FROM projects UNION ALL SELECT 1 FROM project_file_cleanup LIMIT 1"
    ).fetchone()
    if row is None:
        conn.execute("UPDATE counters SET value = 0 WHERE name = 'project'")


def delete_project(conn: Any, project_id: str) -> None:
    conn.execute(
        """
        WITH removed AS (
            DELETE FROM projects WHERE id = %s RETURNING id, log_filename
        )
        INSERT INTO project_file_cleanup (project_id, log_filename)
        SELECT id, COALESCE(NULLIF(log_filename, ''), id || '.jsonl') FROM removed
        """,
        (project_id,),
    )


def create_attachment(conn: Any, project_id: str, filename: str, path: str) -> Attachment:
    now = utcnow()
    aid = next_attachment_id(conn, project_id)
    row = conn.execute(
        "INSERT INTO attachments (id, project_id, filename, path, created_at) VALUES (%s, %s, %s, %s, %s) "
        "RETURNING id, filename, path, created_at",
        (aid, project_id, filename, path, now),
    ).fetchone()
    return Attachment.model_validate(row)


def list_attachments(conn: Any, project_id: str) -> list[Attachment]:
    rows = conn.execute(
        "SELECT * FROM attachments WHERE project_id = %s ORDER BY created_at, id", (project_id,)
    ).fetchall()
    return [
        Attachment(id=r["id"], filename=r["filename"], path=r["path"], created_at=r["created_at"])
        for r in rows
    ]


def add_broadcast(conn: Any, project_id: str | None, title: str, flag: str) -> Broadcast:
    now = utcnow()
    cur = conn.execute(
        "INSERT INTO broadcasts (project_id, title, flag, created_at) VALUES (%s, %s, %s, %s) RETURNING id",
        (project_id, title, flag, now),
    )
    row = cur.fetchone()
    return Broadcast(id=row["id"], project_id=project_id, title=title, flag=flag, created_at=now)


def list_broadcasts(conn: Any, limit: int = 50) -> list[Broadcast]:
    rows = conn.execute(
        "SELECT * FROM broadcasts ORDER BY id DESC LIMIT %s", (limit,)
    ).fetchall()
    return [
        Broadcast(
            id=r["id"],
            project_id=r["project_id"],
            title=r["title"],
            flag=r["flag"],
            created_at=r["created_at"],
        )
        for r in rows
    ]


def list_members(conn: Any, project_id: str) -> list[MemberSeat]:
    rows = conn.execute(
        """
        SELECT w.member, w.id AS work_id, w.item_key, w.status AS work_status,
               w.lease_owner, s.session_id
        FROM foundation_work w
        LEFT JOIN member_message_sessions s
               ON s.project_id = w.project_id AND s.member = w.member
        WHERE w.project_id = %s AND w.member IS NOT NULL
        ORDER BY w.id DESC
        """,
        (project_id,),
    ).fetchall()
    seats: dict[str, MemberSeat] = {}
    for row in rows:
        seats.setdefault(
            row["member"],
            MemberSeat(
                member=row["member"],
                work_id=int(row["work_id"]),
                item_key=row["item_key"],
                work_status=row["work_status"],
                lease_owner=row["lease_owner"],
                session_id=row["session_id"],
            ),
        )
    return list(seats.values())


def project_detail(conn: Any, project_id: str) -> ProjectDetail | None:
    row = get_project_row(conn, project_id)
    if row is None:
        return None
    return ProjectDetail(
        project=project_meta(row),
        members=list_members(conn, project_id),
        attachments=list_attachments(conn, project_id),
    )


PROJECT_TOTALS_SQL = """
    SELECT p.*,
        totals.item_count, totals.open_item_count,
        (SELECT COUNT(*) FROM foundation_observations o WHERE o.project_id = p.id) AS observation_count,
        (SELECT COUNT(*) FROM foundation_work w WHERE w.project_id = p.id AND w.status IN ('open','claimed')) AS open_work_count,
        (SELECT COUNT(DISTINCT w.member) FROM foundation_work w WHERE w.project_id = p.id AND w.member IS NOT NULL) AS member_count
    FROM projects p
    CROSS JOIN LATERAL (
        SELECT COUNT(*) AS item_count,
           COUNT(*) FILTER (WHERE i.required AND j.result IS DISTINCT FROM 'supported') AS open_item_count
        FROM foundation_items i
        LEFT JOIN foundation_judgments j USING (project_id, contract_version, item_key)
        WHERE i.project_id = p.id AND i.contract_version = (
        SELECT MAX(version) FROM foundation_contracts WHERE project_id = p.id
        )
    ) totals
"""


def project_summaries(conn: Any) -> list[ProjectSummary]:
    rows = conn.execute(PROJECT_TOTALS_SQL + " ORDER BY p.created_at").fetchall()
    result: list[ProjectSummary] = []
    for row in rows:
        meta = project_meta(row)
        result.append(
            ProjectSummary(
                **meta.model_dump(),
                item_count=int(row["item_count"]),
                open_item_count=int(row["open_item_count"]),
                observation_count=int(row["observation_count"]),
                open_work_count=int(row["open_work_count"]),
                member_count=int(row["member_count"]),
            )
        )
    return result
