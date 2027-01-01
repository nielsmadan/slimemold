import argparse
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path

from slimemold.config import recipient_list, service_policy
from slimemold.config.sync import load_settings
from slimemold.diagnostics import (
    resource_cases,
    resource_delivery,
    resource_history,
    resource_owners,
    resource_policy,
    resource_recorded_run,
)
from slimemold.runtime import resource_sample
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.launch_records import check_directory, clock_directory, state_home
from slimemold.runtime.self_exit import caller, processes
from slimemold.scheduler.tick import TickExpired, watchdog

HISTORY = "readings.sqlite3"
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


def add_parsers(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]", config_home: Path
) -> None:
    resources = commands.add_parser(
        "resources", help="sample machine resources and inspect findings"
    )
    actions = resources.add_subparsers(dest="resource_command", required=True)
    add_disk_parser(actions, config_home)
    sample = actions.add_parser("sample", help="record one minute reading")
    sample.add_argument(
        "--config",
        type=Path,
        help="resources.toml whose disk limits apply",
    )
    sample.set_defaults(default_config=config_home / "slimemold" / resource_policy.CONFIG)
    status = actions.add_parser("status", help="show current sustained findings and coverage")
    status.add_argument("--finding", help="show a finding and its recorded case history")
    history = actions.add_parser("history", help="read recent minute measurements")
    history.add_argument("--limit", type=int, default=60, help="maximum number of readings")
    history.add_argument("--since", type=int, help="earliest Unix timestamp")
    history.add_argument("--pid", type=int, help="show readings for this process number")
    inspect = actions.add_parser(
        "inspect", help="count descriptors and sockets for a sampled process"
    )
    register = actions.add_parser(
        "register-exclusive", help="record an exclusive child before its supervisor detaches"
    )
    for target in (inspect, register):
        target.add_argument("--boot", required=True, help="sample's boot identity")
        target.add_argument("--pid", type=int, required=True, help="sample's process number")
        target.add_argument(
            "--started-us", type=int, required=True, help="sample's process birth timestamp"
        )
    follow = actions.add_parser("follow", help="recheck a resource case as the configured monitor")
    follow.add_argument("finding", help="stable process finding ID")
    follow.add_argument("--disposition", choices=("exclusive", "adopted", "excluded", "unresolved"))
    follow.add_argument("--evidence", help="reference to the verified workload evidence")
    adopt = actions.add_parser(
        "adopt", help="record that the calling session has taken over a case"
    )
    adopt.add_argument("finding", help="stable process finding ID")
    defer = actions.add_parser("defer", help="schedule the next owner check for a finding")
    defer.add_argument("finding", help="stable finding ID")
    defer.add_argument("--until", type=int, required=True, help="Unix timestamp for the check")
    for action in (follow, adopt, inspect, register, defer):
        action.add_argument(
            "--json", action="store_true", help="print compact JSON (output is always JSON)"
        )
    for action in (sample, status, history):
        action.add_argument("--state-dir", type=Path, help="clock state directory")
        action.add_argument(
            "--json", action="store_true", help="print compact JSON (output is always JSON)"
        )


def disk_policy(config: Path) -> resource_policy.DiskPolicy | None:
    loaded = resource_policy.load(config)
    return loaded.disk if loaded is not None else None


def sample_once(clock: Path, bindings: Path, config: Path | None = None) -> str:
    directory = clock / "resources"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_directory(directory)
    descriptor = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy"
        disk_path: str | None = resource_sample.DEFAULT_DISK_PATH
        policy: resource_policy.DiskPolicy | None = None
        policy_issues: tuple[str, ...] = ()
        try:
            policy = disk_policy(config) if config is not None else None
        except (OSError, ValueError):
            disk_path, policy_issues = None, ("disk_policy_unavailable",)
        sample = resource_sample.collect(policy.path if policy else disk_path)
        sample = replace(sample, issues=(*sample.issues, *policy_issues))
        owners, issues = resource_owners.owners(sample, clock / "launches", bindings)
        path = directory / HISTORY
        if not resource_history.record(path, sample, owners, issues, policy):
            return "already-sampled"
        resource_cases.pin_owned(path, sample, owners, clock / "launches", bindings)
    finally:
        os.close(descriptor)
    return "recorded"


