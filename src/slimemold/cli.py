import argparse
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path

from slimemold.commands import (
    cleanup_cli,
    models_cli,
    pace_cli,
    resource_cli,
    standards_cli,
    usage_cli,
)
from slimemold.commands import clock as _clock
from slimemold.commands import clock_service as _clock_service
from slimemold.commands import common as _common
from slimemold.commands import cycle as _cycle
from slimemold.commands import diagnostics as _diagnostics
from slimemold.commands import jobs as _jobs
from slimemold.commands import launch as _launch
from slimemold.commands import poll as _poll
from slimemold.commands import providers as _providers
from slimemold.commands import restart as _restart
from slimemold.commands import self_install as _self_install
from slimemold.commands import sessions as _sessions
from slimemold.commands import spores as _spores
from slimemold.commands import start as _start
from slimemold.commands import sync as _sync
from slimemold.commands import watches as _watches
from slimemold.commands import work as _work
from slimemold.fleet_cycle import (
    cycle,
    restart,
)
from slimemold.providers import (
    provider_plan,
)
from slimemold.runtime.self_exit import request_exit
from slimemold.sessions import fork_start, terminal


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="slimemold", description="Run a fleet of coding agents.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {_common.BUILD.version}")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("exit", help="request graceful shutdown of the calling bound session")
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    _sync.add_sync(commands, config_home)
    _self_install.add_self(commands)
    _launch.add_launch(commands)
    _start.add_start(commands)
    _clock_service.add_clock(commands)
    clock = commands.add_parser("tick", help="preview due slots or dispatch one scheduler tick")
    source = clock.add_mutually_exclusive_group()
    source.add_argument("--config", type=Path, help="sync config (interactive only)")
    source.add_argument("--schedule", type=Path, help="standalone schedule (interactive only)")
    clock.add_argument(
        "--as-clock",
        action="store_true",
        help="use the provisioned scheduler sender and configured recipient allowlist",
    )
    clock.add_argument("--state-dir", type=Path, help="interactive journal directory")
    clock.add_argument(
        "--apply", action="store_true", help="perform due operations; default is read-only"
    )
    nudge = commands.add_parser(
        "nudge", help="nudge one steward when every configured member has gone idle"
    )
    nudge.add_argument("--config", type=Path, help="sync config (interactive only)")
    nudge.add_argument(
        "--as-clock",
        action="store_true",
        help="use the provisioned scheduler sender and configured recipient allowlist",
    )
    nudge.add_argument("--state-dir", type=Path, help="interactive journal directory")
    nudge.add_argument("--apply", action="store_true", help="send the nudge; default previews")
    _spores.add_dispatch(commands)
    _jobs.add_jobs(commands)
    _watches.add_watches(commands)
    for module in (usage_cli, cleanup_cli, terminal, cycle, restart, fork_start):
        module.add_parsers(commands)
    resource_cli.add_parsers(commands, config_home)
    models_cli.add_parsers(commands, config_home)
    pace_cli.add_parsers(commands, config_home)
    standards_cli.add_parsers(commands, config_home)
    provider_plan.add_parsers(commands, config_home)
    _poll.add_poll(commands, config_home)
    _work.add_waiting(commands)
    _work.add_work(commands)
    policy = commands.add_parser("policy", help="inspect the installed clock policy")
    policy_commands = policy.add_subparsers(dest="policy_command", required=True)
    check = policy_commands.add_parser("start-check", help="check whether a fleet launch may start")
    check.add_argument("--json", action="store_true", help="print one JSON decision (always on)")
    health = commands.add_parser("health", help="report the health of the clock's jobs")
    health.add_argument("--json", action="store_true", help="print one JSON document (always on)")
    health.add_argument("--state-dir", type=Path, help="clock state directory to read")
    health.add_argument(
        "--launchd-label",
        help="LaunchAgent that runs the clock (default: discover the installed clock job)",
    )
    selfcheck = commands.add_parser(
        "selfcheck", help="check that this install can do its work, changing nothing"
    )
    selfcheck.add_argument(
        "--json", action="store_true", help="print one JSON document (always on)"
    )
    selfcheck.add_argument("--config", type=Path, help="sync config to load")
    selfcheck.add_argument("--state-dir", type=Path, help="clock state directory to open")
    selfcheck.add_argument(
        "--launchd-label",
        help="LaunchAgent that should be loaded (default: discover the installed clock job)",
    )
    _diagnostics.add_queries(commands)
    return parser


