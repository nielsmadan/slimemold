import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from slimemold.config import service_policy
from slimemold.runtime.events import printable
from slimemold.watches import caller, checks, config, store
from slimemold.watches.store import Watch

SCHEMA_VERSION = 1


def _add_common_timing(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--interval",
        type=int,
        help="check interval in seconds (bounded by watches.toml)",
    )
    expiry = parser.add_mutually_exclusive_group(required=True)
    expiry.add_argument(
        "--expires-in",
        type=int,
        metavar="SECONDS",
        help="watch lifetime in seconds from now (bounded by watches.toml)",
    )
    expiry.add_argument(
        "--expires-at",
        metavar="TIMESTAMP",
        help="watch expiry as Unix epoch seconds or timezone-aware ISO-8601 timestamp",
    )
    parser.add_argument("--json", action="store_true", help="print one JSON document")


def add_watches(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    watch = commands.add_parser(
        "watch", help="register, inspect, or cancel temporary built-in watches"
    )
    actions = watch.add_subparsers(dest="watch_command", required=True)

    added = actions.add_parser("add", help="register a temporary built-in watch for this session")
    kinds = added.add_subparsers(dest="watch_kind", required=True)

    pr_merged = kinds.add_parser("pr-merged", help="watch until a GitHub pull request is merged")
    pr_merged.add_argument("--repo", required=True, help="GitHub repository in owner/name form")
    pr_merged.add_argument("--pr", type=int, required=True, help="pull request number")
    _add_common_timing(pr_merged)

    release = kinds.add_parser(
        "release-published", help="watch until a GitHub release tag is published (not draft)"
    )
    release.add_argument("--repo", required=True, help="GitHub repository in owner/name form")
    release.add_argument("--tag", required=True, help="exact release tag name")
    _add_common_timing(release)

    installed = kinds.add_parser(
        "installed-version",
        help="watch until a configured version source reports an exact installed version",
    )
    installed.add_argument("--source", required=True, help="configured version source name")
    installed.add_argument("--version", required=True, help="exact expected version string")
    _add_common_timing(installed)

    listed = actions.add_parser("list", help="list this named session's watches")
    listed.add_argument("--all", action="store_true", help="include settled and cancelled watches")
    listed.add_argument("--json", action="store_true", help="print one JSON document")

    shown = actions.add_parser("show", help="show details for one watch owned by this session")
    shown.add_argument("watch_id", help="32-character hex watch ID")
    shown.add_argument("--json", action="store_true", help="print one JSON document")

    cancelled = actions.add_parser("cancel", help="cancel an active watch owned by this session")
    cancelled.add_argument("watch_id", help="32-character hex watch ID")
    cancelled.add_argument("--json", action="store_true", help="print one JSON document")


def _fixed_paths() -> tuple[Path, Path, Path]:
    home = service_policy.account_home(os.environ)
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    state_home = Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state")
    config_path = (config_home / "slimemold/config.toml").absolute()
    state_dir = (state_home / "slimemold/clock").absolute()
    return home, config_path, state_dir


def _load_enabled_config(config_path: Path) -> config.Settings:
    watch_path = config_path.parent / config.CONFIG
    settings = config.load_settings(watch_path)
    if settings is None or not settings.enabled:
        raise config.ConfigError(f"watches are off: {watch_path} is not configured and enabled")
    return settings


def _parse_expiry(args: argparse.Namespace, now_int: int, settings: config.Settings) -> int:
    if args.expires_in is not None:
        delta = int(args.expires_in)
        if delta < 1:
            raise ValueError("--expires-in must be a positive integer number of seconds")
        expires_at = now_int + delta
    else:
        raw = str(args.expires_at).strip()
        if raw.isdigit():
            expires_at = int(raw)
        else:
            try:
                parsed = datetime.fromisoformat(raw)
            except ValueError:
                raise ValueError(
                    "--expires-at must be Unix epoch seconds or a timezone-aware ISO-8601 timestamp"
                ) from None
            if parsed.tzinfo is None:
                raise ValueError("--expires-at ISO-8601 timestamp must include a timezone")
            expires_at = int(parsed.timestamp())
    ttl = expires_at - now_int
    if ttl <= 0:
        raise ValueError("watch expiry must be in the future")
    if ttl > settings.max_ttl_seconds:
        raise ValueError(
            f"watch lifetime ({ttl}s) exceeds configured max_ttl_seconds ({settings.max_ttl_seconds}s)"
        )
    return expires_at


def _watch_payload(watch: Watch) -> dict[str, object]:
    return {
        "watch_id": watch.watch_id,
        "owner": watch.owner,
        "kind": watch.kind,
        "target": dict(watch.target),
        "target_summary": checks.describe_target(watch.kind, watch.target),
        "interval_seconds": watch.interval_seconds,
        "created_at": watch.created_at,
        "expires_at": watch.expires_at,
        "state": watch.state,
        "last_checked_at": watch.last_checked_at,
        "next_check_at": watch.next_check_at,
        "check_count": watch.check_count,
        "consecutive_errors": watch.consecutive_errors,
        "last_error": watch.last_error,
        "verdict": watch.verdict,
        "verdict_at": watch.verdict_at,
        "verdict_detail": watch.verdict_detail,
        "delivery_key": watch.delivery_key,
        "delivery_state": watch.delivery_state,
        "delivery_attempt": watch.delivery_attempt,
        "delivery_errors": watch.delivery_errors,
        "delivery_message_id": watch.delivery_message_id,
        "last_delivery_error": watch.last_delivery_error,
        "settled_at": watch.settled_at,
    }


def _emit_error(command: str, message: str, *, as_json: bool) -> None:
    if as_json:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "status": "error",
                    "error": message,
                }
            )
        )
    else:
        print(f"slimemold watch {command}: {message}", file=sys.stderr)


