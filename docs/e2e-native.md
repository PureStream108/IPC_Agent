# Native end-to-end acceptance (no Docker)

`scripts/e2e_native.py` reproduces the `docker-compose.e2e.yml` acceptance stack
with local processes, so the deterministic flow can be exercised on a machine
without a Docker engine:

| Compose service | Native replacement |
| --- | --- |
| `e2e-postgres` | a managed `pg_ctl` cluster **or** an external PostgreSQL server |
| `e2e-platform` | `docker/e2e/fake_platform.py` in an in-process thread on `127.0.0.1:18081` |
| `e2e-app` | uvicorn serving `docker/e2e/app.py` on `127.0.0.1:18000` |
| `e2e-runner` | optional Playwright UI pass (bundled Chromium or Microsoft Edge) |

The harness never edits `backend/`, `docker/e2e/app.py`, `docker/e2e/probe.py`
or `docker/e2e/config/`. The fixture config is loaded by pointing
`backend.core.config.CONFIG_DIR` at `docker/e2e/config` in the uvicorn
bootstrap (the same override the compose file achieves with a bind mount).

## Prerequisites

* Python with the project dependencies (`fastapi`, `uvicorn`, `psycopg`,
  `alembic`, `requests`, `pytest`). On this workstation:
  `C:/Users/Pure Stream/Desktop/Empty/_venv-ipc/Scripts/python.exe`.
* PostgreSQL 16 client/server binaries (`initdb`, `pg_ctl`, `pg_isready`) when
  the harness manages its own cluster. The extracted Windows bundle lives in
  `C:\temp\ipc-pg\pgsql\bin`.
* Git for Windows (`bash.exe`) for the fixture's local-sandbox `bash` action.
  `backend/sandbox/sandbox.py` searches the standard Git installation paths;
  without it the fixture stage cannot reproduce the sandbox command.
* Free local ports `18000` (app) and `18081` (fixture platform). The managed
  cluster defaults to port `15433`; an external server can use any port.
* No Docker engine is required or contacted.

## Quick start

### A. Existing PostgreSQL server (recommended on this workstation)

The Lead already runs PostgreSQL 16 on `127.0.0.1:15432` (user `postgres`,
trust auth, database `ipc_e2e`). The harness resets the database's `public`
schema and runs `alembic upgrade head` before every acceptance run. Because
that reset is destructive, external-database runs take a PostgreSQL advisory
lock first: a concurrent harness invocation waits for the lock (up to
`--db-lock-timeout`, 600s by default) instead of resetting the schema under
the running acceptance.

```bash
export PATH="/c/Users/Pure Stream/Desktop/Empty/_venv-ipc/Scripts:\$PATH"
export IPC_E2E_PG_BIN="C:/temp/ipc-pg/pgsql/bin"
export IPC_E2E_DATABASE_URL="postgresql://postgres@127.0.0.1:15432/ipc_e2e"
python scripts/e2e_native.py --playwright never
```

### B. Managed cluster (self-contained)

When `IPC_E2E_DATABASE_URL`/`--database-url` is not set, the harness
initialises `C:\temp\ipc-pg\data-e2e` (or `--pgdata`), starts it on
`127.0.0.1:15433` (or `--pg-port`/`IPC_E2E_PG_PORT`), creates a fresh
`ipc_e2e_<timestamp>_<suffix>` database, and drops the database plus stops the
cluster when done:

```bash
export IPC_E2E_PG_BIN="C:/temp/ipc-pg/pgsql/bin"
python scripts/e2e_native.py
```

## Acceptance entry point

`tests/test_e2e_native.py` is the repeatable pytest entry point. It skips
unless `IPC_E2E_PG_BIN` is set, then runs the harness as a subprocess and
requires exit code 0:

```bash
export IPC_E2E_PG_BIN="C:/temp/ipc-pg/pgsql/bin"
export IPC_E2E_DATABASE_URL="postgresql://postgres@127.0.0.1:15432/ipc_e2e"
python -m pytest tests/test_e2e_native.py -q
```

## What is asserted

The harness prints `PASS native end-to-end acceptance` and writes
`report.json` only when every stage succeeds.

**Stage 1 - probe flow** (mirrors `docker/e2e/probe.py` on native ports):

1. `POST /api/ops/workflows` creates the `http_json` workflow.
2. `POST /api/ops/workflows/{id}/confirm` with the confirmation phrase.
3. `POST /api/workflows/{id}/preflight` discovers 1 challenge and reports
   submission support.
4. `POST /api/workflows/{id}/start` returns the run and a Member seat.
5. `POST /api/challenges/{id}/candidates` submits
   `flag{e2e-deterministic}` (HTTP 202).
6. The challenge reaches `solved`; closeout events
   `assignment.started`, `submission.verdict`, `wp.completed`,
   `run.finished` are present; writeup job status is `done`; collaboration
   backlog is 0; every seat is released.
7. `GET /e2e/runs/{id}/evidence` is saved as `probe-evidence.json`.

