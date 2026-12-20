"""Compare one deterministic operation including Python's native call boundary."""

import json
import statistics
import time
import tracemalloc

from ipc_sdk import estimate_text_tokens


def reference(text):
    def is_cjk(c):
        n = ord(c)
        return (0x3000 <= n <= 0x9FFF or 0xAC00 <= n <= 0xD7AF
                or 0xF900 <= n <= 0xFAFF or 0xFF00 <= n <= 0xFFEF)
    count = sum(is_cjk(c) for c in text)
    return int(count / 2.2 + (len(text) - count) / 3.8) + 1 if text else 0


def measure(fn, text):
    for _ in range(10):
        fn(text)
    samples = []
    for _ in range(101):
        start = time.perf_counter_ns()
        fn(text)
        samples.append(time.perf_counter_ns() - start)
    tracemalloc.start()
    fn(text)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return dict(p50_ns=statistics.median(samples), p95_ns=sorted(samples)[95], python_heap_peak=peak)


for size in (32, 4096, 65536):
    text = ("Meeting notes 会议纪要\n" * size)[:size]
    assert reference(text) == estimate_text_tokens(text)
    print(json.dumps({"chars": size, "python": measure(reference, text), "rust": measure(estimate_text_tokens, text)}))
