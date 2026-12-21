"""CLI entrypoint for Vigil."""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from vigil.config import AppConfig, open_workspace
from vigil.server import DashboardApp
from vigil.sources import POLLERS
from vigil.sources.base import CheckResult
from vigil.sources.slack import authenticate_slack_oauth
from vigil.store import EVENT_STATUSES, Store
from vigil.timeutil import parse_since


def build_parser() -> argparse.ArgumentParser:
    """Construct the vigil argument parser."""
    source_choices = tuple(sorted(POLLERS))
    parser = argparse.ArgumentParser(
        prog="vigil",
        description="Local inbox poller and visual workflow automation server.",
    )
    parser.add_argument("--config", type=Path, help="Override workspace config.toml path")
    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="Run the local dashboard and background poller")
    serve_p.add_argument("--host", help="Bind address (default from config: 127.0.0.1)")
    serve_p.add_argument("--port", type=int, help="Bind port (default from config: 8787)")
    serve_p.add_argument("--interval", type=int, help="Background poll interval in seconds")
    serve_p.add_argument(
        "--no-auto-poll",
        action="store_true",
        help="Start dashboard without periodic background polling",
    )
    serve_p.add_argument(
        "--cwd", type=Path, help="Default working directory for agent and shell steps"
    )
    serve_p.add_argument("--open", action="store_true", help="Open dashboard URL in browser")

    auth_p = sub.add_parser("auth", help="Authenticate standalone source credentials")
    auth_sub = auth_p.add_subparsers(dest="auth_target", required=True)
    slack_auth = auth_sub.add_parser("slack", help="Run OAuth PKCE flow for Slack MCP")
    slack_auth.add_argument(
        "--no-browser",
        action="store_true",
        help="Print URL instead of opening a browser window",
    )

    doc_p = sub.add_parser("doctor", help="Check auth and reachability for enabled sources")
    doc_p.add_argument("--source", choices=("all", *source_choices), default="all")
    doc_p.add_argument("--slack-backend", choices=("mcp", "claude-mock"))
    doc_p.add_argument("--json", action="store_true")

    poll_p = sub.add_parser("poll", help="Poll sources and store new events in SQLite")
    polled = [name for name in source_choices if not getattr(POLLERS[name], "push", False)]
    poll_p.add_argument("--source", choices=("all", *polled), default="all")
    poll_p.add_argument("--since", help="Override lookback (e.g. 30m, 24h, 7d, or ISO timestamp)")
    poll_p.add_argument("--slack-backend", choices=("mcp", "claude-mock"))
    poll_p.add_argument("--dry-run", action="store_true", help="Fetch without mutating SQLite")
    poll_p.add_argument("--json", action="store_true")

    q_p = sub.add_parser("queue", help="List queued events")
    q_p.add_argument("--status", choices=tuple(sorted(EVENT_STATUSES)))
    q_p.add_argument("--source", choices=source_choices)
    q_p.add_argument("--limit", type=int, default=20)
    q_p.add_argument("--json", action="store_true")

    claim_p = sub.add_parser("claim", help="Atomically claim queued events as in_progress")
    claim_p.add_argument("--source", choices=source_choices)
    claim_p.add_argument("--status", choices=("pending", "review"), default="pending")
    claim_p.add_argument("--limit", type=int, default=10)
    claim_p.add_argument("--json", action="store_true")

    ack_p = sub.add_parser("ack", help="Mark an event as done")
    ack_p.add_argument("event_id", type=int)

    fail_p = sub.add_parser("fail", help="Mark an event as failed or return it to pending")
    fail_p.add_argument("event_id", type=int)
    fail_p.add_argument("--error", default="processing failed")
    fail_p.add_argument("--requeue", action="store_true", help="Return event to pending state")

    return parser


def _selected_sources(source_arg: str, config: AppConfig) -> list[str]:
    if source_arg != "all":
        return [source_arg]
    return [name for name in POLLERS if config.source_enabled(name)]


def _apply_slack_override(config: AppConfig, backend: str | None) -> None:
    if backend is not None:
        config.slack.backend = backend  # type: ignore[assignment]


def _cmd_auth_slack(args: argparse.Namespace, config: AppConfig) -> int:
    token_data = authenticate_slack_oauth(config, open_browser=not bool(args.no_browser))
    uid = token_data.get("user_id") or "(unknown)"
    print(f"Saved Slack MCP token to {config.slack_token_path} (user_id={uid})")
    return 0


