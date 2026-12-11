import argparse
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from functools import partial
from pathlib import Path

from slimemold import __version__
from slimemold.clock_io import ServiceError, Services, child_environment, inventory
from slimemold.events import STDOUT, Sink, render, stamp
from slimemold.health import DAY, JOBS, LABEL, document, launchd_state, unreadable
from slimemold.journal import BusyError, Journal, tick_lock
from slimemold.nudge import NudgeSettings, State, decide, members_from, message, restart_near
from slimemold.schedule import parse_schedule
from slimemold.self_exit import request_exit
from slimemold.selfcheck import attempt, config_parses, jobs_loaded, store_opens
from slimemold.selfcheck import document as selfcheck_document
from slimemold.service_policy import installed_recipients, service_home
from slimemold.store import NAME, STORE_ERRORS, Page, Run, new_run_id, recording, window
from slimemold.sync import load_settings, synchronize
from slimemold.tick import Dispatch, TickExpired, tick

PROBLEM_LIMIT = 20
CLOCK_ERRORS = (ValueError, OSError, TickExpired, ServiceError)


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
    health = commands.add_parser("health", help="report the health of the clock's jobs")
    health.add_argument("--json", action="store_true", help="print one JSON document (always on)")
    health.add_argument("--state-dir", type=Path, help="clock state directory to read")
    health.add_argument(
        "--launchd-label",
        default=LABEL,
        help="LaunchAgent that runs the clock, for its last exit status",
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
        "--launchd-label", default=LABEL, help="LaunchAgent that should be loaded"
    )
    return parser


def run_tick(args: argparse.Namespace) -> int:
    env = child_environment(os.environ)
    home = service_home() if args.as_clock else Path.home()
    if args.as_clock:
        if args.config is not None or args.schedule is not None or args.state_dir is not None:
            raise ValueError("--as-clock uses installed policy and fixed config/state locations")
        env = {
            "HOME": str(home),
            "PATH": "/opt/bin:/opt/homebrew/bin:/usr/bin:/bin",
            "LANG": "en_US.UTF-8",
        }
    state_home = Path(env.get("XDG_STATE_HOME") or home / ".local/state")
    state_dir = (args.state_dir or state_home / "slimemold/clock").absolute()
    plan = partial(tick_plan, args, env, home, state_dir)
    if not args.apply:
        return tick(*plan(), apply=False)
    with recorded(state_dir / NAME, "clock-tick", service=args.as_clock) as run, failing(run):
        schedule, dispatch = plan()
        run.exit = tick(schedule, dispatch, apply=True, sink=Sink(record=run.record))
    return 1 if run.failure else run.exit


def tick_plan(
    args: argparse.Namespace, env: dict[str, str], home: Path, state_dir: Path
) -> tuple[Path, Dispatch]:
    schedule: Path | None = args.schedule
    recipients = installed_recipients() if args.as_clock else None
    config_home = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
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
    return schedule, Dispatch(Journal(state_dir), Services(env, recipients))


def run_health(args: argparse.Namespace) -> int:
    now = int(time.time())
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    path = (args.state_dir or state_home / "slimemold/clock").absolute() / NAME
    try:
        page = window(path, now - DAY, JOBS) if history_exists(path) else None
    except STORE_ERRORS as exc:
        print(json.dumps(unreadable(now, __version__, f"{type(exc).__name__}: {exc}")))
        return 2
    if page is None:
        page, noted = Page([], [], 0), ["no run history yet"]
    else:
        noted = [f"history row {p.seq}: {p.message}" for p in page.problems[:PROBLEM_LIMIT]]
        if len(page.problems) > PROBLEM_LIMIT:
            noted.append(f"{len(page.problems) - PROBLEM_LIMIT} more unreadable history rows")
    launchd = launchd_state(args.launchd_label, os.getuid())
    report = document(page.records, now, __version__, launchd, noted)
    print(json.dumps(report))
    jobs = report["jobs"]
    return int(not all(job["healthy"] for job in jobs)) if isinstance(jobs, list) else 1


def run_selfcheck(args: argparse.Namespace) -> int:
    home = Path.home()
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    state_home = Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state")
    config = args.config or config_home / "slimemold/config.toml"
    store = (args.state_dir or state_home / "slimemold/clock").absolute() / NAME
    checks = [
        attempt("binary_starts", lambda: f"slimemold {__version__}"),
        attempt("config_parses", partial(config_parses, config, home)),
        attempt("store_opens", partial(store_opens, store)),
        attempt("jobs_loaded", partial(jobs_loaded, args.launchd_label, os.getuid())),
    ]
    print(json.dumps(selfcheck_document(checks, int(time.time()), __version__)))
    return int(not all(check["pass"] for check in checks))


