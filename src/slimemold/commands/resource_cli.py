import argparse
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

from slimemold.commands.resource_disk import (
    BUILDS_MUST_WAIT,
    DISK_HELP,
    DISK_SCHEMA_VERSION,
    GATE_HELP,
    add_disk_parser,
    build_gate,
    disk_document,
    disk_policy,
    disk_summary,
    show_disk,
    whole_number,
)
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
__all__ = [
    "BUILDS_MUST_WAIT",
    "DISK_HELP",
    "DISK_SCHEMA_VERSION",
    "GATE_HELP",
    "HISTORY",
    "add_disk_parser",
    "add_parsers",
    "build_gate",
    "change_case",
    "disk_document",
    "disk_policy",
    "disk_summary",
    "monitor_allowed",
    "recipients",
    "run",
    "sample_once",
    "show_disk",
    "whole_number",
]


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
