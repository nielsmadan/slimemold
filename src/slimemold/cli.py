import argparse
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path


def _load_unregistered_modules() -> None:
    from slimemold.commands import (  # noqa: F401, PLC0415
        clock,
        cycle,
        providers,
        restart,
        sessions,
    )
    from slimemold.runtime import self_exit  # noqa: F401, PLC0415


def build_parser() -> argparse.ArgumentParser:
    _load_unregistered_modules()
    from slimemold.commands import (  # noqa: PLC0415
        cleanup_cli,
        clock_jobs,
        clock_service,
        common,
        diagnostics,
        init_cli,
        jobs,
        launch,
        models_cli,
        pace_cli,
        poll,
        resource_cli,
        self_install,
        spores,
        standards_cli,
        start,
        sync,
        usage_cli,
        watches,
        work,
    )
    from slimemold.fleet_cycle import cycle, restart  # noqa: PLC0415
    from slimemold.providers import provider_plan  # noqa: PLC0415
    from slimemold.sessions import fork_start, terminal  # noqa: PLC0415

    parser = argparse.ArgumentParser(prog="slimemold", description="Run a fleet of coding agents.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {common.BUILD.version}")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("exit", help="request graceful shutdown of the calling bound session")
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    init_cli.add_init(commands, config_home)
    sync.add_sync(commands, config_home)
    self_install.add_self(commands)
    launch.add_launch(commands)
    launch.add_integration(commands)
    start.add_start(commands)
    clock_service.add_clock(commands)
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
    spores.add_dispatch(commands)
    jobs.add_jobs(commands)
    watches.add_watches(commands)
    for module in (usage_cli, cleanup_cli, terminal, cycle, restart, fork_start):
        module.add_parsers(commands)
    resource_cli.add_parsers(commands, config_home)
    models_cli.add_parsers(commands, config_home)
    pace_cli.add_parsers(commands, config_home)
    standards_cli.add_parsers(commands, config_home)
    provider_plan.add_parsers(commands, config_home)
    poll.add_poll(commands, config_home)
    clock_jobs.add_digest(commands)
    work.add_waiting(commands)
    work.add_work(commands)
    _add_status_commands(commands)
    diagnostics.add_queries(commands)
    return parser


def _add_status_commands(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",
) -> None:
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


def run_passed_through(argv: Sequence[str]) -> int | None:
    match argv:
        case ["self", *rest]:
            from slimemold.commands import self_install  # noqa: PLC0415

            return self_install.run_self_argv(rest)
        case ["launch", *rest] if rest[:1] not in (["-h"], ["--help"]):
            from slimemold.commands import launch  # noqa: PLC0415

            return launch.run_launch_argv(rest)
        case ["resources", "disk", *rest]:
            from slimemold.commands import resource_disk  # noqa: PLC0415

            return resource_disk.run_disk_argv(rest)
        case _:
            return None


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    from slimemold.commands import models_cli, pace_cli, standards_cli  # noqa: PLC0415

    claim = args.command == "spore" and args.spore_action == "claim"
    if claim and args.retry is not None and args.attempt is None:
        parser.error("claim --retry requires --attempt")
    if args.command == "spore" and args.spore_action == "finish":
        if args.attempt is None and (args.summary is None or args.retry is not None):
            parser.error("spore finish requires --summary; --retry requires --attempt")
        if args.attempt is not None and args.summary is not None:
            parser.error("finish --attempt observes the spore's report; do not pass --summary")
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
        from slimemold.runtime.self_exit import request_exit  # noqa: PLC0415

        try:
            print(request_exit(os.environ))
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            print(f"slimemold exit: refused: {exc}", file=sys.stderr)
            return 1
    from slimemold.commands import (  # noqa: PLC0415
        cleanup_cli,
        clock,
        clock_jobs,
        clock_service,
        common,
        cycle,
        diagnostics,
        init_cli,
        jobs,
        launch,
        models_cli,
        pace_cli,
        poll,
        providers,
        resource_cli,
        restart,
        sessions,
        spores,
        standards_cli,
        start,
        sync,
        usage_cli,
        watches,
        work,
    )
    from slimemold.sessions import fork_start, terminal  # noqa: PLC0415

    if args.command in ("tick", "nudge", "poll"):
        return clock.clock_command(args)
    queries: dict[str, Callable[[], int]] = {
        "clock": lambda: clock_service.run_clock_cli(args),
        "init": partial(init_cli.run_init, args),
        "sync": partial(sync.run_sync, args),
        "integration": launch.run_integration,
        "start": partial(start.run_start, args),
        "health": partial(diagnostics.run_health, args),
        "log": partial(diagnostics.run_query, args),
        "status": partial(diagnostics.run_query, args),
        "trace": partial(diagnostics.run_query, args),
        "selfcheck": partial(diagnostics.run_selfcheck, args),
        "policy": diagnostics.run_start_check,
        "pr": lambda: poll.run_pr(args),
        "pulls": lambda: poll.run_pulls(args),
        "digest": lambda: clock_jobs.run_digest(args),
        "waiting": lambda: work.run_waiting(args),
        "work": lambda: work.run_work(args),
        "models": lambda: models_cli.run(
            args, common.clock_state_dir(args.state_dir), os.environ, time.time
        ),
        "pace": lambda: pace_cli.run(args, common.clock_state_dir(args.state_dir), time.time()),
        "standards": lambda: standards_cli.run(
            args, common.clock_state_dir(args.state_dir), time.time
        ),
        "dispatch": lambda: spores.run_dispatch(args),
        "spore": lambda: spores.run_spore(args),
        "job": lambda: jobs.run_job_command(args),
        "watch": lambda: watches.run_watch_command(args),
        "resources": lambda: resource_cli.run(args),
        "usage": lambda: usage_cli.run(args),
        "cleanup": lambda: cleanup_cli.run(args),
        "fork": lambda: fork_start.run(args, os.environ, sys.stdin.buffer),
        "sessions": lambda: terminal.run_sessions(args),
        "attach": lambda: terminal.run_attach(
            args, sessions.start_for_attach, sessions.fork_for_attach, sessions.side_for_attach
        ),
        "cycle": lambda: cycle.run_cycle(args),
        "restart": lambda: restart.run_restart(args),
        "provider": lambda: providers.run_provider(args),
    }
    if args.command in queries:
        return queries[args.command]()
    return 0
