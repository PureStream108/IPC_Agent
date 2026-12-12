"""Keyset pages over public review events, without loading or adjudicating a full project."""

import base64
import json
from datetime import datetime

from backend.core.project_review import PUBLIC_ID
from backend.core.review_store import RECEIPTS, SUBMISSIONS, review_transaction


def _after(cursor, pid, bucket):
    if cursor is None:
        return None, "", ""
    try:
        project, section, ts, ref, kind = json.loads(
            base64.b64decode(cursor, altchars=b"-_", validate=True)
        )
        if (
            project != pid
            or section != bucket
            or not isinstance(ref, str)
            or not isinstance(kind, str)
        ):
            raise ValueError
        if (ts is None) != (bucket == "unknown_time"):
            raise ValueError
        dt = datetime.fromisoformat(ts) if ts is not None else None
        if dt is not None and dt.tzinfo is None:
            raise ValueError
        return dt, ref, kind
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid review cursor") from exc


def event_page(db, pid, bucket, cursor, limit):
    after = _after(cursor, pid, bucket)
    with review_transaction(db, pid) as (conn, snap):
        if snap is None:
            return None
        streams = [
            "SELECT NULL::text AS prefix,NULL::text AS id, p.kind,p.ts FROM projects, LATERAL (VALUES ('created',created_at), ('terminal_status_recorded',NULL::timestamptz), ('verification_time_recorded',flag_verified_at)) AS p(kind,ts) WHERE projects.id=%s AND (p.kind<>'verification_time_recorded' OR p.ts IS NOT NULL)",
            "SELECT 'fact',id,'statement_recorded',created_at FROM facts WHERE project_id=%s",
            "SELECT 'intent',id,'goal_edge_recorded',concluded_at FROM intents WHERE project_id=%s AND to_fact_id='goal'",
        ]
        if snap.policy in {"verified_flag", "platform_flags"}:
            streams.append(
                f"SELECT 'submission',id::text,e.kind,e.ts FROM ({SUBMISSIONS}) s CROSS JOIN LATERAL (VALUES ('submission_recorded',created_at), ('confirmation_recorded',verified_at)) e(kind,ts) WHERE e.kind='submission_recorded' OR (matches AND status='verified')"
            )
        if snap.policy == "platform_flags":
            streams.append(
                f"SELECT 'receipt',id,'platform_submission_recorded',submitted_at FROM ({RECEIPTS}) r"
            )
        if snap.policy == "goals":
            streams.append(
                "SELECT kind,id,'record_created',created_at FROM pentest_records WHERE project_id=%s AND kind IN ('goal','finding','evidence')"
            )
        null_filter = "IS NULL" if bucket == "unknown_time" else "IS NOT NULL"
        query = f"""WITH raw AS ({" UNION ALL ".join(streams)}), public AS (
          SELECT ts,kind COLLATE "C" AS kind, (CASE WHEN prefix IS NULL THEN 'project' ELSE prefix||'/'||
            CASE WHEN left(id,1) IN ('f','i') AND length(id)>1 AND translate(substr(id,2),'0123456789','')='' THEN id
                 WHEN id ~ %s THEN id ELSE 'ref-'||left(encode(sha256(convert_to(id,'UTF8')),'hex'),16) END END) COLLATE "C" AS ref
          FROM raw WHERE ts {null_filter})
          SELECT ts,ref,kind FROM public WHERE (coalesce(ts,'-infinity'),ref,kind) >
            (coalesce(%s::timestamptz,'-infinity'),%s,%s) ORDER BY ts,ref,kind LIMIT %s"""
        rows = conn.execute(
            query, (*([pid] * len(streams)), f"^({PUBLIC_ID})$", *after, limit + 1)
        ).fetchall()
    items = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        last = items[-1]
        data = [pid, bucket, last["ts"], last["ref"], last["kind"]]
        next_cursor = base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
    return {"items": items, "next_cursor": next_cursor}
