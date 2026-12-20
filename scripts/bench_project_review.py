"""Isolated HTTP fixture; only start against the disposable review Docker database."""

import argparse
import contextvars
import json
import math
import os
import statistics
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.request import urlopen

from fastapi import FastAPI

from backend.api.graph import router
from backend.projects.store import create_project
from backend.persistence.database import Database, DatabaseConnection

app = FastAPI()
app.include_router(router)
queries = contextvars.ContextVar("queries")


@app.on_event("startup")
def setup():
    if os.environ.get("IPC_REVIEW_BENCH") != "1":
        raise RuntimeError("requires explicit disposable benchmark database")
    db = Database()
    app.state.ipc = SimpleNamespace(db=db)
    with db.connect() as c:
        for size in (10, 10000):
            title = f"review-benchmark-{size}"
            if c.execute("SELECT id FROM projects WHERE title=%s", (title,)).fetchone():
                continue
            pid = create_project(c, title, "fixture", "fixture", "misc")
            c.execute(
                "INSERT INTO foundation_observations (project_id,contract_version,kind,source_kind,source_ref,payload,observed_at,dedupe_key) "
                "SELECT %s,1,'evidence_recorded','tool','bench-'||n,'{}'::jsonb,TIMESTAMPTZ '2026-01-01 00:00Z','bench-'||n FROM generate_series(1,%s) n",
                (pid, size),
            )
            c.execute(
                "UPDATE projects SET status='solved', verdict='supported' WHERE id=%s", (pid,)
            )
    original = DatabaseConnection.execute

    def counted(self, *args, **kwargs):
        counter = queries.get(None)
        if counter is None:
            return original(self, *args, **kwargs)
        start = time.perf_counter()
        try:
            return original(self, *args, **kwargs)
        finally:
            counter[0] += 1
            counter[1] += (time.perf_counter() - start) * 1000

    DatabaseConnection.execute = counted


@app.middleware("http")
async def count(request, call_next):
    counter = [0, 0.0]
    start = time.perf_counter()
    token = queries.set(counter)
    try:
        response = await call_next(request)
        response.headers["X-Bench-Queries"] = str(counter[0])
        response.headers["X-Bench-Sql-Ms"] = f"{counter[1]:.3f}"
        response.headers["X-Bench-App-Ms"] = f"{(time.perf_counter()-start)*1000:.3f}"
        return response
    finally:
        queries.reset(token)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--new", action="store_true")
    args = parser.parse_args()
    results = {}
    for pid in ("proj_001", "proj_002"):
        for route in ["replay", "export?format=yaml", "export?format=timeline"] + (
            ["review", "review/export?format=yaml", "review/export?format=timeline"]
            if args.new
            else []
        ):
            url = "http://127.0.0.1:18091/projects/" + pid + "/" + route
            samples = []
            for index in range(32):
                start = time.perf_counter()
                with urlopen(url, timeout=120) as r:
                    size = len(r.read())
                    sql = int(r.headers["X-Bench-Queries"])
                if index >= 2:
                    samples.append(
                        dict(
                            ms=round((time.perf_counter() - start) * 1000, 3),
                            bytes=size,
                            sql=sql,
                        )
                    )
            times = sorted(s["ms"] for s in samples)
            results[pid + "/" + route] = dict(
                p50_ms=statistics.median(times),
                p95_ms=times[math.ceil(0.95 * len(times)) - 1],
                samples=samples,
            )
            print(pid, route, results[pid + "/" + route]["p95_ms"], flush=True)
    args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
