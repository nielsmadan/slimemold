import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from slimemold.diagnostics import resource_policy
from slimemold.runtime import resource_sample

DISK_SCHEMA_VERSION = 1
BUILDS_MUST_WAIT = 75
DISK_HELP = """\
Read free and available disk space now and apply the [disk] table of resources.toml.
"free" is space that can be written at once; "available" also counts what the system
can release, so it includes free."""
GATE_HELP = """\
build gate exit codes (--check-start, --check-running):
  0   the build may start, or keep running
  75  not enough disk space, or more builds than build_tiers: wait before starting,
      or stop the running build
  1   no answer: the reading or the configuration failed, macOS gave no available
      figure and it matters, or no build_tiers are set
On 1, or any other code, a build waiting to start should keep waiting, and a build
already running should keep going. Never stop an active build because a reading failed."""


def whole_number(minimum: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        value = int(text)
        if value < minimum:
            raise argparse.ArgumentTypeError(f"must be at least {minimum}")
        return value

    parse.__name__ = "whole number"
    return parse


def configure_disk_parser(disk: argparse.ArgumentParser, config_home: Path) -> None:
    default_config = config_home / "slimemold" / resource_policy.CONFIG
    gate = disk.add_mutually_exclusive_group()
    gate.add_argument("--check-start", action="store_true", help="may one more build start?")
    gate.add_argument("--check-running", action="store_true", help="may this build keep running?")
    disk.add_argument(
        "--running",
        type=whole_number(0),
        metavar="N",
        help="with --check-start: builds already running (default 0)",
    )
    disk.add_argument(
        "--slot",
        type=whole_number(1),
        metavar="N",
        help="with --check-running: this build's priority; 1 yields last (default 1)",
    )
    disk.add_argument(
        "--config",
        type=Path,
        help=f"resources.toml to read (default {default_config})",
    )
    disk.add_argument(
        "--json", action="store_true", help="print compact JSON (output is always JSON)"
    )
    disk.set_defaults(usage_error=disk.error, default_config=default_config)


def add_disk_parser(
    actions: "argparse._SubParsersAction[argparse.ArgumentParser]", config_home: Path
) -> None:
    disk = actions.add_parser(
        "disk",
        help="read disk space now and check whether builds may start or keep running",
        description=DISK_HELP,
        epilog=GATE_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    configure_disk_parser(disk, config_home)


def build_disk_parser(config_home: Path, *, exit_on_error: bool = True) -> argparse.ArgumentParser:
    disk = argparse.ArgumentParser(
        prog="slimemold resources disk",
        description=DISK_HELP,
        epilog=GATE_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        exit_on_error=exit_on_error,
    )
    configure_disk_parser(disk, config_home)
    return disk


def disk_policy(config: Path) -> resource_policy.DiskPolicy | None:
    loaded = resource_policy.load(config)
    return loaded.disk if loaded is not None else None


def disk_document(
    config: Path, at: int, *, required: bool
) -> tuple[dict[str, object], resource_policy.DiskRow | None, Exception | None]:
    document: dict[str, object] = {
        "schema_version": DISK_SCHEMA_VERSION,
        "path": None,
        "at": at,
        "total_bytes": None,
        "free_bytes": None,
        "available_bytes": None,
        "available_source": None,
        "available_known": False,
        "valid": False,
        "severity": None,
        "reason": None,
        "max_builds_to_start": None,
        "max_builds_to_keep_running": None,
        "thresholds": None,
    }
    try:
        if required and not config.exists():
            raise FileNotFoundError(f"{config}: no such file")
        policy = disk_policy(config)
    except (OSError, ValueError) as exc:
        return {**document, "reason": "disk_policy_unavailable"}, None, exc
    path = policy.path if policy else resource_sample.DEFAULT_DISK_PATH
    try:
        row = resource_policy.disk_row(resource_sample.read_disk(path), policy)
    except OSError as exc:
        return {**document, "path": path, "reason": "disk_unavailable"}, None, exc
    return {**document, **row, "valid": True}, row, None


def disk_summary(row: resource_policy.DiskRow) -> str:
    free, available, total = (
        f"{row[key] / resource_policy.GIB:.1f} GiB"
        for key in ("free_bytes", "available_bytes", "total_bytes")
    )
    if not row["available_known"]:
        available = "unknown"
    limits = row.get("thresholds")
    limited = limits is not None and (
        limits["free_floor_bytes"] is not None or limits["available_warning_bytes"] is not None
    )
    problem = {
        "free_floor": "critical: free space is below its floor",
        "available_low": "warning: available space is low",
        None: "no limit crossed" if limited else "no limits configured",
    }[row.get("reason")]
    start, keep = row.get("max_builds_to_start"), row.get("max_builds_to_keep_running")
    if limits is None or limits["build_tiers"] is None:
        builds = "no build tiers configured"
    else:
        starts = "unknown" if start is None else f"while fewer than {start} run"
        builds = (
            f"another may start: {starts}; may keep running: {'unknown' if keep is None else keep}"
        )
    return (
        f"{row['path']}: {free} free, {available} available, {total} total\n"
        f"Disk: {problem}\nBuilds: {builds}"
    )


def build_gate(
    row: resource_policy.DiskRow, *, running: int | None = None, slot: int = 1
) -> tuple[int, str]:
    thresholds = row.get("thresholds")
    tiers = thresholds["build_tiers"] if thresholds is not None else None
    if tiers is None:
        raise ValueError("no disk.build_tiers are configured, so builds cannot be checked")
    if running is not None:
        builds, answers = running + 1, ("start", "wait")
        limits = [(tier["start_free_bytes"], tier["start_available_bytes"]) for tier in tiers]
    else:
        builds, answers = slot, ("keep running", "stop")
        limits = [(tier["stop_free_bytes"], tier["stop_available_bytes"]) for tier in tiers]
    enough_free = builds <= len(tiers) and row["free_bytes"] >= limits[builds - 1][0]
    if enough_free and row["available_bytes"] >= limits[builds - 1][1]:
        return 0, f"Answer: {answers[0]}"
    if enough_free and not row["available_known"]:
        raise ValueError("macOS gave no available space, so builds cannot be checked")
    return BUILDS_MUST_WAIT, f"Answer: {answers[1]}"


def show_disk(args: argparse.Namespace) -> int:
    if args.running is not None and not args.check_start:
        args.usage_error("--running requires --check-start")
    if args.slot is not None and not args.check_running:
        args.usage_error("--slot requires --check-running")
    document, row, error = disk_document(
        args.config or args.default_config, int(time.time()), required=args.config is not None
    )
    if args.json:
        print(json.dumps(document, allow_nan=False))
    elif row is not None:
        print(disk_summary(row))
    if row is None:
        raise error or ValueError("disk space is unavailable")
    if not (args.check_start or args.check_running):
        return 0
    code, answer = (
        build_gate(row, running=args.running or 0)
        if args.check_start
        else build_gate(row, slot=args.slot or 1)
    )
    if not args.json:
        print(answer)
    return code


def run_disk_argv(argv: Sequence[str]) -> int | None:
    if "--" in argv:
        return None
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    parser = build_disk_parser(config_home, exit_on_error=False)
    try:
        args, unknown = parser.parse_known_args(argv)
    except argparse.ArgumentError:
        return None
    if unknown:
        return None
    try:
        return show_disk(args)
    except (OSError, ValueError) as exc:
        print(f"slimemold resources: {exc}", file=sys.stderr)
        return 1
