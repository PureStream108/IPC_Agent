from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from psycopg.types.json import Jsonb

SUPPORTED = "supported"
CONCLUSIONS = (SUPPORTED, "refuted", "inconclusive")
TESTED_VULNERABLE = "tested-vulnerable"
TESTED_CLEAN = "tested-clean"
UNTESTED = "untested"
BLOCKED = "blocked"

SOURCE_FIELDS = (
    "assets",
    "coverages",
    "findings",
    "blockers",
    "worker_attempts",
    "observations",
    "contract",
    "items",
    "judgments",
)

__all__ = [
    "CONCLUSIONS",
    "Sources",
    "build_projection",
    "get_state",
    "load_sources",
    "record_attempt",
    "refresh_state",
]


@dataclass(frozen=True)
class Sources:
    assets: Sequence[Mapping[str, Any]] = ()
    coverages: Sequence[Mapping[str, Any]] = ()
    findings: Sequence[Mapping[str, Any]] = ()
    blockers: Sequence[Mapping[str, Any]] = ()
    worker_attempts: Sequence[Mapping[str, Any]] = ()
    observations: Sequence[Mapping[str, Any]] = ()
    contract: Mapping[str, Any] | None = None
    items: Sequence[Mapping[str, Any]] = ()
    judgments: Sequence[Mapping[str, Any]] = ()


