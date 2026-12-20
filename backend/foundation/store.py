"""Persistence for contracts, observations, judgments and the work queue."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from psycopg.types.json import Jsonb

from backend.foundation.models import (
    WORK_DONE,
    WORK_OPEN,
    Contract,
    Item,
    Judgment,
    Observation,
    Work,
)
from backend.projects.ids import utcnow


def _json(value: Any, default: Any):
    if value is None:
        return Jsonb(default)
    return Jsonb(value)


def _contract(row: dict) -> Contract:
    return Contract(
        project_id=row["project_id"],
        version=int(row["version"]),
        objective=row["objective"],
        scope=row["scope"] or "",
        policy=row["policy"] or "",
        permissions=row["permissions"] or {},
        budget=row["budget"] or {},
        stop_conditions=row["stop_conditions"] or [],
        created_by=row["created_by"],
        change_reason=row["change_reason"],
        created_at=row["created_at"],
    )


def _item(row: dict) -> Item:
    return Item(
        project_id=row["project_id"],
        contract_version=int(row["contract_version"]),
        key=row["item_key"],
        kind=row["kind"],
        required=bool(row["required"]),
        target=row["target"] or {},
        criteria=row["criteria"] or {},
        created_at=row["created_at"],
    )


def _observation(row: dict) -> Observation:
    return Observation(
        id=int(row["id"]),
        project_id=row["project_id"],
        kind=row["kind"],
        source_kind=row["source_kind"],
        source_ref=row["source_ref"] or "",
        item_key=row["item_key"],
        contract_version=int(row["contract_version"] or 0),
        condition=row["condition"] or {},
        artifact_ref=row["artifact_ref"],
        digest=row["digest"],
        payload=row["payload"] or {},
        observed_at=row["observed_at"],
    )


def _work(row: dict) -> Work:
    return Work(
        id=int(row["id"]),
        project_id=row["project_id"],
        item_key=row["item_key"],
        kind=row["kind"],
        status=row["status"],
        question=row["question"],
        delivery=row["delivery"] or {},
        budget=row["budget"] or {},
        member=row["member"],
        attempts=int(row["attempts"] or 0),
        lease_owner=row["lease_owner"],
        lease_token=row["lease_token"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _mirror(conn, project_id: str) -> None:
    """Project this project's work rows into the SDK shadow ledger."""

    from backend.foundation import shadow

    shadow.mirror(conn, project_id)


def create_contract(
    conn,
    project_id: str,
    *,
    objective: str,
    policy: str,
    items: list[dict],
    scope: str = "",
    permissions: dict | None = None,
    budget: dict | None = None,
    stop_conditions: list | None = None,
    created_by: str = "operator",
    reason: str | None = None,
) -> Contract:
    row = conn.execute(
        "SELECT COALESCE(max(version), 0) AS version FROM foundation_contracts WHERE project_id = %s",
        (project_id,),
    ).fetchone()
    version = int(row["version"]) + 1
    now = utcnow()
    conn.execute(
        """
        INSERT INTO foundation_contracts (
            project_id, version, objective, scope, policy, permissions,
            budget, stop_conditions, created_by, change_reason, created_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            project_id,
            version,
            objective,
            scope,
            policy,
            _json(permissions, {}),
            _json(budget, {}),
            _json(stop_conditions, []),
            created_by,
            reason,
            now,
        ),
    )
    for item in items:
        conn.execute(
            """
            INSERT INTO foundation_items (
                project_id, contract_version, item_key, kind, required,
                target, criteria, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                project_id,
                version,
                item["key"],
                item["kind"],
                bool(item.get("required", True)),
                _json(item.get("target"), {}),
                _json(item.get("criteria"), {}),
                now,
            ),
        )
    return Contract(
        project_id=project_id,
        version=version,
        objective=objective,
        scope=scope,
        policy=policy,
        permissions=permissions or {},
        budget=budget or {},
        stop_conditions=stop_conditions or [],
        created_by=created_by,
        change_reason=reason,
        created_at=now,
    )