def change_case(args: argparse.Namespace) -> dict[str, object]:
    home = service_policy.service_home()
    clock = home / ".local/state/slimemold/clock"
    path = clock / "resources" / HISTORY
    bindings = binding_store({"HOME": str(home)})
    if args.resource_command == "register-exclusive":
        record = resource_recorded_run.register(
            path,
            (args.boot, args.pid, args.started_us),
            launch_dir=clock / "launches",
            bindings=bindings,
        )
        return {"evidence": record.id}
    who = caller(bindings, os.getpid(), processes())
    if args.resource_command == "adopt":
        sample = resource_sample.collect()
        owners, _ = resource_owners.owners(sample, clock / "launches", bindings)
        owner = owners.get(who.pid)
        if owner is None or owner[:2] != (who.agent, who.session):
            raise ValueError("the calling session's launch could not be verified")
        return resource_cases.adopt_case(path, args.finding, owner)
    if not monitor_allowed(home, who.agent):
        raise ValueError("the calling session is not the active configured resource monitor")
    if args.resource_command == "defer":
        return resource_delivery.schedule(path, args.finding, args.until, int(time.time()))
    return resource_cases.follow_case(
        path,
        args.finding,
        launch_dir=clock / "launches",
        bindings=bindings,
        disposition=args.disposition,
        evidence=args.evidence,
        authorize=lambda: (
            service_policy.installed_cleanup_monitor() == who.agent
            and monitor_allowed(home, who.agent)
            and caller(bindings, os.getpid(), processes()) == who
        ),
    )


def recipients(config_home: Path, home: Path) -> frozenset[str]:
    policy = service_policy.installed_policy()
    if service_policy.pause_decision(policy.pause_marker).decision != "allowed":
        return frozenset()
    config = config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=home)
    if settings.bellhop_config.resolve() != (config_home / "bellhop/config.toml").resolve():
        raise ValueError("bellhop_config does not match the current bellhop instance")
    return recipient_list.permitted(config, settings, policy)


def monitor_allowed(home: Path, agent: str) -> bool:
    config = home / ".config"
    return agent == resource_policy.load_monitor(
        config / "slimemold" / resource_policy.CONFIG
    ) and agent in recipients(config, home)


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


def run(args: argparse.Namespace) -> int:
    try:
        if args.resource_command == "disk":
            return show_disk(args)
        if args.resource_command == "inspect":
            descriptors = resource_sample.inspect_descriptors(args.boot, args.pid, args.started_us)
            print(json.dumps(asdict(descriptors), indent=None if args.json else 2))
            return 0
        if args.resource_command in ("adopt", "follow", "defer", "register-exclusive"):
            result_doc = change_case(args)
            print(json.dumps(result_doc, indent=None if args.json else 2, allow_nan=False))
            return 0
        state = state_home(os.environ)
        if state is None:
            raise ValueError("the state home must be an absolute path")
        clock = args.state_dir or clock_directory(state)
        path = clock / "resources" / HISTORY
        if args.resource_command == "sample":
            if args.config is not None and not args.config.exists():
                raise FileNotFoundError(f"{args.config}: no such file")
            with watchdog(20, "resource sample exceeded its 20-second deadline"):
                result = sample_once(
                    clock, binding_store(os.environ), args.config or args.default_config
                )
            if args.json:
                print(json.dumps({"status": result}))
            return 0
        if args.resource_command == "history":
            doc = resource_history.history(path, limit=args.limit, since=args.since, pid=args.pid)
        elif args.finding:
            ident = resource_cases.checked_id(args.finding)
            finding = resource_history.finding(path, ident)
            case = resource_cases.case_report(path, ident)
            if finding is None and case is None:
                raise ValueError(f"resource finding {ident} is unavailable")
            doc = {"finding": finding, "case": case}
        else:
            doc = resource_history.report(path)
        print(json.dumps(doc, indent=None if args.json else 2, allow_nan=False))
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError, TickExpired) as exc:
        print(f"slimemold resources: {exc}", file=sys.stderr)
        return 1
    return 0
