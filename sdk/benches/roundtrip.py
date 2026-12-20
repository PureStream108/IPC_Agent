"""Run in a disposable migrated test DB, with the installed release wheel."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import time

from ipc_sdk import Client, ModelConfig


def report(name, samples):
    samples.sort()
    print(f"Python {name} p50={samples[50]} ns p95={samples[95]} ns", flush=True)


async def main():
    samples, reads = [], []
    async with Client(ModelConfig("mock"), os.environ["IPC_SDK_TEST_URL"]) as client:
        session = await client.create_session()
        expected = []
        for n in range(50):
            text = f"Meeting {n}: " + "纪要 notes " * 16
            await session.send(text)
            expected.extend({"role": role, "content": text} for role in ("user", "assistant"))
        for i in range(111):
            start = time.perf_counter_ns()
            raw = json.dumps(expected, ensure_ascii=False, separators=(",", ":")).encode()
            parsed = json.loads(raw)
            elapsed = time.perf_counter_ns() - start
            assert parsed == expected
            start = time.perf_counter_ns()
            rows = await session.history(after=0, limit=50)
            duration = time.perf_counter_ns() - start
            assert [vars(m) for m in rows] == expected
            if i >= 10:
                samples.append(elapsed)
                reads.append(duration)
    report("json", samples)
    report("read via SDK", reads)
    subprocess.run(
        ["cargo", "run", "--locked", "--release", "--quiet", "--example", "bench-text"],
        cwd=Path(__file__).resolve().parents[1], env={**os.environ, "IPC_BENCH_ID": session.id}, check=True,
    )


if __name__ == "__main__":
    asyncio.run(main())
