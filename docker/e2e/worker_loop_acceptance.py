#!/usr/bin/env python3
"""Black-box acceptance run for the cooperative worker loop on the Docker E2E stack.

It uses only the public HTTP API: create a pentest project, start it, then observe
the workers view until the controlled four-phase cycle, one sparse stall brief and
one 60 percent Diamond compaction have completed. The bundled E2E app supplies
deterministic member actions, advisor responses and summary output. Time values
reported here are measured from HTTP responses and persisted event timestamps.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_time(value) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _seconds(start, end) -> float | None:
    a, b = _parse_time(start), _parse_time(end)
    if a is None or b is None:
        return None
    return round((b - a).total_seconds(), 4)


def _payload(event: dict) -> dict:
    value = event.get("payload") or {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = {"raw": value}
    return value if isinstance(value, dict) else {"value": value}


def _ms_stats(values: list[float]) -> dict:
    if not values:
        return {"count": 0}
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]
    return {
        "count": len(values),
        "min": round(ordered[0], 2),
        "mean": round(statistics.fmean(ordered), 2),
        "p95": round(p95, 2),
        "max": round(ordered[-1], 2),
    }


class Api:
    def __init__(self, base_url: str, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def call(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + path, data=data, method=method,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:1200].decode("utf-8", "replace")
            raise RuntimeError(f"{method} {path} returned HTTP {exc.code}: {detail}") from exc
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return (json.loads(raw) if raw else None), elapsed_ms


def _view_path(project_id: str) -> str:
    return (f"/projects/{project_id}/workers?event_limit=500&request_limit=100"
            "&compaction_limit=100")


def _terminal(view: dict) -> bool:
    """The controlled fixture is finished once all workers wait and evidence exists."""
    workers = view.get("workers") or []
    if len(workers) < 3:
        return False
    if any(worker.get("display_state") != "waiting_external" or worker.get("turn_active") is not False
           or worker.get("unread_briefs") != 0 for worker in workers):
        return False
    advisor = view.get("advisor") or {}
    if (advisor.get("by_status") or {}).get("delivered", 0) < 2:
        return False
    diamond = view.get("diamond") or {}
    return (diamond.get("compaction") or {}).get("successes", 0) >= 1


def _phase_story(events: list[dict]) -> dict:
    by_slot = defaultdict(list)
    for event in events:
        if event.get("kind") != "phase_transition":
            continue
        payload = _payload(event)
        by_slot[int(event.get("slot"))].append({
            "id": event.get("id"),
            "from": payload.get("from"),
            "to": payload.get("to"),
            "at": event.get("created_at"),
            "revision": payload.get("revision"),
        })
    result = {}
    for slot in sorted(by_slot):
        entries = sorted(by_slot[slot], key=lambda item: item["id"])
        sequence = ["EXPLORER"]
        for entry in entries:
            if entry["to"] != sequence[-1]:
                sequence.append(entry["to"])
        distinct = []
        for phase in sequence:
            if phase not in distinct:
                distinct.append(phase)
        result[str(slot)] = {
            "transitions": entries,
            "distinct_phases_in_order": distinct,
            "transition_count": len(entries),
        }
    return result


def run(args) -> dict:
    api = Api(args.base_url, timeout=args.http_timeout)
    title = args.title or f"worker-loop acceptance {datetime.now(timezone.utc):%Y%m%dT%H%M%SZ} {uuid.uuid4().hex[:6]}"
    run_started = _now_iso()
    t0 = time.perf_counter()
    project, create_ms = api.call("POST", "/projects", {
        "title": title,
        "origin": "Docker E2E controlled fixture",
        "goal": ("Exercise the cooperative worker loop through four phases, one sparse "
                 "stall advice and one read-only Diamond summary. Record actual timings."),
        "category": "pentest",
    })
    project_id = (project.get("project") or project)["id"]
    before_view, before_view_ms = api.call("GET", _view_path(project_id))
    start_wall = _now_iso()
    start_response, start_ms = api.call("POST", f"/projects/{project_id}/start", {})
    deadline = time.monotonic() + args.timeout
    latencies: list[float] = []
    events_by_id: dict[int, dict] = {}
    ratio_samples: list[dict] = []
    display_states_seen: list[str] = []
    timed_out = False
    polls = 0
    last_view: dict = {}
    previous_ratio_signature = None
    while True:
        view, latency = api.call("GET", _view_path(project_id))
        last_view = view
        polls += 1
        latencies.append(latency)
        for event in view.get("events") or []:
            events_by_id[int(event["id"])] = event
        for worker in view.get("workers") or []:
            state = worker.get("display_state")
            if state and (not display_states_seen or display_states_seen[-1] != state):
                display_states_seen.append(state)
        diamond = view.get("diamond") or {}
        context = diamond.get("context") or {}
        if context.get("available"):
            signature = (
                round(float(context.get("ratio") or 0.0), 4),
                bool(context.get("should_compact")),
                (diamond.get("compaction") or {}).get("successes", 0),
            )
            if signature != previous_ratio_signature:
                ratio_samples.append({
                    "observed_at": _now_iso(),
                    "estimated_tokens": context.get("estimated_tokens"),
                    "checkpoint_tokens": context.get("checkpoint_tokens"),
                    "delta_tokens": context.get("delta_tokens"),
                    "fixed_overhead_tokens": context.get("fixed_overhead_tokens"),
                    "context_window_tokens": context.get("context_window_tokens"),
                    "threshold_tokens": context.get("threshold_tokens"),
                    "ratio": context.get("ratio"),
                    "should_compact": context.get("should_compact"),
                    "compaction_successes": (diamond.get("compaction") or {}).get("successes", 0),
                })
                previous_ratio_signature = signature
        if _terminal(view):
            break
        if time.monotonic() >= deadline:
            timed_out = True
            break
        time.sleep(args.interval)
    elapsed_wall = time.perf_counter() - t0
    final = last_view
    events = sorted(events_by_id.values(), key=lambda event: event["id"])
    workers = final.get("workers") or []
    bootstrap = final.get("bootstrap") or {}
    advisor = final.get("advisor") or {}
    diamond = final.get("diamond") or {}
    metrics = final.get("metrics") or {}
    context = diamond.get("context") or {}
    compactions = diamond.get("recent_compactions") or []
    first_compaction = compactions[0] if compactions else {}
    phase_story = _phase_story(events)
    all_four = {"EXPLORER", "PLAN", "EXECUTE", "RESEARCH"}

    def when_slot_reached(phase: str) -> list[str]:
        found = []
        for slot in ("0", "1", "2"):
            entries = (phase_story.get(slot) or {}).get("transitions") or []
            match = next((entry for entry in entries if entry.get("to") == phase), None)
            if match:
                found.append(match.get("at"))
        return found

    reached_research = when_slot_reached("RESEARCH")
    all_workers_reached_research_at = max(reached_research) if len(reached_research) == 3 else None
    transitions_without_review = [
        key for key, value in phase_story.items() if value["transition_count"] > 4
    ]
    brief_sources: dict[str, int] = defaultdict(int)
    for event in events:
        if event.get("kind") == "brief_delivered":
            brief_sources[str(_payload(event).get("source"))] += 1
    brief_sources = dict(brief_sources)
    request_rows = advisor.get("recent_requests") or []
    stall_request = next((item for item in request_rows if item.get("reason") == "stall"), {})
    stall_event = next((event for event in events if event.get("kind") == "stall_episode"), None)
    stall_delivered = stall_request.get("delivered_at")
    turns_by_slot = {str(worker.get("slot")): worker.get("turns_total") for worker in workers}
    completed_turn_count = sum(int(value or 0) for value in turns_by_slot.values())
    context_window = context.get("context_window_tokens")
    recorded_trigger_tokens = first_compaction.get("context_tokens")
    recorded_trigger_ratio = (
        round(float(recorded_trigger_tokens) / float(context_window), 6)
        if recorded_trigger_tokens is not None and context_window else None
    )
    before_compaction_samples = [
        sample for sample in ratio_samples if sample.get("compaction_successes", 0) == 0
    ]
    compaction_start_sample = next(
        (sample for sample in reversed(before_compaction_samples) if sample.get("should_compact")),
        None,
    )

    assertions: list[dict] = []

    def check(name: str, passed: bool, detail=None):
        assertions.append({"name": name, "passed": bool(passed), "detail": detail})

    check("workers view exists before bootstrap", before_view.get("initialized") is False,
          {"initialized": before_view.get("initialized")})
    check("bootstrap completed with three slots", bootstrap.get("status") == "complete"
          and bootstrap.get("capacity") == 3
          and bootstrap.get("started_slots") == [0, 1, 2]
          and bootstrap.get("shortfall") == []
          and bootstrap.get("adopted") is False,
          {key: bootstrap.get(key) for key in ("status", "capacity", "started_slots", "shortfall",
                                                "fallback", "adopted", "request_id")})
    check("bootstrap is a live advisor response rather than fallback",
          bootstrap.get("fallback") is False and brief_sources.get("bootstrap_advisor") == 3,
          brief_sources)
    check("three workers finished in waiting_external", len(workers) == 3 and all(
          worker.get("status") == "waiting" and worker.get("display_state") == "waiting_external"
          and worker.get("turn_active") is False and worker.get("unread_briefs") == 0
          for worker in workers),
          [{key: worker.get(key) for key in ("slot", "status", "display_state", "turn_active",
                                              "unread_briefs")} for worker in workers])
    check("every worker traversed all four phases in order", all(
          all_four.issubset(set((phase_story.get(str(slot)) or {}).get("distinct_phases_in_order", [])))
          and (phase_story.get(str(slot)) or {}).get("transition_count", 0) == 4
          for slot in (0, 1, 2)) and not transitions_without_review,
          {slot: value["distinct_phases_in_order"] for slot, value in phase_story.items()})
    check("each worker completed at least six turns", len(workers) == 3 and all(
          int(worker.get("turns_total") or 0) >= 6 for worker in workers)
          and completed_turn_count == metrics.get("completed_worker_turns"),
          {"turns_by_slot": turns_by_slot, "metric": metrics.get("completed_worker_turns")})
    check("only one bootstrap and one stall advisor request were made",
          advisor.get("total") == 2
          and advisor.get("by_reason") == {"bootstrap": 1, "stall": 1}
          and advisor.get("by_status", {}).get("delivered") == 2
          and all(advisor.get("by_status", {}).get(key, 0) == 0
                  for key in ("pending", "running", "failed", "abandoned"))
          and advisor.get("attempts") == 2,
          {"total": advisor.get("total"), "by_reason": advisor.get("by_reason"),
           "by_status": advisor.get("by_status"), "attempts": advisor.get("attempts")})
    check("stall advice was delivered to the stalled worker slot",
          stall_request.get("status") == "delivered"
          and stall_request.get("worker_slot") == 0
          and stall_request.get("episode") == 1
          and brief_sources.get("stall_advisor") == 1,
          {"worker_slot": stall_request.get("worker_slot"), "episode": stall_request.get("episode"),
           "status": stall_request.get("status"), "advice_sources": brief_sources})
    check("all four briefs were accepted once",
          advisor.get("inbox_decisions", {}).get("accepted") == 4
          and advisor.get("inbox_decisions", {}).get("pending", 0) == 0,
          advisor.get("inbox_decisions"))
    check("the retired central planner never ran",
          metrics.get("planner_calls") == {"startup": 0, "stall": 0, "other": 0, "total": 0}
          and metrics.get("planner_calls_per_thousand_worker_turns") == 0.0,
          metrics.get("planner_calls"))
    check("exactly one read-only Diamond compaction succeeded",
          diamond.get("initialized") is True
          and (diamond.get("compaction") or {}).get("attempts") == 1
          and (diamond.get("compaction") or {}).get("successes") == 1
          and (diamond.get("compaction") or {}).get("failures") == 0
          and diamond.get("checkpoint_count") == 1
          and first_compaction.get("committed_watermark") is not None,
          {"compaction": diamond.get("compaction"), "checkpoint_count": diamond.get("checkpoint_count"),
           "recent_compactions": compactions})
    # The tick that crosses 60 percent normally performs the compaction before
    # the next HTTP poll, so the persisted compaction record (context_tokens)
    # is also first-class evidence; a polled should_compact sample is optional.
    trigger_from_record = (
        recorded_trigger_tokens is not None and recorded_trigger_ratio is not None
        and float(recorded_trigger_tokens) >= float(context.get("threshold_tokens") or 0)
        and recorded_trigger_ratio >= 0.6
    )
    trigger_from_poll = (
        compaction_start_sample is not None
        and compaction_start_sample.get("should_compact") is True
        and (compaction_start_sample.get("ratio") or 0) >= 0.6
    )
    check("compaction crossed the 60 percent threshold and then reduced context",
          (trigger_from_record or trigger_from_poll)
          and context.get("available") is True
          and context.get("trigger_ratio") == 0.6
          and context.get("threshold_tokens") == round(float(context_window or 0) * 0.6, 4)
          and context.get("should_compact") is False,
          {"polled_pre_sample": compaction_start_sample,
           "recorded_trigger_tokens": recorded_trigger_tokens,
           "recorded_trigger_ratio": recorded_trigger_ratio,
           "post_ratio": context.get("ratio"), "context_window": context_window,
           "threshold": context.get("threshold_tokens")})
    check("compaction watermark is the committed checkpoint watermark",
          first_compaction.get("committed_watermark") == diamond.get("checkpoint_watermark"),
          {"committed": first_compaction.get("committed_watermark"),
           "checkpoint_watermark": diamond.get("checkpoint_watermark"),
           "last_journal_id": diamond.get("last_journal_id")})
    if args.expected_context_window:
        check("E2E context window matches the configured fixture window",
              context_window == args.expected_context_window,
              {"observed": context_window, "expected": args.expected_context_window})

    ok = all(item["passed"] for item in assertions) and not timed_out
    return {
        "schema_version": 1,
        "started_at": run_started,
        "project_id": project_id,
        "title": title,
        "base_url": args.base_url,
        "passed": ok,
        "timed_out": timed_out,
        "assertions": assertions,
        "timings": {
            "wall_clock_to_final_observation_seconds": round(elapsed_wall, 3),
            "create_project_response_ms": round(create_ms, 2),
            "workers_view_before_start_response_ms": round(before_view_ms, 2),
            "start_response_ms": round(start_ms, 2),
            "workers_view_poll_ms": _ms_stats(latencies),
            "bootstrap_request_to_complete_seconds": _seconds(
                (next((event.get("created_at") for event in events if event.get("kind") == "bootstrap_created"), None)),
                bootstrap.get("updated_at")),
            "bootstrap_created_at": next((event.get("created_at") for event in events
                                           if event.get("kind") == "bootstrap_created"), None),
            "first_worker_turn_started_at": next((event.get("created_at") for event in events
                                                   if event.get("kind") == "turn_started"), None),
            "first_phase_transition_at": next((entry.get("at") for value in phase_story.values()
                                                for entry in value.get("transitions", [])), None),
            "all_workers_reached_research_at": all_workers_reached_research_at,
            "all_workers_reached_research_after_start_seconds": _seconds(
                start_wall, all_workers_reached_research_at),
            "stall_episode_at": stall_event.get("created_at") if stall_event else None,
            "stall_advice_delivered_at": stall_delivered,
            "stall_to_advice_event_seconds": _seconds(
                stall_event.get("created_at") if stall_event else None, stall_delivered),
            "stall_to_advice_metric_seconds": {
                "average": advisor.get("average_stall_wait_seconds"),
                "maximum": advisor.get("maximum_stall_wait_seconds"),
            },
            "compaction_created_at": first_compaction.get("created_at"),
            "compaction_recorded_elapsed_ms": first_compaction.get("elapsed_ms"),
            "compaction_recorded_context_tokens": recorded_trigger_tokens,
            "compaction_recorded_trigger_ratio": recorded_trigger_ratio,
            "compaction_after_start_seconds": _seconds(start_wall, first_compaction.get("created_at")),
        },
        "timeline": {
            "phases": phase_story,
            "ratio_samples": ratio_samples,
            "display_states_observed": display_states_seen,
            "event_counts_by_kind": final.get("event_counts_by_kind"),
        },
        "final": {
            "bootstrap": {key: bootstrap.get(key) for key in (
                "status", "capacity", "started_slots", "shortfall", "fallback", "adopted",
                "request_id", "created_at", "updated_at")},
            "workers": [{key: worker.get(key) for key in (
                "slot", "member", "worker_id", "generation", "phase", "phase_revision", "revision",
                "status", "display_state", "turn_active", "turns_total", "idle_turns",
                "consecutive_stall_episodes", "last_advisor_at", "next_advisor_eligible_at",
                "initial_brief_consumed_at", "unread_briefs", "focus_question", "next_action",
                "blockers", "waiting_reason")} for worker in workers],
            "advisor": {key: advisor.get(key) for key in (
                "total", "by_reason", "by_status", "attempts", "average_stall_wait_seconds",
                "maximum_stall_wait_seconds", "delivered_by_reason", "inbox_decisions")},
            "advisor_requests": request_rows,
            "diamond": {key: diamond.get(key) for key in (
                "initialized", "revision", "checkpoint_watermark", "last_journal_id",
                "context_window_tokens", "journal_total", "pending_journal_count",
                "checkpoint_count", "context", "compaction", "recent_compactions")},
            "metrics": metrics,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.environ.get("IPC_E2E_BASE_URL", "http://127.0.0.1:18000"))
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--http-timeout", type=float, default=30.0)
    parser.add_argument("--interval", type=float, default=0.2)
    parser.add_argument("--expected-context-window", type=int, default=0)
    parser.add_argument("--title", default="")
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--no-strict", action="store_true", help="report failures without a non-zero exit")
    args = parser.parse_args()
    report = run(args)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["passed"] or args.no_strict else 1


if __name__ == "__main__":
    sys.exit(main())