**Stage 2 - scripted Member evidence** (the fixture's sandbox + MCP proof):

A second run is started without an external candidate; the scripted Member
solves it. The harness asserts the durable evidence contains:

* `e2e-sandbox-command-ok` from the Member's local-sandbox `bash` action,
* a `memory_catalog` MCP tool call,
* `bash` in the session transcript tool calls,
* session transcript events (`tool_call`/`tool_result`),
* the same closeout events, `wp` job done, drained backlog and released seats.

`GET /api/sessions/{session_id}/events` is read for every seat session and
saved as `fixture-sessions.json`.

## Optional Playwright UI pass

`scripts/playwright_e2e.py` is reused against the native stack. It is skipped
when no Playwright-capable interpreter or browser channel exists. The harness
auto-detects (in order):

* `IPC_E2E_PLAYWRIGHT_PYTHON` - explicit interpreter path,
* the harness interpreter, `py -3.13`, `python`, `python3` (first that can
  `import playwright.sync_api`),
* a bundled Chromium under `%LOCALAPPDATA%\ms-playwright`, otherwise the
  installed Microsoft Edge passed as an absolute executable path
  (`IPC_PLAYWRIGHT_EXECUTABLE`), so Playwright does not need
  `PROGRAMFILES(X86)` to resolve the `msedge` channel in a trimmed
  environment.

Minimal environment overrides added to `scripts/playwright_e2e.py` for native
runs (Docker defaults are unchanged):

| Variable | Default | Purpose |
| --- | --- | --- |
| `IPC_PLAYWRIGHT_CHANNEL` | empty (Chromium) | e.g. `msedge` for installed Edge |
| `IPC_E2E_PLATFORM_BASE` | `http://e2e-platform:8080` | fixture platform origin, e.g. `http://127.0.0.1:18081` |
| `IPC_PLAYWRIGHT_EXECUTABLE` | empty | explicit browser executable (pre-existing) |
| `IPC_E2E_BASE_URL` | `http://127.0.0.1:8000` | application URL (set by the harness) |
| `IPC_E2E_ARTIFACT_DIR` | `data/exports/e2e` | screenshots/traces/results (set by the harness) |

Playwright modes:

* `--playwright never` (default, `IPC_E2E_PLAYWRIGHT_MODE=never`): skip the UI
  pass so acceptance stays deterministic.
* `--playwright auto`: run when an interpreter and browser channel are
  available; a failure is reported as `WARN` in `report.json` but does not
  fail the acceptance (the UI pass is optional).
* `--playwright require`: a missing or failing UI pass fails the run.

## CLI and environment reference

| Option | Environment | Default |
| --- | --- | --- |
| `--pg-bin` | `IPC_E2E_PG_BIN` | `C:\temp\ipc-pg\pgsql\bin` |
| `--pgdata` | `IPC_E2E_PGDATA` | `C:\temp\ipc-pg\data-e2e` |
| `--pg-port` | `IPC_E2E_PG_PORT` | `15433` |
| `--database-url` | `IPC_E2E_DATABASE_URL` | empty -> managed cluster |
| `--app-port` | `IPC_E2E_APP_PORT` | `18000` |
| `--platform-port` | `IPC_E2E_PLATFORM_PORT` | `18081` |
| `--db-lock-timeout` | `IPC_E2E_DB_LOCK_TIMEOUT` | `600` seconds (external DB advisory lock) |
| `--artifact-root` | `IPC_E2E_ARTIFACT_ROOT` | `<temp>/ipc-e2e/<instance-id>` |
| `--startup-timeout` | - | `120` seconds |
| `--operation-timeout` | - | `120` seconds |
| `--probe-only` | - | run stage 1 only (debugging) |
| `--keep-database` | - | keep a managed database / skip the external schema reset |
| `--keep-cluster` | - | leave the managed cluster running |

## Artifacts and diagnostics

Every run creates a timestamped directory (printed at the end of the PASS
report) containing:

| File | Content |
| --- | --- |
| `report.json` | verdict, database/app/platform summary, stage timings, cleanup notes |
| `uvicorn.log` | full application log (startup, requests, tracebacks) |
| `probe-evidence.json` / `probe-run-snapshot.json` | stage 1 durable evidence and run snapshot |
| `fixture-evidence.json` / `fixture-run-snapshot.json` | stage 2 durable evidence and run snapshot |
| `fixture-sessions.json` | transcript event counts/kinds per seat session |
| `app-data/` | `IPC_ARTIFACT_ROOT` for the app (writeups, logs, competition exports) |
| `playwright/` | optional UI pass: `result.json`, screenshots, trace, `playwright.log` |

On failure the harness prints (stderr) the failure, the uvicorn log tail, the
fake platform request tail, and recent `member_task_failed`/`member_crash`
records from `app-data/logs/project_logs`, then exits non-zero with all child
processes (uvicorn, fake platform thread, managed PostgreSQL) cleaned up.

Common failures:

* `port ... already in use` - a previous stack is still running; stop it or
  pass `--app-port`/`--platform-port`.
* `PostgreSQL tool 'initdb' was not found` - set `IPC_E2E_PG_BIN` to the
  PostgreSQL bin directory, or use `IPC_E2E_DATABASE_URL`.
* `uvicorn did not become healthy` - inspect the printed `uvicorn.log` tail;
  the bootstrap patches `backend.core.config.CONFIG_DIR` to
  `docker/e2e/config`.
* `scripted Member failed before producing a verdict` - the printed project
  log record contains the backend exception; the fixture stage requires the
  Member runtime to start successfully.
* `another native e2e run is already using ...` - two acceptance runs share
  the same `IPC_E2E_DATABASE_URL`; wait for the first one or raise
  `--db-lock-timeout`. The lock prevents the schema reset from corrupting a
  concurrently running stack.