@dataclass(frozen=True)
class _ObservationIndex:
    evidence: dict[str, set[str]]
    findings: dict[str, set[str]]
    goal_evidence: dict[str, set[str]]
    goal_findings: dict[str, set[str]]
    by_item: dict[str, set[str]]


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _time(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except (TypeError, ValueError):
            pass
    return str(value)


def _refs(values: Any) -> list[str]:
    if values is None or isinstance(values, (bytes, bytearray)):
        return []
    if isinstance(values, str):
        values = [values]
    try:
        iterator = iter(values)
    except TypeError:
        return []
    out: set[str] = set()
    for value in iterator:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            out.add(text)
    return sorted(out)


def _evidence_ids(data: Mapping[str, Any]) -> list[str]:
    return _refs(data.get("evidence_ids"))


def _row_state(row: Mapping[str, Any]) -> str:
    state = row.get("state")
    if state in (None, ""):
        state = _mapping(row.get("data")).get("state")
    return _text(state)


def _row_ref(row: Mapping[str, Any]) -> str:
    return _text(row.get("id")).strip()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _observation_index(observations: Sequence[Mapping[str, Any]]) -> _ObservationIndex:
    evidence: dict[str, set[str]] = defaultdict(set)
    findings: dict[str, set[str]] = defaultdict(set)
    goal_evidence: dict[str, set[str]] = defaultdict(set)
    goal_findings: dict[str, set[str]] = defaultdict(set)
    by_item: dict[str, set[str]] = defaultdict(set)
    for obs in observations:
        kind = _text(obs.get("kind"))
        oid = obs.get("id")
        if oid is None or not kind:
            continue
        ref = f"{kind}/{oid}"
        payload = _mapping(obs.get("payload"))
        if kind == "evidence_recorded":
            key = payload.get("key")
            if key not in (None, ""):
                evidence[str(key)].add(ref)
        elif kind in ("finding_recorded", "finding_rejected"):
            key = payload.get("key")
            if key not in (None, ""):
                findings[str(key)].add(ref)
        elif kind == "goal_proven":
            for embedded in payload.get("evidence") or ():
                key = embedded.get("key") if isinstance(embedded, Mapping) else embedded
                if key not in (None, ""):
                    goal_evidence[str(key)].add(ref)
            for embedded in payload.get("findings") or ():
                key = embedded.get("key") if isinstance(embedded, Mapping) else embedded
                if key not in (None, ""):
                    goal_findings[str(key)].add(ref)
        item_key = obs.get("item_key")
        if item_key not in (None, ""):
            by_item[str(item_key)].add(ref)
    return _ObservationIndex(
        evidence=dict(evidence),
        findings=dict(findings),
        goal_evidence=dict(goal_evidence),
        goal_findings=dict(goal_findings),
        by_item=dict(by_item),
    )


def _evidence_observation_refs(index: _ObservationIndex, evidence_ids: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for eid in evidence_ids:
        out.add(eid)
        out.update(index.evidence.get(eid, ()))
        out.update(index.goal_evidence.get(eid, ()))
    return out


def _coverage_refs(row: Mapping[str, Any], index: _ObservationIndex) -> set[str]:
    cid = _row_ref(row)
    out: set[str] = {cid} if cid else set()
    out.update(_evidence_observation_refs(index, _evidence_ids(_mapping(row.get("data")))))
    return out


def _finding_evidence_ids(row: Mapping[str, Any]) -> list[str]:
    data = _mapping(row.get("data"))
    ids: set[str] = set(_evidence_ids(data))
    for review in data.get("reviews") or ():
        if isinstance(review, Mapping):
            ids.update(_evidence_ids(review))
    return sorted(ids)


def _finding_refs(row: Mapping[str, Any], index: _ObservationIndex) -> set[str]:
    fid = _row_ref(row)
    out: set[str] = {fid} if fid else set()
    out.update(_evidence_observation_refs(index, _finding_evidence_ids(row)))
    out.update(index.findings.get(fid, ()))
    out.update(index.goal_findings.get(fid, ()))
    return out


def _clean_parent_id(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)


def _asset_views(
    assets: Sequence[Mapping[str, Any]],
    coverages: Sequence[Mapping[str, Any]],
    findings: Sequence[Mapping[str, Any]],
    index: _ObservationIndex,
) -> list[dict[str, Any]]:
    scoped = [row for row in assets if _mapping(row.get("data")).get("in_scope", True)]
    in_scope = {_row_ref(row) for row in scoped}
    by_asset_cov: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in coverages:
        aid = _text(_mapping(row.get("data")).get("asset_id")).strip()
        if aid in in_scope:
            by_asset_cov[aid].append(row)
    by_asset_finding: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in findings:
        aid = _text(_mapping(row.get("data")).get("asset_id")).strip()
        if aid in in_scope:
            by_asset_finding[aid].append(row)

    views: list[dict[str, Any]] = []
    for row in scoped:
        aid = _row_ref(row)
        data = _mapping(row.get("data"))
        asset_coverages = by_asset_cov.get(aid, [])
        asset_findings = by_asset_finding.get(aid, [])
        tested: list[Mapping[str, Any]] = []
        failed: list[Mapping[str, Any]] = []
        confirmed: list[Mapping[str, Any]] = []
        for cov in asset_coverages:
            state = _row_state(cov)
            if state == "tested" and _evidence_ids(_mapping(cov.get("data"))):
                tested.append(cov)
            elif state == "failed":
                failed.append(cov)
        for finding in asset_findings:
            if _row_state(finding) == "confirmed" and _evidence_ids(_mapping(finding.get("data"))):
                confirmed.append(finding)

        if confirmed:
            status = TESTED_VULNERABLE
        elif failed:
            status = BLOCKED
        elif tested:
            status = TESTED_CLEAN
        else:
            status = UNTESTED

        refs: set[str] = {aid} if aid else set()
        if status == TESTED_VULNERABLE:
            for finding in confirmed:
                refs.update(_finding_refs(finding, index))
            for cov in tested:
                refs.update(_coverage_refs(cov, index))
        elif status == TESTED_CLEAN:
            for cov in tested:
                refs.update(_coverage_refs(cov, index))
        elif status == BLOCKED:
            for cov in failed:
                refs.update(_coverage_refs(cov, index))
        else:
            for cov in asset_coverages:
                refs.update(_coverage_refs(cov, index))
        if not refs:
            refs = {aid or "asset:unknown"}

        topology_item = {
            "id": aid,
            "kind": _text(data.get("kind")),
            "value": _text(data.get("value")),
            "parent_id": _clean_parent_id(data.get("parent_id")),
            "status": status,
            "evidence_refs": sorted(refs),
            "coverage_refs": sorted({_row_ref(cov) for cov in asset_coverages if _row_ref(cov)}),
            "finding_refs": sorted({_row_ref(finding) for finding in asset_findings if _row_ref(finding)}),
        }
        views.append(
            {
                "id": aid,
                "asset_kind": topology_item["kind"],
                "value": topology_item["value"],
                "parent_id": topology_item["parent_id"],
                "status": status,
                "coverages": asset_coverages,
                "findings": asset_findings,
                "tested": tested,
                "failed": failed,
                "confirmed": confirmed,
                "topology": topology_item,
            }
        )
    views.sort(key=lambda view: (view["asset_kind"], view["value"], view["id"]))
    return views


def _build_attempts(
    views: Sequence[Mapping[str, Any]],
    worker_attempts: Sequence[Mapping[str, Any]],
    index: _ObservationIndex,
) -> list[dict[str, Any]]:
    attempts: list[dict[str, Any]] = []
    for view in views:
        aid = _text(view["id"])
        for row in view["coverages"]:
            cid = _row_ref(row)
            data = _mapping(row.get("data"))
            state = _row_state(row) or "unknown"
            evidence_ids = _evidence_ids(data)
            if state == "tested" and evidence_ids:
                conclusion = SUPPORTED
            else:
                conclusion = "inconclusive"
            attempts.append(
                {
                    "id": cid,
                    "source": "coverage",
                    "question": _text(data.get("test")) or cid,
                    "method": "coverage",
                    "result": state,
                    "conclusion": conclusion,
                    "evidence_refs": sorted(_coverage_refs(row, index)),
                    "state_refs": [aid],
                    "occurred_at": _time(row.get("updated_at") or row.get("created_at")),
                    "asset_id": aid,
                    "test": _text(data.get("test")),
                }
            )
        for row in view["findings"]:
            fid = _row_ref(row)
            data = _mapping(row.get("data"))
            state = _row_state(row) or "candidate"
            evidence_ids = _evidence_ids(data)
            if state == "confirmed":
                conclusion = SUPPORTED if evidence_ids else "inconclusive"
            elif state == "rejected":
                conclusion = "refuted"
            else:
                conclusion = "inconclusive"
            title = _text(data.get("title"))
            vulnerability = _text(data.get("vulnerability"))
            attempts.append(
                {
                    "id": fid,
                    "source": "finding",
                    "question": title or vulnerability or fid,
                    "method": "finding",
                    "result": state,
                    "conclusion": conclusion,
                    "evidence_refs": sorted(_finding_refs(row, index)),
                    "state_refs": [aid],
                    "occurred_at": _time(row.get("updated_at") or row.get("created_at")),
                    "asset_id": aid,
                    "title": title,
                    "vulnerability": vulnerability,
                    "severity": _text(data.get("severity")),
                }
            )
    for row in worker_attempts:
        wid = row.get("id")
        if wid is None:
            continue
        conclusion = _text(row.get("conclusion"))
        if conclusion not in CONCLUSIONS:
            conclusion = "inconclusive"
        attempts.append(
            {
                "id": f"worker_attempt:{wid}",
                "source": "worker_attempt",
                "question": _text(row.get("question")),
                "method": _text(row.get("method")),
                "result": _text(row.get("result")),
                "conclusion": conclusion,
                "evidence_refs": _refs(row.get("evidence_refs")),
                "state_refs": _refs(row.get("state_refs")),
                "occurred_at": _time(row.get("occurred_at") or row.get("created_at")),
                "worker_id": row.get("worker_id"),
                "slot": row.get("slot"),
            }
        )
    attempts.sort(key=lambda attempt: (attempt["occurred_at"], attempt["id"]))
    return attempts


def _item_description(item: Mapping[str, Any]) -> str:
    if _text(item.get("kind")) == "flag":
        return "flag"
    criteria = _mapping(item.get("criteria"))
    target = _mapping(item.get("target"))
    return _text(
        criteria.get("description")
        or target.get("description")
        or item.get("item_key")
        or item.get("key")
    )


def _item_ref(item: Mapping[str, Any], contract_version: Any) -> str:
    key = _text(item.get("item_key") or item.get("key"))
    version = item.get("contract_version", contract_version)
    if version is None:
        return f"foundation_item:{key}"
    return f"foundation_item:{key}@{version}"


def _open_requirements(
    sources: Sources, index: _ObservationIndex
) -> list[dict[str, Any]]:
    items = sources.items or ()
    contract = sources.contract
    contract_version = contract.get("version") if contract is not None else None
    by_key: dict[str, Mapping[str, Any]] = {}
    for judgment in sources.judgments or ():
        if not isinstance(judgment, Mapping):
            continue
        jv = judgment.get("contract_version")
        if contract_version is not None and jv is not None and str(jv) != str(contract_version):
            continue
        key = judgment.get("item_key")
        if key is not None:
            by_key[str(key)] = judgment

    out: list[dict[str, Any]] = []
    for item in items:
        if not item.get("required", False):
            continue
        key = _text(item.get("item_key") or item.get("key"))
        if not key:
            continue
        judgment = by_key.get(key)
        result = _text(judgment.get("result")) if judgment is not None else None
        if result == SUPPORTED:
            continue
        refs: set[str] = {_item_ref(item, contract_version)}
        if judgment is not None:
            refs.update(_refs(judgment.get("refs")))
            gaps = _refs(judgment.get("gaps"))
        else:
            gaps = ["not_evaluated"]
        refs.update(index.by_item.get(key, ()))
        out.append(
            {
                "kind": "open_requirement",
                "item_key": key,
                "item_kind": _text(item.get("kind")),
                "description": _item_description(item),
                "required": True,
                "result": result,
                "gaps": gaps,
                "evidence_refs": sorted(refs),
            }
        )
    return out


def _build_frontier(
    views: Sequence[Mapping[str, Any]],
    attempts: Sequence[Mapping[str, Any]],
    sources: Sources,
    index: _ObservationIndex,
) -> list[dict[str, Any]]:
    frontier: list[dict[str, Any]] = []
    for view in views:
        aid = _text(view["id"])
        if view["status"] == UNTESTED:
            frontier.append(
                {
                    "kind": "untested_asset",
                    "asset_id": aid,
                    "asset_kind": view["asset_kind"],
                    "value": view["value"],
                    "parent_id": view["parent_id"],
                    "evidence_refs": list(view["topology"]["evidence_refs"]),
                }
            )
        elif view["status"] == BLOCKED:
            frontier.append(
                {
                    "kind": "blocked_asset",
                    "asset_id": aid,
                    "asset_kind": view["asset_kind"],
                    "value": view["value"],
                    "parent_id": view["parent_id"],
                    "evidence_refs": list(view["topology"]["evidence_refs"]),
                }
            )
        for row in view["coverages"]:
            state = _row_state(row)
            if state not in ("failed", "in_progress"):
                continue
            cid = _row_ref(row)
            data = _mapping(row.get("data"))
            frontier.append(
                {
                    "kind": "blocked_coverage" if state == "failed" else "in_progress_coverage",
                    "coverage_id": cid,
                    "asset_id": aid,
                    "value": view["value"],
                    "test": _text(data.get("test")),
                    "state": state,
                    "evidence_refs": sorted(_coverage_refs(row, index)),
                }
            )
        for row in view["findings"]:
            state = _row_state(row)
            if state in ("confirmed", "rejected"):
                continue
            fid = _row_ref(row)
            data = _mapping(row.get("data"))
            frontier.append(
                {
                    "kind": "pending_finding",
                    "finding_id": fid,
                    "asset_id": aid,
                    "value": view["value"],
                    "title": _text(data.get("title")),
                    "state": state or "candidate",
                    "evidence_refs": sorted(_finding_refs(row, index)),
                }
            )

    frontier.extend(_open_requirements(sources, index))

    for attempt in attempts:
        if attempt["source"] != "worker_attempt" or attempt["conclusion"] != "inconclusive":
            continue
        frontier.append(
            {
                "kind": "open_attempt",
                "attempt_id": attempt["id"],
                "source": "worker_attempt",
                "question": attempt["question"],
                "method": attempt["method"],
                "result": attempt["result"],
                "evidence_refs": sorted({attempt["id"], *attempt["evidence_refs"]}),
                "state_refs": list(attempt["state_refs"]),
                "occurred_at": attempt["occurred_at"],
            }
        )

    for row in sources.blockers or ():
        if _row_state(row) != "open":
            continue
        bid = _row_ref(row)
        if not bid:
            continue
        data = _mapping(row.get("data"))
        refs: set[str] = {bid}
        refs.update(_evidence_observation_refs(index, _evidence_ids(data)))
        frontier.append(
            {
                "kind": "open_blocker",
                "blocker_id": bid,
                "reason": _text(data.get("reason")),
                "detail": _text(data.get("detail")),
                "need": _text(data.get("need")),
                "evidence_refs": sorted(refs),
                "occurred_at": _time(row.get("updated_at") or row.get("created_at")),
            }
        )

    frontier.sort(key=_canonical)
    return frontier


def _as_sources(value: Sources | Mapping[str, Any]) -> Sources:
    if isinstance(value, Sources):
        return value
    if isinstance(value, Mapping):
        return Sources(**{name: value.get(name) for name in SOURCE_FIELDS})
    raise TypeError("sources must be a Sources instance or mapping")


def build_projection(sources: Sources | Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    sources = _as_sources(sources)
    index = _observation_index(tuple(sources.observations or ()))
    views = _asset_views(
        tuple(sources.assets or ()),
        tuple(sources.coverages or ()),
        tuple(sources.findings or ()),
        index,
    )
    topology = [view["topology"] for view in views]
    topology.sort(key=lambda item: (item["kind"], item["value"], item["id"]))
    attempts = _build_attempts(views, tuple(sources.worker_attempts or ()), index)
    frontier = _build_frontier(views, attempts, sources, index)
    return {"topology": topology, "attempts": attempts, "frontier": frontier}


def load_sources(conn, project_id: str) -> Sources:
    rows = conn.execute(
        "SELECT id, kind, state, data, revision, created_at, updated_at "
        "FROM pentest_records WHERE project_id = %s ORDER BY created_at, id",
        (project_id,),
    ).fetchall()
    grouped: dict[str, list[Any]] = defaultdict(list)
    for row in rows:
        grouped[str(row.get("kind") or "")].append(row)

    contract = conn.execute(
        "SELECT * FROM foundation_contracts WHERE project_id = %s ORDER BY version DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    items: list[Any] = []
    judgments: list[Any] = []
    if contract is not None:
        version = contract["version"]
        items = conn.execute(
            "SELECT * FROM foundation_items WHERE project_id = %s AND contract_version = %s "
            "ORDER BY item_key",
            (project_id, version),
        ).fetchall()
        judgments = conn.execute(
            "SELECT item_key, contract_version, result, refs, gaps, watermark, evaluated_at "
            "FROM foundation_judgments WHERE project_id = %s AND contract_version = %s "
            "ORDER BY item_key",
            (project_id, version),
        ).fetchall()

    observations = conn.execute(
        "SELECT id, kind, source_kind, source_ref, item_key, contract_version, payload, "
        "observed_at, digest, artifact_ref FROM foundation_observations "
        "WHERE project_id = %s ORDER BY id",
        (project_id,),
    ).fetchall()
    worker_attempts = conn.execute(
        "SELECT id, project_id, worker_id, slot, question, method, result, conclusion, "
        "evidence_refs, state_refs, dedupe_key, occurred_at, created_at "
        "FROM worker_attempts WHERE project_id = %s ORDER BY occurred_at, id",
        (project_id,),
    ).fetchall()

    return Sources(
        assets=tuple(grouped.get("asset", ())),
        coverages=tuple(grouped.get("coverage", ())),
        findings=tuple(grouped.get("finding", ())),
        blockers=tuple(grouped.get("blocked", ())),
        worker_attempts=tuple(worker_attempts),
        observations=tuple(observations),
        contract=contract,
        items=tuple(items),
        judgments=tuple(judgments),
    )


def _state_from_row(project_id: str, row: Mapping[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return {
            "project_id": project_id,
            "revision": 0,
            "topology": [],
            "attempts": [],
            "frontier": [],
        }
    return {
        "project_id": project_id,
        "revision": int(row.get("revision") or 0),
        "topology": list(row.get("topology") or []),
        "attempts": list(row.get("attempts") or []),
        "frontier": list(row.get("frontier") or []),
    }


def get_state(conn, project_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT revision, topology, attempts, frontier FROM project_state WHERE project_id = %s",
        (project_id,),
    ).fetchone()
    return _state_from_row(project_id, row)


def refresh_state(conn, project_id: str) -> dict[str, Any]:
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext('project_state'), hashtext(%s))",
        (str(project_id),),
    )
    exists = conn.execute("SELECT 1 FROM projects WHERE id = %s", (project_id,)).fetchone()
    if exists is None:
        raise KeyError(project_id)

    current = conn.execute(
        "SELECT revision, topology, attempts, frontier FROM project_state WHERE project_id = %s",
        (project_id,),
    ).fetchone()
    payload = build_projection(load_sources(conn, project_id))
    if current is not None:
        unchanged = all(
            _canonical(payload[name]) == _canonical(list(current.get(name) or []))
            for name in ("topology", "attempts", "frontier")
        )
        if unchanged:
            return _state_from_row(project_id, current)

    revision = (int(current["revision"]) if current is not None else 0) + 1
    topology = payload["topology"]
    attempts = payload["attempts"]
    frontier = payload["frontier"]
    conn.execute(
        "INSERT INTO project_state (project_id, revision, topology, attempts, frontier, computed_at) "
        "VALUES (%s, %s, %s, %s, %s, now()) "
        "ON CONFLICT (project_id) DO UPDATE SET revision = EXCLUDED.revision, "
        "topology = EXCLUDED.topology, attempts = EXCLUDED.attempts, "
        "frontier = EXCLUDED.frontier, computed_at = EXCLUDED.computed_at",
        (
            project_id,
            revision,
            Jsonb(topology),
            Jsonb(attempts),
            Jsonb(frontier),
        ),
    )
    conn.execute(
        "INSERT INTO project_state_history (project_id, revision, topology, attempts, frontier, computed_at) "
        "VALUES (%s, %s, %s, %s, %s, now())",
        (
            project_id,
            revision,
            Jsonb(topology),
            Jsonb(attempts),
            Jsonb(frontier),
        ),
    )
    return {
        "project_id": project_id,
        "revision": revision,
        "topology": topology,
        "attempts": attempts,
        "frontier": frontier,
    }


def _strict_refs(values: Any, name: str) -> list[str]:
    if isinstance(values, (str, bytes, bytearray)):
        values = [values]
    if values is None or not isinstance(values, Iterable):
        raise ValueError(f"{name} must be a non-empty sequence of references")
    normalized = _refs(values)
    if not normalized:
        raise ValueError(f"{name} must not be empty")
    return normalized


def record_attempt(
    conn,
    project_id: str,
    worker_id: int,
    slot: int,
    *,
    question: str,
    method: str,
    result: str,
    conclusion: str,
    evidence_refs: Any,
    state_refs: Any = (),
    dedupe_key: str,
) -> int | None:
    for name, value in (
        ("question", question),
        ("method", method),
        ("result", result),
        ("dedupe_key", dedupe_key),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")
    if conclusion not in CONCLUSIONS:
        raise ValueError(f"conclusion must be one of {CONCLUSIONS}")
    evidence = _strict_refs(evidence_refs, "evidence_refs")
    states = _strict_refs(state_refs, "state_refs") if state_refs else []

    worker = conn.execute(
        "SELECT id, slot FROM worker_runs WHERE id = %s AND project_id = %s",
        (worker_id, project_id),
    ).fetchone()
    if worker is None:
        raise ValueError("worker_run does not belong to project")
    if int(worker["slot"]) != int(slot):
        raise ValueError("worker slot does not match worker_run")

    inserted = conn.execute(
        "INSERT INTO worker_attempts (project_id, worker_id, slot, question, method, result, "
        "conclusion, evidence_refs, state_refs, dedupe_key) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (project_id, dedupe_key) DO NOTHING RETURNING id",
        (
            project_id,
            worker_id,
            slot,
            question,
            method,
            result,
            conclusion,
            Jsonb(evidence),
            Jsonb(states),
            dedupe_key,
        ),
    ).fetchone()
    return int(inserted["id"]) if inserted is not None else None
