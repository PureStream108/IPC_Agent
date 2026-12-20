
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

GROUPS = {
    "agent-core": (
        "backend/agent/",
        "backend/members/base_member.py",
        "backend/members/execution/",
        "backend/core/orchestrator.py",
        "backend/core/orchestration/",
    ),
    "competition": ("backend/competition/",),
}
FLOOR = 80.0
BASELINE_PATH = Path("coverage-baseline.json")


def source_digest() -> str:
    digest = hashlib.sha256()
    for source in sorted(Path("backend").rglob("*.py")):
        digest.update(source.as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(source.read_bytes()).digest())
    return digest.hexdigest()


def main() -> int:
    path = Path("coverage.json")
    stamp = Path(".coverage.sources")
    if sys.argv[1:] == ["--begin"]:
        stamp.write_text(source_digest(), encoding="ascii")
        return 0
    if not path.exists():
        print("coverage.json is missing; run pytest --cov --cov-report=json", file=sys.stderr)
        return 2
    data = json.loads(path.read_text(encoding="utf-8"))
    files = data.get("files", {})
    normalized = {}
    for name, item in files.items():
        source = Path(name.replace("\\", "/")).resolve()
        try:
            normalized[source.relative_to(Path.cwd().resolve()).as_posix()] = item
        except ValueError:
            print(f"Coverage outside repository: {name}", file=sys.stderr)
            return 2
        if not source.is_file() or source.stat().st_mtime_ns > path.stat().st_mtime_ns:
            print(f"Coverage missing or outdated for {name}", file=sys.stderr)
            return 2
        lines = item.get("executed_lines", []) + item.get("missing_lines", [])
        if max(lines, default=0) > len(source.read_bytes().splitlines()):
            print(f"Coverage line outside current source: {name}", file=sys.stderr)
            return 2
    if stamp.exists() and (stamp.stat().st_mtime_ns > path.stat().st_mtime_ns
                           or stamp.read_text(encoding="ascii") != source_digest()):
        print("Coverage source snapshot is stale", file=sys.stderr)
        return 2
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8")) if BASELINE_PATH.exists() else {}
    failed = False
    for name, prefixes in GROUPS.items():
        selected = {
            file: report for file, report in normalized.items()
            if any(file.startswith(prefix) if prefix.endswith("/") else file == prefix for prefix in prefixes)
        }
        covered = sum(int(report.get("summary", {}).get("covered_lines", 0)) for report in selected.values())
        total = sum(int(report.get("summary", {}).get("num_statements", 0)) for report in selected.values())
        if not total:
            print(f"{name}: no matching statements", file=sys.stderr)
            failed = True
            continue
        percent = 100.0 * covered / total
        print(f"{name}: {percent:.2f}% ({covered}/{total})")
        baseline_percent = float((baseline.get(name) or {}).get("line_percent", 0))
        if baseline_percent and round(percent, 2) < baseline_percent:
            print(f"{name}: below saved baseline {baseline_percent:.2f}%", file=sys.stderr)
            failed = True
        if percent < FLOOR:
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