def current_contract(conn, project_id: str) -> tuple[Contract | None, list[Item]]:
    row = conn.execute(
        "SELECT * FROM foundation_contracts WHERE project_id = %s ORDER BY version DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if row is None:
        return None, []
    contract = _contract(row)
    items = [
        _item(item)
        for item in conn.execute(
            "SELECT * FROM foundation_items WHERE project_id = %s AND contract_version = %s ORDER BY item_key",
            (project_id, contract.version),
        ).fetchall()
    ]
    return contract, items


def add_item(conn, project_id: str, *, key: str, kind: str, target=None, criteria=None, required=True) -> Item | None:
    contract, _ = current_contract(conn, project_id)
    if contract is None:
        return None
    now = utcnow()
    row = conn.execute(
        """
        INSERT INTO foundation_items (
            project_id, contract_version, item_key, kind, required, target, criteria, created_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (project_id, contract_version, item_key) DO NOTHING
        RETURNING *
        """,
        (
            project_id,
            contract.version,
            key,
            kind,
            bool(required),
            _json(target, {}),
            _json(criteria, {}),
            now,
        ),
    ).fetchone()
    return _item(row) if row else None


def _dedupe(kind: str, source_ref: str, item_key: str | None, payload: dict, artifact_ref: str | None) -> str:
    body = json.dumps(
        [kind, source_ref, item_key, payload, artifact_ref],
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(body.encode()).hexdigest()


def record(
    conn,
    project_id: str,
    *,
    kind: str,
    source_kind: str,
    source_ref: str = "",
    item_key: str | None = None,
    condition: dict | None = None,
    artifact_ref: str | None = None,
    digest: str | None = None,
    payload: dict | None = None,
    observed_at=None,
    contract_version: int = 0,
    dedupe_key: str | None = None,
) -> int | None:
    data = payload or {}
    key = dedupe_key or _dedupe(kind, source_ref, item_key, data, artifact_ref)
    row = conn.execute(
        """
        INSERT INTO foundation_observations (
            project_id, contract_version, kind, source_kind, source_ref, item_key,
            condition, artifact_ref, digest, payload, observed_at, dedupe_key
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (project_id, dedupe_key) DO NOTHING
        RETURNING id
        """,
        (
            project_id,
            contract_version,
            kind,
            source_kind,
            source_ref,
            item_key,
            _json(condition, {}),
            artifact_ref,
            digest,
            _json(data, {}),
            observed_at or utcnow(),
            key,
        ),
    ).fetchone()
    result = int(row["id"]) if row else None
    if result is not None:
        from backend.workers.attribution import link_observation

        link_observation(conn, project_id, result)
        from backend.foundation import shadow

        shadow.mirror_observation(
            project_id,
            key,
            kind,
            {
                "source_kind": source_kind,
                "source_ref": source_ref,
                "item_key": item_key,
                "condition": condition or {},
                "artifact_ref": artifact_ref,
                "digest": digest,
                "payload": data,
            },
        )
    return result


def observations(conn, project_id: str, *, item_key: str | None = None, after: int = 0, limit: int | None = None) -> list[Observation]:
    statement = "SELECT * FROM foundation_observations WHERE project_id = %s AND id > %s"
    params: list[Any] = [project_id, int(after or 0)]
    if item_key:
        statement += " AND item_key = %s"
        params.append(item_key)
    statement += " ORDER BY id"
    if limit:
        statement += " LIMIT %s"
        params.append(int(limit))
    return [_observation(row) for row in conn.execute(statement, tuple(params)).fetchall()]


def save_judgments(conn, project_id: str, judgments: list[Judgment], *, contract_version: int) -> None:
    """Persist one evaluation, ignoring any result computed for an older contract.

    Both halves are version-guarded: an older computation can neither overwrite
    a newer judgment (the ``ON CONFLICT`` predicate) nor insert a judgment the
    current contract does not own (the ``WHERE`` on the INSERT).
    """

    now = utcnow()
    for judgment in judgments:
        conn.execute(
            """
            INSERT INTO foundation_judgments (
                project_id, item_key, contract_version, result, refs, gaps, watermark, evaluated_at
            ) SELECT %s, %s, %s, %s, %s, %s, %s, %s
            WHERE %s >= (
                SELECT COALESCE(max(version), 0)
                FROM foundation_contracts
                WHERE project_id = %s
            )
            ON CONFLICT (project_id, item_key) DO UPDATE SET
                contract_version = EXCLUDED.contract_version,
                result = EXCLUDED.result,
                refs = EXCLUDED.refs,
                gaps = EXCLUDED.gaps,
                watermark = EXCLUDED.watermark,
                evaluated_at = EXCLUDED.evaluated_at
            WHERE foundation_judgments.contract_version <= EXCLUDED.contract_version
            """,
            (
                project_id,
                judgment.item_key,
                contract_version,
                judgment.result,
                _json(list(judgment.refs), []),
                _json(list(judgment.gaps), []),
                int(judgment.watermark),
                now,
                contract_version,
                project_id,
            ),
        )
    from backend.foundation import shadow

    shadow.mirror_judgments(project_id, judgments)


def judgments(conn, project_id: str) -> list[Judgment]:
    rows = conn.execute(
        "SELECT * FROM foundation_judgments WHERE project_id = %s ORDER BY item_key",
        (project_id,),
    ).fetchall()
    return [
        Judgment(
            item_key=row["item_key"],
            result=row["result"],
            refs=tuple(row["refs"] or ()),
            gaps=tuple(row["gaps"] or ()),
            watermark=int(row["watermark"] or 0),
        )
        for row in rows
    ]


def set_verdict(
    conn, project_id: str, value: str | None, *, contract_version: int | None = None
) -> None:
    """Persist the project verdict.

    When ``contract_version`` is given the write only lands while that contract
    is still the current one, so a computation that finished after a newer
    contract was committed cannot publish a stale conclusion.
    """

    if contract_version is None:
        conn.execute("UPDATE projects SET verdict = %s WHERE id = %s", (value, project_id))
        return
    conn.execute(
        """
        UPDATE projects SET verdict = %s
        WHERE id = %s
          AND %s >= (
              SELECT COALESCE(max(version), 0)
              FROM foundation_contracts
              WHERE project_id = %s
          )
        """,
        (value, project_id, contract_version, project_id),
    )


def verdict(conn, project_id: str) -> str | None:
    row = conn.execute("SELECT verdict FROM projects WHERE id = %s", (project_id,)).fetchone()
    return (row or {}).get("verdict")


def release_all_work(conn, project_id: str) -> int:
    """Return every claimed work unit to the open pool (project stop)."""

    return conn.execute(
        "UPDATE foundation_work SET status = 'open', member = NULL, lease_owner = NULL, "
        "lease_token = NULL, lease_expires_at = NULL, updated_at = %s "
        "WHERE project_id = %s AND status = 'claimed'",
        (utcnow(), project_id),
    ).rowcount


def ensure_work(
    conn,
    project_id: str,
    item_key: str,
    question: str,
    *,
    kind: str = "investigate",
    delivery: dict | None = None,
    budget: dict | None = None,
) -> int | None:
    now = utcnow()
    row = conn.execute(
        """
        INSERT INTO foundation_work (
            project_id, item_key, kind, status, question, delivery, budget, created_at, updated_at
        ) VALUES (%s, %s, %s, 'open', %s, %s, %s, %s, %s)
        ON CONFLICT (project_id, item_key) WHERE status IN ('open', 'claimed') DO NOTHING
        RETURNING id
        """,
        (project_id, item_key, kind, question, _json(delivery, {}), _json(budget, {}), now, now),
    ).fetchone()
    result = int(row["id"]) if row else None
    _mirror(conn, project_id)
    return result


def work_row(conn, project_id: str, work_id) -> Work | None:
    row = conn.execute(
        "SELECT * FROM foundation_work WHERE project_id = %s AND id = %s",
        (project_id, int(work_id)),
    ).fetchone()
    return _work(row) if row else None


def work_for_item(conn, project_id: str, item_key: str) -> Work | None:
    """Latest foundation work mirror for a planner/pentest work item key."""

    row = conn.execute(
        """SELECT * FROM foundation_work
           WHERE project_id = %s AND item_key = %s
           ORDER BY id DESC LIMIT 1""",
        (project_id, str(item_key)),
    ).fetchone()
    return _work(row) if row else None


def work_rows(conn, project_id: str) -> list[Work]:
    rows = conn.execute(
        "SELECT * FROM foundation_work WHERE project_id = %s ORDER BY id",
        (project_id,),
    ).fetchall()
    return [_work(row) for row in rows]


def open_work(conn, project_id: str) -> list[Work]:
    rows = conn.execute(
        """
        SELECT * FROM foundation_work
        WHERE project_id = %s AND status IN ('open', 'claimed')
        ORDER BY id
        """,
        (project_id,),
    ).fetchall()
    return [_work(row) for row in rows]


def claimed_work(conn, project_id: str) -> list[Work]:
    rows = conn.execute(
        """
        SELECT * FROM foundation_work
        WHERE project_id = %s AND status = 'claimed' AND lease_expires_at > now()
        ORDER BY id
        """,
        (project_id,),
    ).fetchall()
    return [_work(row) for row in rows]


def claim_work(conn, project_id: str, work_id, member: str, *, lease_owner: str, timeout: int = 120) -> str | None:
    token = uuid.uuid4().hex
    row = conn.execute(
        """
        UPDATE foundation_work SET
            status = 'claimed',
            member = %s,
            lease_owner = %s,
            lease_token = %s,
            lease_expires_at = now() + make_interval(secs => %s),
            attempts = attempts + 1,
            updated_at = now()
        WHERE project_id = %s AND id = %s AND status IN ('open', 'claimed')
          AND (lease_expires_at IS NULL OR lease_expires_at < now())
        RETURNING id
        """,
        (member, lease_owner, token, max(1, int(timeout)), project_id, int(work_id)),
    ).fetchone()
    _mirror(conn, project_id)
    return token if row else None


def adopt_work(conn, project_id: str, work_id, member: str, *, lease_owner: str) -> str | None:
    """Return the live lease token when this worker already holds the work."""

    row = conn.execute(
        """
        SELECT lease_token FROM foundation_work
        WHERE project_id = %s AND id = %s AND member = %s AND lease_owner = %s
          AND status = 'claimed' AND lease_expires_at > now()
        """,
        (project_id, int(work_id), member, lease_owner),
    ).fetchone()
    return row["lease_token"] if row else None


def heartbeat_work(conn, project_id: str, work_id, *, lease_owner: str, lease_token: str, timeout: int = 120) -> bool:
    row = conn.execute(
        """
        UPDATE foundation_work SET
            lease_expires_at = now() + make_interval(secs => %s),
            updated_at = now()
        WHERE project_id = %s AND id = %s AND lease_owner = %s AND lease_token = %s
        RETURNING id
        """,
        (max(1, int(timeout)), project_id, int(work_id), lease_owner, lease_token),
    ).fetchone()
    return row is not None


def release_work(conn, project_id: str, work_id, *, lease_owner: str, lease_token: str, status: str = WORK_OPEN) -> None:
    conn.execute(
        """
        UPDATE foundation_work SET
            status = %s, member = NULL, lease_owner = NULL, lease_token = NULL,
            lease_expires_at = NULL, updated_at = now()
        WHERE project_id = %s AND id = %s AND lease_owner = %s AND lease_token = %s
        """,
        (status, project_id, int(work_id), lease_owner, lease_token),
    )


def finish_work(conn, project_id: str, work_id, *, status: str = WORK_DONE, force: bool = False, lease_token: str | None = None) -> bool:
    statement = """
        UPDATE foundation_work SET
            status = %s, lease_owner = NULL, lease_token = NULL,
            lease_expires_at = NULL, updated_at = now()
        WHERE project_id = %s AND id = %s AND status IN ('open', 'claimed')
    """
    params: list[Any] = [status, project_id, int(work_id)]
    if not force:
        statement += " AND lease_token = %s"
        params.append(lease_token)
    row = conn.execute(statement + " RETURNING id", tuple(params)).fetchone()
    _mirror(conn, project_id)
    return row is not None


def expire_work(conn, project_id: str | None = None) -> int:
    if project_id:
        row = conn.execute(
            """
            UPDATE foundation_work SET status = 'open', member = NULL, lease_owner = NULL,
                lease_token = NULL, lease_expires_at = NULL, updated_at = now()
            WHERE project_id = %s AND status = 'claimed' AND lease_expires_at < now()
            RETURNING id
            """,
            (project_id,),
        ).fetchall()
    else:
        row = conn.execute(
            """
            UPDATE foundation_work SET status = 'open', member = NULL, lease_owner = NULL,
                lease_token = NULL, lease_expires_at = NULL, updated_at = now()
            WHERE status = 'claimed' AND lease_expires_at < now()
            RETURNING id
            """
        ).fetchall()
    return len(row or ())


def counts(conn, project_id: str) -> dict:
    rows = conn.execute(
        "SELECT status, count(*) AS n FROM foundation_work WHERE project_id = %s GROUP BY status",
        (project_id,),
    ).fetchall()
    return {row["status"]: int(row["n"]) for row in rows}