def history_exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def report_store(run: Run) -> None:
    event = {"event": "store", "status": "error", "run_id": run.run_id, "error": run.failure}
    print(render(event, time.time()), file=sys.stderr)


def error_event(job: str, exc: Exception) -> dict[str, object]:
    command = job.removeprefix("clock-")
    return stamp({"event": command, "status": "error", "error": str(exc)}, time.time())


def to_stderr(line: str) -> None:
    print(line, file=sys.stderr)


@contextmanager
def failing(run: Run) -> Iterator[None]:
    try:
        yield
    except CLOCK_ERRORS as exc:
        run.exit = 1
        Sink(to_stderr, run.record).write(error_event(run.job, exc))


def recorded(path: Path, job: str, *, service: bool) -> AbstractContextManager[Run]:
    start = {"job": job, "version": __version__, "service": service, "pid": os.getpid()}
    return recording(path, start, new_run_id(), time.time, report_store)


def run_nudge(args: argparse.Namespace) -> int:
    env = child_environment(os.environ)
    home = service_home() if args.as_clock else Path.home()
    if args.as_clock:
        if args.config is not None or args.state_dir is not None:
            raise ValueError("--as-clock uses installed policy and fixed config/state locations")
        env = {
            "HOME": str(home),
            "PATH": "/opt/bin:/opt/homebrew/bin:/usr/bin:/bin",
            "LANG": "en_US.UTF-8",
        }
    state_home = Path(env.get("XDG_STATE_HOME") or home / ".local/state")
    state_dir = (args.state_dir or state_home / "slimemold/clock").absolute()
    if not args.apply:
        STDOUT.write(nudge_command(args, env, home, state_dir))
        return 0
    with recorded(state_dir / NAME, "clock-nudge", service=args.as_clock) as run, failing(run):
        Sink(record=run.record).write(nudge_command(args, env, home, state_dir))
    return 1 if run.failure else run.exit


def nudge_command(
    args: argparse.Namespace, env: dict[str, str], home: Path, state_dir: Path
) -> dict[str, object]:
    recipients = installed_recipients() if args.as_clock else None
    config_home = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    settings = load_settings(
        args.config or config_home / "slimemold/config.toml", account_home=home
    )
    if settings.nudge is None:
        return stamp({"event": "nudge", "status": "disabled"}, time.time())
    if recipients is not None:
        recipients = recipients & settings.clock_recipients
    services = Services(env, recipients)
    for member in settings.nudge.members:
        services.check_recipient(member)
    return nudge_once(settings.nudge, settings.schedule_file, services, state_dir, apply=args.apply)


def nudge_once(
    nudge: NudgeSettings,
    schedule: Path | None,
    services: Services,
    state_dir: Path,
    *,
    apply: bool,
) -> dict[str, object]:
    jobs, errors = parse_schedule(schedule.read_text() if schedule else "")
    if errors:
        raise ValueError(f"{schedule}: " + "; ".join(errors))
    path = state_dir / "nudge.json"
    now = time.time()
    try:
        with tick_lock(state_dir) if apply else contextlib.nullcontext():
            sessions = inventory(services.call("bellhop", "sessions"), "sessions")
            decision = decide(
                nudge,
                State.load(path),
                members_from(sessions, nudge.members),
                now,
                restarting=restart_near(jobs, nudge.members, now),
            )
            if apply and decision.target is not None:
                services.board("dm", decision.target, message(nudge))
            if apply:
                decision.state.save(path)
    except BusyError as exc:
        return stamp({"event": "nudge", "status": "busy-lock", "reason": str(exc)}, time.time())
    return stamp(
        {
            "event": "nudge",
            "status": decision.status,
            "target": decision.target,
            "apply": apply,
        },
        time.time(),
    )


def clock_command(args: argparse.Namespace) -> int:
    try:
        return run_tick(args) if args.command == "tick" else run_nudge(args)
    except CLOCK_ERRORS as exc:
        to_stderr(json.dumps(error_event(args.command, exc)))
        return 1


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
    if args.command in ("tick", "nudge"):
        return clock_command(args)
    reports = {"health": run_health, "selfcheck": run_selfcheck}
    if args.command in reports:
        return reports[args.command](args)
    if args.command == "sync":
        try:
            names = synchronize(load_settings(args.config))
        except (ValueError, OSError) as exc:
            print(f"slimemold sync: {exc}", file=sys.stderr)
            return 1
        print(f"Synced {len(names)} agents: {', '.join(names)}")
    return 0
