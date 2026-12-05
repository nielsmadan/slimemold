import argparse
import os
import sys
import time
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path

from slimemold import __version__
from slimemold.clock_io import Services, child_environment
from slimemold.journal import Journal
from slimemold.sync import load_settings, synchronize
from slimemold.tick import Dispatch, TickExpired, tick, watchdog


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="slimemold", description="Run a fleet of coding agents.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command")
    sync = commands.add_parser("sync", help="render agent launch config")
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    sync.add_argument("--config", type=Path, default=config_home / "slimemold" / "config.toml")
    clock = commands.add_parser("tick", help="preview due slots or dispatch one scheduler tick")
    clock.add_argument("--config", type=Path, default=config_home / "slimemold" / "config.toml")
    clock.add_argument(
        "--schedule", type=Path, help="use a standalone schedule instead of sync output"
    )
    clock.add_argument(
        "--as-clock",
        action="store_true",
        help="use the provisioned scheduler sender and configured recipient allowlist",
    )
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    clock.add_argument("--state-dir", type=Path, default=state_home / "slimemold" / "clock")
    clock.add_argument(
        "--apply", action="store_true", help="perform due operations; default is read-only"
    )
    return parser


def run_tick(args: argparse.Namespace) -> int:
    schedule: Path | None = args.schedule
    recipients = None
    if args.as_clock and schedule is not None:
        raise ValueError("--as-clock requires the configured schedule, not --schedule")
    if schedule is None:
        settings = load_settings(args.config)
        schedule = settings.schedule_file
        if schedule is None:
            raise ValueError("schedule_file is not configured")
        if args.as_clock:
            if not settings.clock_recipients:
                raise ValueError("--as-clock needs explicit clock_recipients")
            recipients = settings.clock_recipients
        config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        if (
            args.apply
            and (config_home / "bellhop/config.toml").resolve() != settings.bellhop_config.resolve()
        ):
            raise ValueError("bellhop_config does not match the current bellhop instance")
    dispatch = Dispatch(
        Journal(args.state_dir.absolute()), Services(child_environment(os.environ), recipients)
    )
    with watchdog() if args.apply else nullcontext():
        return tick(schedule, dispatch, time.time(), apply=args.apply)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "tick":
        try:
            return run_tick(args)
        except (ValueError, OSError, TickExpired) as exc:
            print(f"slimemold tick: alert: {exc}", file=sys.stderr)
            return 1
    if args.command == "sync":
        try:
            names = synchronize(load_settings(args.config))
        except (ValueError, OSError) as exc:
            print(f"slimemold sync: {exc}", file=sys.stderr)
            return 1
        print(f"Synced {len(names)} agents: {', '.join(names)}")
    return 0
