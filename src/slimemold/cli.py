import argparse
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from slimemold import __version__
from slimemold.clock_io import Services, child_environment
from slimemold.journal import Journal
from slimemold.self_exit import request_exit
from slimemold.service_policy import installed_recipients, service_home
from slimemold.sync import load_settings, synchronize
from slimemold.tick import Dispatch, TickExpired, tick


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="slimemold", description="Run a fleet of coding agents.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("exit", help="request graceful shutdown of the calling bound session")
    rollback = commands.add_parser(
        "prepare-rollback", help="verify pending Codex teardown before downgrading the clock"
    )
    rollback.add_argument("--state-dir", type=Path, required=True, help="clock journal directory")
    sync = commands.add_parser("sync", help="render agent launch config")
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    sync.add_argument("--config", type=Path, default=config_home / "slimemold" / "config.toml")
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
    return parser


def run_tick(args: argparse.Namespace) -> int:
    schedule: Path | None = args.schedule
    env = child_environment(os.environ)
    recipients = None
    home = service_home() if args.as_clock else Path.home()
    if args.as_clock:
        if args.config is not None or schedule is not None or args.state_dir is not None:
            raise ValueError("--as-clock uses installed policy and fixed config/state locations")
        env = {
            "HOME": str(home),
            "PATH": "/opt/bin:/opt/homebrew/bin:/usr/bin:/bin",
            "LANG": "en_US.UTF-8",
        }
        recipients = installed_recipients()
    config_home = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    state_home = Path(env.get("XDG_STATE_HOME") or home / ".local/state")
    state_dir = args.state_dir or state_home / "slimemold/clock"
    if schedule is None:
        settings = load_settings(
            args.config or config_home / "slimemold/config.toml", account_home=home
        )
        schedule = settings.schedule_file
        if schedule is None:
            raise ValueError("schedule_file is not configured")
        if recipients is not None:
            recipients = recipients & settings.clock_recipients
            if not recipients:
                raise ValueError("no configured clock_recipients allowed by installed policy")
        if (
            args.apply
            and (config_home / "bellhop/config.toml").resolve() != settings.bellhop_config.resolve()
        ):
            raise ValueError("bellhop_config does not match the current bellhop instance")
    dispatch = Dispatch(Journal(state_dir.absolute()), Services(env, recipients))
    return tick(schedule, dispatch, apply=args.apply)


def prepare_rollback(directory: Path) -> int:
    try:
        count = Journal(directory).prepare_rollback(os.environ)
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"slimemold prepare-rollback: {exc}", file=sys.stderr)
        return 1
    print(f"Prepared {count} Codex pending records for rollback")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "prepare-rollback":
        return prepare_rollback(args.state_dir)
    if args.command == "exit":
        try:
            print(request_exit(os.environ))
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            print(f"slimemold exit: refused: {exc}", file=sys.stderr)
            return 1
    if args.command == "tick":
        try:
            return run_tick(args)
        except (ValueError, OSError, TickExpired) as exc:
            print(
                json.dumps({"event": "tick", "status": "error", "error": str(exc)}), file=sys.stderr
            )
            return 1
    if args.command == "sync":
        try:
            names = synchronize(load_settings(args.config))
        except (ValueError, OSError) as exc:
            print(f"slimemold sync: {exc}", file=sys.stderr)
            return 1
        print(f"Synced {len(names)} agents: {', '.join(names)}")
    return 0