def _format_ts(ts: int | None) -> str:
    if ts is None or ts == 0:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _format_table(headers: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> str:
    widths = [max([len(headers[i]), *(len(row[i]) for row in rows)]) for i in range(len(headers))]
    lines = ["  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))).rstrip()]
    for row in rows:
        lines.append("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))).rstrip())
    return "\n".join(lines)


def _target_from_args(args: argparse.Namespace) -> dict[str, object]:
    if args.watch_kind == "pr-merged":
        return {"repo": args.repo, "pr": args.pr}
    if args.watch_kind == "release-published":
        return {"repo": args.repo, "tag": args.tag}
    if args.watch_kind == "installed-version":
        return {"source": args.source, "version": args.version}
    raise ValueError(f"unsupported watch kind: {args.watch_kind!r}")


def _run_add(args: argparse.Namespace) -> int:
    home, config_path, state_dir = _fixed_paths()
    watch_settings = _load_enabled_config(config_path)
    verified = caller.verify_caller(os.environ, config_path, state_dir, account_home=home)
    raw_target = _target_from_args(args)
    target = checks.validate_target(args.watch_kind, raw_target, watch_settings)
    interval = (
        watch_settings.default_interval_seconds if args.interval is None else int(args.interval)
    )
    if not (watch_settings.min_interval_seconds <= interval <= watch_settings.max_interval_seconds):
        raise ValueError(
            f"--interval must be between {watch_settings.min_interval_seconds} "
            f"and {watch_settings.max_interval_seconds} seconds"
        )
    now_int = int(time.time())
    expires_at = _parse_expiry(args, now_int, watch_settings)
    with store.watch_lock(state_dir) as acquired:
        if not acquired:
            raise ValueError("watch store is busy; try again")
        with store.write_transaction(state_dir) as db:
            created = store.create_watch(
                db,
                owner=verified.agent,
                kind=args.watch_kind,
                target=target,
                interval_seconds=interval,
                created_at=now_int,
                expires_at=expires_at,
                max_active=watch_settings.max_active_watches,
                max_per_owner=watch_settings.max_active_per_owner,
                max_history=watch_settings.max_history_entries,
            )
    if args.json:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "status": "ok",
                    "watch": _watch_payload(created),
                }
            )
        )
    else:
        print(
            f"Watch {created.watch_id} registered for {created.owner}: "
            f"{created.kind} {checks.describe_target(created.kind, created.target)} "
            f"(every {created.interval_seconds}s, expires {_format_ts(created.expires_at)})."
        )
    return 0


