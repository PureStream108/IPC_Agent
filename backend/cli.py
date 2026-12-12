from __future__ import annotations

import argparse
import sys

from backend.core.config import load_config


def _serve(args) -> int:
    import uvicorn

    uvicorn.run("backend.server.app:app", host=args.host, port=args.port, reload=args.reload)
    return 0


def _health(args) -> int:
    from backend.members.adapters import health_check

    cfg = load_config()
    if cfg.diamond.configured:
        print("Diamond:", health_check(cfg.diamond))
    else:
        print("Diamond: skipped (API key/base URL not configured)")
    for m in cfg.members:
        if m.configured:
            print(f"{m.name}:", health_check(m))
        else:
            print(f"{m.name}: skipped (API key/base URL not configured)")
    return 0


def _check(args) -> int:
    cfg = load_config()
    errors = cfg.startup_errors()
    if errors:
        print("READY. Web UI is available; configure LLM endpoints before solving:")
        for e in errors:
            print("  -", e)
        return 0
    avail = [m.name for m in cfg.available_members()]
    print(f"READY. Solver configured. Members with creds: {avail}")
    return 0


def _dispatch(args) -> int:
    """Seat one Member on a pentest project through the same service Diamond uses."""

    import json
    from urllib import error, request

    payload: dict[str, str] = {}
    if args.member:
        payload["member"] = args.member
    if args.intent:
        payload["intent_id"] = args.intent
    if args.direction:
        payload["direction"] = args.direction
    url = f"{args.api.rstrip('/')}/projects/{args.project}/pentest/dispatch"
    body = json.dumps(payload).encode("utf-8")
    call = request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with request.urlopen(call, timeout=args.timeout) as response:
            print(response.read().decode("utf-8"))
    except error.HTTPError as exc:
        print(f"dispatch failed ({exc.code}): {exc.read().decode('utf-8')[:2000]}", file=sys.stderr)
        return 1
    except error.URLError as exc:
        print(f"dispatch failed: {exc.reason}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ipc", description="IPC_CTFAgent")
    sub = parser.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the API + UI server")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--reload", action="store_true")
    s.set_defaults(func=_serve)

    h = sub.add_parser("health", help="health-check all configured LLM endpoints")
    h.set_defaults(func=_health)

    c = sub.add_parser("check", help="report service and solver readiness")
    c.set_defaults(func=_check)

    d = sub.add_parser(
        "dispatch",
        help="seat one Member on a pentest project (same service Diamond's dispatch action uses)",
    )
    d.add_argument("--project", required=True, help="pentest project id")
    d.add_argument("--member", default=None, help="Member name; omit to let the scheduler pick an idle one")
    d.add_argument("--intent", default=None, help="open intent id to bind; omit to take the frontier")
    d.add_argument("--direction", default=None, help="create a new intent with this direction first")
    d.add_argument("--api", default="http://127.0.0.1:8000", help="IPC API base URL")
    d.add_argument("--timeout", type=int, default=60)
    d.set_defaults(func=_dispatch)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
