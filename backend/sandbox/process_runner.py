from __future__ import annotations

RUNNER_FILENAME = "ipc-sandbox-runner.py"
RUNNER_CONTAINER_PATH = f"/opt/{RUNNER_FILENAME}"
RUN_DIR = "/tmp/.ipc-sandbox-run"
DEFAULT_JOB_TIMEOUT = 1800
ORPHAN_GRACE_SECONDS = 20.0
JANITOR_INTERVAL_SECONDS = 5.0

RUNNER_SOURCE = r'''#!/usr/bin/env python3
import base64
import ctypes
import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import traceback

JOBS_DIR = "/workspace/.ipc/jobs"
WORKSPACE = "/workspace"
RUN_DIR = "/tmp/.ipc-sandbox-run"
EXEC_DIR = RUN_DIR + "/execs"
OUT_DIR = WORKSPACE + "/.ipc/output"
RUNNER_COPY_PATH = RUN_DIR + "/runner.py"
ORPHAN_GRACE = 20.0
JANITOR_INTERVAL = 5.0
HZ = os.sysconf("SC_CLK_TCK")
CHILD_ENV_FLAG = "IPC_SANDBOX_TASK_CHILD"
_STOP = {"cancel": False, "signal": None}


def _set_subreaper():
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(36, 1, 0, 0, 0)
    except Exception:
        pass


def _proc_info(pid):
    try:
        raw = open("/proc/%d/stat" % pid, "rb").read()
        idx = raw.rfind(b")")
        if idx < 0:
            return None
        rest = raw[idx + 1:].split()
        state = rest[0].decode("ascii", "replace")
        ppid = int(rest[1])
        pgid = int(rest[2])
        starttime = int(rest[19])
        return (state, ppid, pgid, starttime)
    except Exception:
        return None


def _scan_procs():
    procs = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return procs
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        info = _proc_info(pid)
        if info is not None:
            procs[pid] = info
    return procs


def _children_map(procs):
    children = {}
    for pid, info in procs.items():
        children.setdefault(info[1], []).append(pid)
    return children


def _descendants(root, children):
    seen = set()
    stack = list(children.get(root, ()))
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(children.get(cur, ()))
    return seen


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _write_atomic(path, text):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _safe_int(text, default=None):
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        return default


def _uptime():
    try:
        return float(open("/proc/uptime").read().split()[0])
    except Exception:
        return None


def _proc_age(info, uptime):
    if uptime is None or info is None:
        return 0.0
    return max(0.0, uptime - (info[3] / float(HZ)))


def _is_alive(info):
    return bool(info is not None and info[0] not in ("Z", "X"))


def _is_task_child(pid):
    try:
        raw = open("/proc/%d/environ" % pid, "rb").read(65536)
    except OSError:
        return False
    return (CHILD_ENV_FLAG + "=1").encode("ascii") in raw.split(b"\0")


def _signal_pids(pids, sig):
    me = os.getpid()
    for pid in pids:
        if pid <= 1 or pid == me:
            continue
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def _kill_group(pgid, grace=1.0):
    me_pgid = os.getpgrp()
    if not pgid or pgid <= 1 or pgid == me_pgid:
        return
    procs = _scan_procs()
    targets = [p for p, i in procs.items() if i[2] == pgid and _is_alive(i)]
    _signal_pids(targets, signal.SIGTERM)
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        pass
    deadline = time.monotonic() + max(0.0, grace)
    while time.monotonic() < deadline:
        remaining = []
        for p in targets:
            info = _proc_info(p)
            if _is_alive(info):
                remaining.append(p)
        if not remaining:
            return
        time.sleep(0.05)
    survivors = [p for p in targets if _is_alive(_proc_info(p))]
    _signal_pids(survivors, signal.SIGKILL)


def _reap_adopted(exclude_pid=None):
    me = os.getpid()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == exclude_pid:
            continue
        info = _proc_info(pid)
        if info is None or info[1] != me:
            continue
        try:
            os.waitpid(pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            pass


def _cleanup_children(proc):
    main_pid = proc.pid if proc is not None else None
    pgid = main_pid
    if pgid:
        _kill_group(pgid, grace=0.5)
    me = os.getpid()
    deadline = time.monotonic() + 2.5
    while True:
        _reap_adopted(exclude_pid=main_pid)
        procs = _scan_procs()
        children = _children_map(procs)
        mine = [p for p in procs if p != main_pid and procs[p][1] == me and _is_alive(procs[p])]
        if not mine:
            break
        targets = set(mine)
        for root in mine:
            targets.update(_descendants(root, children))
        now_procs = _scan_procs()
        live_targets = [p for p in targets if p in now_procs and _is_alive(now_procs[p]) and p != me]
        _signal_pids(live_targets, signal.SIGTERM if time.monotonic() < deadline - 0.5 else signal.SIGKILL)
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    _reap_adopted(exclude_pid=main_pid)
    if proc is not None:
        try:
            proc.wait(timeout=2)
        except Exception:
            pass


def _protected_sets(procs):
    children = _children_map(procs)
    roots = {os.getpid()}
    protected_pgids = {os.getpgrp(), 1}
    exec_pids = set()
    try:
        os.makedirs(EXEC_DIR, exist_ok=True)
        names = os.listdir(EXEC_DIR)
    except OSError:
        names = []
    for name in names:
        if not name.endswith(".json"):
            continue
        path = EXEC_DIR + "/" + name
        try:
            data = json.loads(_read_text(path) or "{}")
            pid = int(data["pid"])
            st = int(data["starttime"])
        except Exception:
            continue
        info = procs.get(pid)
        if _is_alive(info) and info[3] == st:
            roots.add(pid)
            exec_pids.add(pid)
        else:
            try:
                os.unlink(path)
            except OSError:
                pass
    dead_jobs = []
    try:
        jnames = os.listdir(JOBS_DIR)
    except OSError:
        jnames = []
    for name in jnames:
        d = JOBS_DIR + "/" + name
        if not os.path.isdir(d):
            continue
        if os.path.exists(d + "/status"):
            continue
        pid = _safe_int(_read_text(d + "/pid"), 0) or 0
        want = _read_text(d + "/starttime")
        info = procs.get(pid) if pid > 0 else None
        alive = _is_alive(info)
        if alive and want and want.lstrip("-").isdigit() and info[3] != int(want):
            alive = False
        if alive:
            roots.add(pid)
            protected_pgids.add(info[2])
        else:
            if os.path.exists(d + "/group_cleaned"):
                continue
            pgid = _safe_int(_read_text(d + "/pgid"), 0) or 0
            if pgid > 1 and pgid != os.getpgrp():
                dead_jobs.append((d, pgid))
    protected_pids = set(roots)
    for r in list(roots):
        protected_pids.update(_descendants(r, children))
    for p in protected_pids:
        if p in procs:
            protected_pgids.add(procs[p][2])
    return protected_pids, protected_pgids, dead_jobs, exec_pids


def janitor_once(force=False):
    fd = None
    try:
        os.makedirs(RUN_DIR, exist_ok=True)
        fd = os.open(RUN_DIR + "/janitor.lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        stamp = RUN_DIR + "/janitor.stamp"
        if not force:
            try:
                if time.time() - os.path.getmtime(stamp) < JANITOR_INTERVAL:
                    return
            except OSError:
                pass
        procs = _scan_procs()
        uptime = _uptime()
        protected_pids, protected_pgids, dead_jobs, _ = _protected_sets(procs)
        for d, pgid in dead_jobs:
            _kill_group(pgid, grace=0.3)
            try:
                _write_atomic(d + "/group_cleaned", "1")
            except OSError:
                pass
        procs = _scan_procs()
        children = _children_map(procs)
        orphan_roots = []
        my_pgid = os.getpgrp()
        for pid, info in procs.items():
            if pid <= 1 or info[1] != 1 or info[2] == 1 or info[2] == my_pgid or pid in protected_pids:
                continue
            if not _is_alive(info) or not _is_task_child(pid):
                continue
            if info[2] in protected_pgids:
                continue
            if _proc_age(info, uptime) < ORPHAN_GRACE:
                continue
            orphan_roots.append(pid)
        kill_set = set()
        for root in orphan_roots:
            kill_set.add(root)
            kill_set.update(_descendants(root, children))
        kill_set = {
            p for p in kill_set
            if p > 1 and p in procs and procs[p][2] != 1 and procs[p][2] != my_pgid
            and p not in protected_pids and procs[p][2] not in protected_pgids
            and _is_alive(procs[p]) and _is_task_child(p)
        }
        if kill_set:
            _signal_pids(kill_set, signal.SIGTERM)
            time.sleep(0.5)
            procs = _scan_procs()
            protected_pids, protected_pgids, _, _ = _protected_sets(procs)
            survivors = [
                p for p in kill_set
                if p in procs and _is_alive(procs[p]) and p not in protected_pids and procs[p][2] not in protected_pgids
                and procs[p][2] != my_pgid and _is_task_child(p)
            ]
            _signal_pids(survivors, signal.SIGKILL)
        _write_atomic(stamp, str(time.time()))
    except Exception:
        pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _preview_and_artifacts(stdout_path, stderr_path, limit, keep_artifacts):
    limit = max(512, int(limit))
    result = {"stdout": "", "stderr": "", "artifacts": {}}
    for stream, path in zip(("stdout", "stderr"), (stdout_path, stderr_path)):
        size = _file_size(path)
        with open(path, "rb") as f:
            if size <= limit:
                result[stream] = f.read().decode("utf-8", "replace")
            else:
                side = max(1, (limit - 128) // 2)
                head = f.read(side)
                f.seek(max(0, size - side))
                tail = f.read()
                result[stream] = head.decode("utf-8", "ignore") + "\n[output truncated; read the output artifact in pages]\n" + tail.decode("utf-8", "ignore")
                digest = hashlib.sha256()
                f.seek(0)
                while True:
                    chunk = f.read(1048576)
                    if not chunk:
                        break
                    digest.update(chunk)
                result["artifacts"][stream] = {"path": path, "bytes": size, "sha256": digest.hexdigest()}
        if stream not in result["artifacts"] or not keep_artifacts:
            try:
                os.unlink(path)
            except OSError:
                pass
    return result


def _on_stop(signum, _frame):
    _STOP["cancel"] = True
    _STOP["signal"] = signum


def _exit_code(rc, timed_out=False, cancelled=False):
    if timed_out:
        return 124
    if cancelled:
        return 143
    if rc is None:
        return -1
    return 128 - int(rc) if rc < 0 else int(rc)


def _parse_flags(args):
    opts = {}
    positional = []
    command = None
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            command = args[i + 1] if i + 1 < len(args) else ""
            break
        if a.startswith("--") and i + 1 < len(args):
            opts[a[2:]] = args[i + 1]
            i += 2
        else:
            positional.append(a)
            i += 1
    return opts, positional, command


def _run_child(command, cwd, stdout_path, stderr_path, timeout, pgid_path=None):
    os.makedirs(os.path.dirname(stdout_path), exist_ok=True)
    os.makedirs(os.path.dirname(stderr_path), exist_ok=True)
    out_f = open(stdout_path, "wb")
    err_f = open(stderr_path, "wb")
    proc = None
    timed_out = False
    cancelled = False
    error_text = ""
    t0 = time.monotonic()
    try:
        try:
            proc = subprocess.Popen(
                ["bash", "-lc", command],
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                start_new_session=True,
                env={**os.environ, CHILD_ENV_FLAG: "1"},
            )
            if pgid_path:
                _write_atomic(pgid_path, str(proc.pid))
        except Exception as exc:
            error_text = "%s: %s\n" % (type(exc).__name__, exc)
        if proc is not None:
            deadline = t0 + timeout if timeout and timeout > 0 else None
            while True:
                rc = proc.poll()
                _reap_adopted(exclude_pid=proc.pid)
                if rc is not None:
                    break
                if _STOP["cancel"]:
                    cancelled = True
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    break
                wait_for = 0.1
                if deadline is not None:
                    wait_for = max(0.01, min(0.1, deadline - time.monotonic()))
                try:
                    proc.wait(timeout=wait_for)
                except subprocess.TimeoutExpired:
                    pass
            if timed_out or cancelled:
                _kill_group(proc.pid, grace=2.0)
    finally:
        _cleanup_children(proc)
        for f in (out_f, err_f):
            try:
                f.flush()
                os.fsync(f.fileno())
            except Exception:
                pass
            try:
                f.close()
            except Exception:
                pass
    rc = proc.returncode if proc is not None else None
    if error_text:
        with open(stderr_path, "ab") as f:
            f.write(error_text.encode("utf-8", "replace"))
        rc = 127
    return _exit_code(rc, timed_out=timed_out, cancelled=cancelled), timed_out, round(time.monotonic() - t0, 6)


def cmd_exec(args):
    opts, _, command = _parse_flags(args)
    if command is None:
        print("missing command after --", file=sys.stderr)
        return 2
    cwd = opts.get("cwd") or WORKSPACE
    timeout = float(opts.get("timeout") or 60)
    preview_bytes = int(opts.get("preview-bytes") or 8192)
    out_dir = opts.get("dir") or (RUN_DIR + "/out")
    keep_artifacts = opts.get("keep-artifacts") == "1"
    ident = "%d.%d" % (os.getpid(), time.time_ns())
    stdout_path = out_dir + "/" + ident + ".stdout"
    stderr_path = out_dir + "/" + ident + ".stderr"
    os.makedirs(EXEC_DIR, exist_ok=True)
    reg_path = EXEC_DIR + "/" + ident + ".json"
    _set_subreaper()
    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)
    my_info = _proc_info(os.getpid())
    _write_atomic(reg_path, json.dumps({"pid": os.getpid(), "starttime": my_info[3] if my_info else 0}))
    try:
        code, timed_out, duration = _run_child(command, cwd, stdout_path, stderr_path, timeout)
        result = _preview_and_artifacts(stdout_path, stderr_path, preview_bytes, keep_artifacts)
        result.update({"exit_code": code, "timed_out": timed_out, "duration_seconds": duration})
    finally:
        try:
            os.unlink(reg_path)
        except OSError:
            pass
        janitor_once()
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


def cmd_job_start(args):
    opts, _, command = _parse_flags(args)
    if command is None:
        print("missing command after --", file=sys.stderr)
        return 2
    directory = opts["dir"]
    workdir = opts.get("workdir") or WORKSPACE
    timeout = float(opts.get("timeout") or 0)
    os.makedirs(directory, exist_ok=True)
    for name in ("status", "timed_out", "stop", "pgid", "child_starttime", "group_cleaned"):
        try:
            os.unlink(directory + "/" + name)
        except OSError:
            pass
    with open(os.devnull, "wb") as devnull:
        proc = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "job-supervise", "--dir", directory, "--workdir", workdir, "--timeout", str(timeout), "--", command],
            stdin=devnull,
            stdout=devnull,
            stderr=devnull,
            start_new_session=True,
            close_fds=True,
        )
    info = None
    for _ in range(20):
        info = _proc_info(proc.pid)
        if info is not None:
            break
        time.sleep(0.01)
    _write_atomic(directory + "/pid", str(proc.pid))
    _write_atomic(directory + "/starttime", str(info[3] if info else 0))
    print(str(proc.pid), flush=True)
    return 0


def cmd_job_supervise(args):
    opts, _, command = _parse_flags(args)
    directory = opts["dir"]
    workdir = opts.get("workdir") or WORKSPACE
    timeout = float(opts.get("timeout") or 0)
    os.makedirs(directory, exist_ok=True)
    _set_subreaper()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _on_stop)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    code = 70
    try:
        code, timed_out, _ = _run_child(
            command, workdir, directory + "/stdout", directory + "/stderr", timeout,
            pgid_path=directory + "/pgid",
        )
        _reap_adopted()
        janitor_once(force=True)
        _write_atomic(directory + "/status", str(int(code)))
        if timed_out:
            _write_atomic(directory + "/timed_out", "1")
    except Exception:
        try:
            with open(directory + "/stderr", "ab") as f:
                f.write(traceback.format_exc().encode("utf-8", "replace"))
        except Exception:
            pass
        try:
            _write_atomic(directory + "/status", str(code))
        except Exception:
            pass
    return 0


def _probe_one(directory, procs=None):
    if procs is None:
        procs = _scan_procs()
    pid = _safe_int(_read_text(directory + "/pid"), None)
    status = _read_text(directory + "/status")
    want = _read_text(directory + "/starttime")
    info = procs.get(pid) if pid and pid > 0 else None
    alive = _is_alive(info)
    if alive and want and want.lstrip("-").isdigit() and info[3] != int(want):
        alive = False
    if status:
        state = "exited"
        exit_code = _safe_int(status, None)
    elif alive:
        state = "running"
        exit_code = None
    else:
        state = "lost"
        exit_code = None
    out_bytes = _file_size(directory + "/stdout")
    err_bytes = _file_size(directory + "/stderr")
    return {
        "state": state,
        "exit_code": exit_code,
        "pid": pid,
        "stdout_bytes": out_bytes,
        "stderr_bytes": err_bytes,
        "status": status,
        "alive": "yes" if alive else "no",
    }


def _public_state(row):
    return {
        "state": row["state"],
        "exit_code": row["exit_code"],
        "pid": row["pid"],
        "stdout_bytes": row["stdout_bytes"],
        "stderr_bytes": row["stderr_bytes"],
    }


def cmd_job_state(args):
    opts, positional, _ = _parse_flags(args)
    directory = opts.get("dir") or (positional[0] if positional else None)
    row = _probe_one(directory)
    janitor_once()
    print(json.dumps(_public_state(row)), flush=True)
    return 0


def cmd_job_probe(args):
    opts, positional, _ = _parse_flags(args)
    directory = opts.get("dir") or (positional[0] if positional else None)
    row = _probe_one(directory)
    janitor_once()
    pid_text = str(row["pid"]) if row["pid"] is not None else ""
    print("pid=%s status=%s alive=%s stdout=%d stderr=%d" % (pid_text, row["status"], row["alive"], row["stdout_bytes"], row["stderr_bytes"]), flush=True)
    return 0


def cmd_job_scan(args):
    opts, _, _ = _parse_flags(args)
    root = opts.get("jobs-dir") or JOBS_DIR
    result = {}
    try:
        names = os.listdir(root)
    except OSError:
        names = []
    procs = _scan_procs()
    for name in names:
        d = os.path.join(root, name)
        if not os.path.isdir(d):
            continue
        result[name] = _public_state(_probe_one(d, procs))
    janitor_once(force=True)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


def cmd_job_cancel(args):
    opts, positional, _ = _parse_flags(args)
    directory = opts.get("dir") or (positional[0] if positional else None)
    if not directory:
        return 1
    pid_text = _read_text(directory + "/pid")
    pid = _safe_int(pid_text, None)
    if not pid or pid <= 1:
        return 1
    want = _read_text(directory + "/starttime")
    pgid = _safe_int(_read_text(directory + "/pgid"), 0) or 0
    info = _proc_info(pid)
    sup_alive = _is_alive(info)
    if sup_alive and want and want.lstrip("-").isdigit() and info[3] != int(want):
        sup_alive = False
    if sup_alive:
        _signal_pids([pid], signal.SIGTERM)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            cur = _proc_info(pid)
            if not _is_alive(cur):
                break
            if want and want.lstrip("-").isdigit() and cur[3] != int(want):
                break
            time.sleep(0.05)
        cur = _proc_info(pid)
        still = _is_alive(cur)
        if still and not (want and want.lstrip("-").isdigit() and cur[3] != int(want)):
            _signal_pids([pid], signal.SIGKILL)
    if pgid > 1 and pgid != os.getpgrp():
        _kill_group(pgid, grace=0.5)
    if not os.path.exists(directory + "/status"):
        _write_atomic(directory + "/status", "143")
    janitor_once(force=True)
    print("cancelled", flush=True)
    return 0


def cmd_job_read(args):
    opts, _, _ = _parse_flags(args)
    directory = opts["dir"]
    stream = opts.get("stream") or "stdout"
    if stream not in ("stdout", "stderr"):
        return 2
    start = max(0, int(opts.get("offset") or 0))
    limit = max(1, min(int(opts.get("limit") or 32768), 65536))
    path = directory + "/" + stream
    raw = b""
    try:
        with open(path, "rb") as fh:
            fh.seek(start)
            raw = fh.read(limit)
    except OSError:
        pass
    result = {"text": raw.decode("utf-8", "replace"), "next_offset": start + len(raw)}
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


def cmd_read_page(args):
    opts, _, _ = _parse_flags(args)
    path = os.path.abspath(opts["path"])
    workspace = os.path.abspath(WORKSPACE)
    if path != workspace and not path.startswith(workspace + "/"):
        print("artifact path must stay in the workspace", file=sys.stderr)
        return 2
    offset = max(0, int(opts.get("offset") or 0))
    limit = max(1, min(int(opts.get("limit") or 8192), 8192))
    with open(path, "rb") as fh:
        fh.seek(offset)
        raw = fh.read(limit)
    while True:
        try:
            data, encoding = raw.decode("utf-8"), "utf8"
        except UnicodeDecodeError:
            data, encoding = base64.b64encode(raw).decode("ascii"), "base64"
        result = {"path": path, "offset": offset, "next_offset": offset + len(raw), "total_bytes": os.path.getsize(path), "encoding": encoding, "data": data}
        if len(json.dumps(result, ensure_ascii=False).encode()) <= 16000:
            break
        raw = raw[:max(1, len(raw) // 2)]
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


def main(argv):
    if not argv:
        print("missing mode", file=sys.stderr)
        return 2
    mode, rest = argv[0], argv[1:]
    handlers = {
        "exec": cmd_exec,
        "job-start": cmd_job_start,
        "job-supervise": cmd_job_supervise,
        "job-state": cmd_job_state,
        "job-probe": cmd_job_probe,
        "job-scan": cmd_job_scan,
        "job-cancel": cmd_job_cancel,
        "job-read": cmd_job_read,
        "read-page": cmd_read_page,
    }
    handler = handlers.get(mode)
    if handler is None:
        print("unknown mode: " + mode, file=sys.stderr)
        return 2
    return handler(rest)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''


def runner_shell_install() -> str:
    import shlex

    target = f"{RUN_DIR}/runner.py"
    quoted_dir = shlex.quote(RUN_DIR)
    quoted_target = shlex.quote(target)
    tmp = f"{target}.tmp"
    quoted_tmp = shlex.quote(tmp)
    return (
        f"mkdir -p {quoted_dir} && cat > {quoted_tmp} <<'IPC_RUNNER_EOF'\n"
        f"{RUNNER_SOURCE}\n"
        "IPC_RUNNER_EOF\n"
        f"mv {quoted_tmp} {quoted_target} && chmod 0755 {quoted_target}"
    )


def runner_script_command(subcommand: str, *args: str) -> str:
    import shlex

    install = runner_shell_install()
    cmd = "python3 " + " ".join(
        shlex.quote(part) for part in (f"{RUN_DIR}/runner.py", subcommand, *args)
    )
    return f"{install}\n{cmd}\n"