def _run_list(args: argparse.Namespace) -> int:
    home, config_path, state_dir = _fixed_paths()
    _load_enabled_config(config_path)
    verified = caller.verify_caller(os.environ, config_path, state_dir, account_home=home)
    with store.read_transaction(state_dir) as db:
        watches = (
            []
            if db is None
            else store.list_owner_watches(db, verified.agent, include_inactive=args.all)
        )
    if args.json:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "status": "ok",
                    "owner": verified.agent,
                    "watches": [_watch_payload(item) for item in watches],
                }
            )
        )
        return 0
    if not watches:
        print("No watches found.")
        return 0
    rows = [
        (
            item.watch_id,
            item.kind,
            checks.describe_target(item.kind, item.target),
            item.state,
            item.verdict or "-",
            item.delivery_state or "-",
            _format_ts(item.expires_at),
        )
        for item in watches
    ]
    print(
        _format_table(
            ("WATCH_ID", "KIND", "TARGET", "STATE", "VERDICT", "DELIVERY", "EXPIRES"), rows
        )
    )
    return 0


def _run_show(args: argparse.Namespace) -> int:
    home, config_path, state_dir = _fixed_paths()
    _load_enabled_config(config_path)
    verified = caller.verify_caller(os.environ, config_path, state_dir, account_home=home)
    watch_id = store.checked_watch_id(args.watch_id)
    with store.read_transaction(state_dir) as db:
        watch = None if db is None else store.get_watch(db, watch_id)
    if watch is None or watch.owner != verified.agent:
        raise ValueError(f"unknown watch {watch_id}")
    if args.json:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "status": "ok",
                    "watch": _watch_payload(watch),
                }
            )
        )
        return 0
    print(f"Watch:    {watch.watch_id}")
    print(f"Owner:    {watch.owner}")
    print(f"Kind:     {watch.kind}")
    print(f"Target:   {checks.describe_target(watch.kind, watch.target)}")
    print(f"State:    {watch.state}")
    print(f"Interval: {watch.interval_seconds}s")
    print(f"Created:  {_format_ts(watch.created_at)}")
    print(f"Expires:  {_format_ts(watch.expires_at)}")
    print(f"Checked:  {_format_ts(watch.last_checked_at)} ({watch.check_count} checks)")
    if watch.consecutive_errors:
        print(f"Errors:   {watch.consecutive_errors} (last: {watch.last_error or '-'})")
    if watch.verdict:
        print(f"Verdict:  {watch.verdict} ({watch.verdict_detail or '-'})")
    if watch.delivery_state:
        print(
            f"Delivery: {watch.delivery_state} "
            f"(attempt={watch.delivery_attempt}, message={watch.delivery_message_id or '-'})"
        )
        if watch.last_delivery_error is not None:
            print(f"Delivery error: {watch.last_delivery_error}")
    return 0


def _run_cancel(args: argparse.Namespace) -> int:
    home, config_path, state_dir = _fixed_paths()
    watch_settings = _load_enabled_config(config_path)
    verified = caller.verify_caller(os.environ, config_path, state_dir, account_home=home)
    watch_id = store.checked_watch_id(args.watch_id)
    if not (state_dir / store.DB_NAME).exists(follow_symlinks=False):
        raise ValueError(f"unknown watch {watch_id}")
    now_int = int(time.time())
    with store.watch_lock(state_dir) as acquired:
        if not acquired:
            raise ValueError("watch store is busy; try again")
        with store.write_transaction(state_dir) as db:
            cancelled = store.cancel_watch(
                db,
                watch_id,
                verified.agent,
                now_int,
                max_history=watch_settings.max_history_entries,
            )
    if args.json:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "status": "cancelled",
                    "watch": _watch_payload(cancelled),
                }
            )
        )
    else:
        print(f"Watch {cancelled.watch_id} cancelled.")
    return 0


def run_watch_command(args: argparse.Namespace) -> int:
    handlers = {
        "add": _run_add,
        "list": _run_list,
        "show": _run_show,
        "cancel": _run_cancel,
    }
    try:
        return handlers[args.watch_command](args)
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        _emit_error(args.watch_command, printable(exc), as_json=getattr(args, "json", False))
        return 1
