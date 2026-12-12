"""Compare the two local review fixtures with balanced, interleaved HTTP requests."""

import argparse
import hashlib
import json
import math
from pathlib import Path
from statistics import median
from time import perf_counter
from urllib.request import urlopen


def sample(port):
    start = perf_counter()
    with urlopen(
        f"http://127.0.0.1:{port}/projects/proj_001/export?format=timeline", timeout=10
    ) as response:
        body = response.read()
        ms = (perf_counter() - start) * 1000
        headers = response.headers
    return dict(
        ms=round(ms, 3),
        app_ms=float(headers["X-Bench-App-Ms"]),
        sql_ms=float(headers["X-Bench-Sql-Ms"]),
        sql=int(headers["X-Bench-Queries"]),
        bytes=len(body),
        sha256=hashlib.sha256(body).hexdigest(),
    )


def summarize(rows):
    def percentile(key):
        values = sorted(r[key] for r in rows)
        return dict(
            p50=round(median(values), 3), p95=values[math.ceil(0.95 * len(values)) - 1]
        )

    return {k: percentile(k) for k in ("ms", "app_ms", "sql_ms")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--baseline", type=int, required=True)
    parser.add_argument("--candidate", type=int, required=True)
    parser.add_argument("--blocks", type=int, default=150)
    args = parser.parse_args()
    if args.blocks < 1 or args.baseline == args.candidate:
        parser.error("use two distinct local ports and at least one ABBA block")
    order = [("baseline", args.baseline), ("candidate", args.candidate)]
    rows = {"baseline": [], "candidate": []}
    for block in range(-10, args.blocks):
        for side, port in order + order[::-1]:
            result = sample(port)
            if block >= 0:
                rows[side].append(result)
    if len({r["sha256"] for arm in rows.values() for r in arm}) != 1:
        raise ValueError("fixture responses differ; invalid comparison")
    summary = {side: summarize(group) for side, group in rows.items()}
    delta = 100 * (
        summary["candidate"]["ms"]["p95"] / summary["baseline"]["ms"]["p95"] - 1
    )
    report = dict(
        endpoint="/projects/proj_001/export?format=timeline",
        warmup_per_arm=20,
        order="ABBA",
        samples_per_arm=args.blocks * 2,
        summary=summary,
        p95_delta_pct=round(delta, 3),
        pass_p95_gate=delta <= 10,
        samples=rows,
    )
    args.output.write_text(
        json.dumps(report, separators=(",", ":")) + "\n", encoding="utf-8"
    )
    print(json.dumps({k: v for k, v in report.items() if k != "samples"}, indent=2))