def run_passed_through(argv: Sequence[str]) -> int | None:
    match argv:
        case ["self", *rest]:
            return _self_install.run_self_argv(rest)
        case ["launch", *rest] if rest[:1] not in (["-h"], ["--help"]):
            return _launch.run_launch_argv(rest)
        case _:
            return None


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    claim = args.command == "spore" and args.spore_action == "claim"
    if claim and args.retry is not None and args.attempt is None:
        parser.error("claim --retry requires --attempt")
    if args.command == "spore" and args.spore_action == "finish":
        if args.attempt is None and (args.summary is None or args.retry is not None):
            parser.error("worker finish requires --summary; --retry requires --attempt")
        if args.attempt is not None and args.summary is not None:
            parser.error("finish --attempt observes the worker's report; do not pass --summary")
    if (
        args.command == "waiting"
        and args.waiting_command in ("snooze", "unsnooze", "answer")
        and not args.key.strip()
    ):
        parser.error("key must not be empty")
    if args.command == "restart" and not args.apply:
        if args.force:
            parser.error("restart --force requires --apply")
        if args.force_unseen:
            parser.error("restart --force-unseen requires --apply")
    if (
        args.command == "provider"
        and args.provider_action in ("out", "back")
        and args.no_session
        and not args.force
    ):
        parser.error(f"provider {args.provider_action} --no-session requires --force")
    models_cli.validate_args(parser, args)
    pace_cli.validate_args(parser, args)
    standards_cli.validate_args(parser, args)


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if (passed := run_passed_through(raw_argv)) is not None:
        return passed
    parser = build_parser()
    args = parser.parse_args(argv)
    _validate_args(parser, args)
    if args.command == "exit":
        try:
            print(request_exit(os.environ))
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            print(f"slimemold exit: refused: {exc}", file=sys.stderr)
            return 1
    if args.command in ("tick", "nudge", "poll"):
        return _clock.clock_command(args)
    queries: dict[str, Callable[[], int]] = {
        "clock": lambda: _clock_service.run_clock_cli(args),
        "sync": partial(_sync.run_sync, args),
        "start": partial(_start.run_start, args),
        "health": partial(_diagnostics.run_health, args),
        "log": partial(_diagnostics.run_query, args),
        "status": partial(_diagnostics.run_query, args),
        "trace": partial(_diagnostics.run_query, args),
        "selfcheck": partial(_diagnostics.run_selfcheck, args),
        "policy": _diagnostics.run_start_check,
        "pr": lambda: _poll.run_pr(args),
        "pulls": lambda: _poll.run_pulls(args),
        "waiting": lambda: _work.run_waiting(args),
        "work": lambda: _work.run_work(args),
        "models": lambda: models_cli.run(
            args, _common.clock_state_dir(args.state_dir), os.environ, time.time
        ),
        "pace": lambda: pace_cli.run(args, _common.clock_state_dir(args.state_dir), time.time()),
        "standards": lambda: standards_cli.run(
            args, _common.clock_state_dir(args.state_dir), time.time
        ),
        "dispatch": lambda: _spores.run_dispatch(args),
        "spore": lambda: _spores.run_spore(args),
        "job": lambda: _jobs.run_job_command(args),
        "watch": lambda: _watches.run_watch_command(args),
        "resources": lambda: resource_cli.run(args),
        "usage": lambda: usage_cli.run(args),
        "cleanup": lambda: cleanup_cli.run(args),
        "fork": lambda: fork_start.run(args, os.environ, sys.stdin.buffer),
        "sessions": lambda: terminal.run_sessions(args),
        "attach": lambda: terminal.run_attach(
            args, _sessions.start_for_attach, _sessions.fork_for_attach, _sessions.side_for_attach
        ),
        "cycle": lambda: _cycle.run_cycle(args),
        "restart": lambda: _restart.run_restart(args),
        "provider": lambda: _providers.run_provider(args),
    }
    if args.command in queries:
        return queries[args.command]()
    return 0