def _cmd_doctor(args: argparse.Namespace, config: AppConfig) -> int:
    _apply_slack_override(config, args.slack_backend)
    names = _selected_sources(args.source, config)
    checks: list[CheckResult] = [POLLERS[name].doctor(config) for name in names]
    if args.json:
        print(json.dumps([c.to_dict() for c in checks], indent=2))
    elif not checks:
        print("No sources enabled. Enable sources in the dashboard (`vigil serve`).")
    else:
        for chk in checks:
            mark = "OK" if chk.ok else "FAIL"
            print(f"[{mark}] {chk.source:12s} {chk.detail}")
    return 0 if all(c.ok for c in checks) else 1


def _cmd_poll(args: argparse.Namespace, config: AppConfig) -> int:
    _apply_slack_override(config, args.slack_backend)
    explicit_since = parse_since(args.since) if args.since else None
    names = _selected_sources(args.source, config)
    if args.source == "all":
        names = [name for name in names if not getattr(POLLERS[name], "push", False)]

    results: list[dict[str, Any]] = []
    had_error = False
    with Store(config.db_path) as store:
        for name in names:
            res = POLLERS[name].poll(
                store,
                config,
                since=explicit_since,
                dry_run=bool(args.dry_run),
            )
            if res.error:
                had_error = True
            results.append(res.to_dict())
            if not args.json:
                if res.error:
                    print(f"[ERR] {res.source}: {res.error}", file=sys.stderr)
                else:
                    mode = (
                        "dry-run" if args.dry_run else f"+{res.inserted} new ({res.skipped} seen)"
                    )
                    print(
                        f"[OK]  {res.source:6s} raw={res.fetched_raw:<3d} "
                        f"candidates={len(res.events):<3d} {mode} cursor={res.cursor or '-'}"
                    )
                for warn in res.warnings:
                    print(f"[WARN] {res.source}: {warn}", file=sys.stderr)

    if args.json:
        print(json.dumps(results, indent=2))
    elif not names:
        print("No polling sources enabled. Push sources listen during `vigil serve`.")
    return 1 if had_error else 0


def _cmd_queue(args: argparse.Namespace, config: AppConfig) -> int:
    with Store(config.db_path) as store:
        events = store.list_events(status=args.status, source=args.source, limit=args.limit)
        counts = store.counts_by_status()
    if args.json:
        print(
            json.dumps(
                {"counts": counts, "events": [ev.to_dict() for ev in events]},
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    if not events:
        print("No events in queue.")
        return 0
    for ev in events:
        print(
            f"#{ev.id:<4d} [{ev.status:11s}] {ev.source:6s} {ev.occurred_at} "
            f"{ev.title} ({ev.url or ev.external_id})"
        )
    return 0


def _cmd_claim(args: argparse.Namespace, config: AppConfig) -> int:
    with Store(config.db_path) as store:
        claimed = store.claim_events(limit=args.limit, source=args.source, status=args.status)
    if args.json:
        print(json.dumps([ev.to_dict() for ev in claimed], indent=2, ensure_ascii=False))
        return 0
    for ev in claimed:
        print(f"CLAIMED #{ev.id} [{ev.source}] {ev.title}")
    return 0


def _cmd_ack(args: argparse.Namespace, config: AppConfig) -> int:
    with Store(config.db_path) as store:
        ok = store.ack_event(args.event_id)
    if not ok:
        print(f"Event #{args.event_id} not found", file=sys.stderr)
        return 1
    return 0


def _cmd_fail(args: argparse.Namespace, config: AppConfig) -> int:
    with Store(config.db_path) as store:
        ok = store.fail_event(args.event_id, args.error, requeue=bool(args.requeue))
    if not ok:
        print(f"Event #{args.event_id} not found", file=sys.stderr)
        return 1
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    app = DashboardApp(
        config_path=args.config,
        host=args.host,
        port=args.port,
        poll_interval_seconds=args.interval,
        auto_poll=not args.no_auto_poll,
        default_cwd=args.cwd,
    )
    host, port = app.bind()
    address = f"[{host}]" if ":" in host else host
    url = f"http://{address}:{port}/"
    print(f"Vigil dashboard listening on {url} (Ctrl+C to stop)")
    sys.stdout.flush()
    if args.open:
        webbrowser.open(url)
    try:
        app.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down dashboard...")
        app.shutdown()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "serve":
        return _cmd_serve(args)
    config = open_workspace(args.config)

    if args.command == "auth" and args.auth_target == "slack":
        return _cmd_auth_slack(args, config)
    if args.command == "doctor":
        return _cmd_doctor(args, config)
    if args.command == "poll":
        return _cmd_poll(args, config)
    if args.command == "queue":
        return _cmd_queue(args, config)
    if args.command == "claim":
        return _cmd_claim(args, config)
    if args.command == "ack":
        return _cmd_ack(args, config)
    if args.command == "fail":
        return _cmd_fail(args, config)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
