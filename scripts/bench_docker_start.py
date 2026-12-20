#!/usr/bin/env python3
"""Measure Docker app startup readiness for an ipc-agent image.

Each run creates a fresh database and times `docker run` until GET /health
returns 200 (cold). Two warm starts follow on the same container/database:
the container is stopped first (not timed) and the clock runs from
`docker start` until GET /health returns 200.
Containers and databases are always removed. This is a local benchmark helper,
not a CI test.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from uuid import uuid4

import psycopg


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_healthy(port: int, timeout: float) -> bool:
    deadline = time.perf_counter() + timeout
    url = f"http://127.0.0.1:{port}/health"
    while time.perf_counter() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=0.5) as response:
                if response.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.02)
    return False


def _docker(*args: str, timeout: float = 120.0) -> None:
    subprocess.run(["docker", *args], check=True, capture_output=True, text=True, timeout=timeout)


def _admin_execute(dsn: str, sql: str) -> None:
    with psycopg.connect(dsn, autocommit=True, connect_timeout=10) as connection:
        connection.execute(sql)


def _one_run(admin_dsn: str, container_dsn: str, image: str, network: str, port: int,
             label: str, index: int, warm_restarts: int, timeout: float) -> dict:
    name = f"ipc-bench-{label}-{uuid4().hex[:8]}"
    database = f"ipc_bench_{label}_{index}_{uuid4().hex[:6]}"
    _admin_execute(admin_dsn, f'CREATE DATABASE "{database}"')
    dsn = container_dsn.format(database=database)
    try:
        started = time.perf_counter()
        _docker(
            "run", "-d", "--name", name, "--network", network,
            "-e", f"IPC_DATABASE_URL={dsn}",
            "-e", "IPC_ARTIFACT_ROOT=/app/data/artifacts",
            "-v", "/var/run/docker.sock:/var/run/docker.sock",
            "-p", f"127.0.0.1:{port}:8000", image,
        )
        if not _wait_healthy(port, timeout):
            logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
            raise RuntimeError(f"container did not become healthy\n{logs.stdout[-2000:]}\n{logs.stderr[-2000:]}")
        cold = time.perf_counter() - started

        warm = []
        for _ in range(warm_restarts):
            _docker("stop", "-t", "10", name, timeout=timeout)
            restart_started = time.perf_counter()
            _docker("start", name, timeout=timeout)
            if not _wait_healthy(port, timeout):
                raise RuntimeError("container did not become healthy after start")
            warm.append(time.perf_counter() - restart_started)
        return {"cold": cold, "warm": warm}
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True)
        _admin_execute(admin_dsn, f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="ipc-agent:latest")
    parser.add_argument("--label", default="candidate")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--warm-restarts", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--network", default="ipc_agent_default")
    parser.add_argument("--port", type=int, default=0, help="0 picks a free host port")
    parser.add_argument("--admin-dsn", default=os.environ.get("IPC_BENCH_ADMIN_DSN", "postgresql://ipc:ipc@127.0.0.1:15432/postgres"))
    parser.add_argument("--container-dsn", default=os.environ.get("IPC_BENCH_CONTAINER_DSN", "postgresql://ipc:ipc@ipc-postgres:5432/{database}"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    port = args.port or _free_port()
    cold: list[float] = []
    warm: list[float] = []
    for index in range(args.runs):
        result = _one_run(args.admin_dsn, args.container_dsn, args.image, args.network,
                          port, args.label, index, args.warm_restarts, args.timeout)
        cold.append(result["cold"])
        warm.extend(result["warm"])
        print(f"run {index + 1}/{args.runs}: cold={result['cold']:.3f}s warm=" +
              ",".join(f"{value:.3f}s" for value in result["warm"]), flush=True)

    def _stats(values: list[float]) -> dict:
        ordered = sorted(values)
        return {
            "median": round(statistics.median(values), 4),
            "mean": round(statistics.fmean(values), 4),
            "min": round(min(values), 4),
            "max": round(max(values), 4),
            "p90": round(ordered[max(0, int(len(ordered) * 0.9) - 1)], 4),
        }

    report = {
        "label": args.label,
        "image": args.image,
        "runs": args.runs,
        "warm_restarts_per_run": args.warm_restarts,
        "warm_metric": "docker stop (not timed) then docker start -> /health 200",
        "cold_seconds": [round(value, 4) for value in cold],
        "warm_seconds": [round(value, 4) for value in warm],
        "cold": _stats(cold),
        "warm": _stats(warm),
    }
    print(json.dumps(report, indent=2))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
