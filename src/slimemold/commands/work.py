import argparse
import contextlib
import fcntl
import json
import os
import sys
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from slimemold.commands import common as _common
from slimemold.commands import poll as _poll
from slimemold.commands import waiting_answer
from slimemold.config.sync import load_settings
from slimemold.diagnostics.alerts import lock as alerts_lock
from slimemold.reviews import waiting, waiting_answers, waiting_serve, work
from slimemold.reviews.poll import load_settings as load_poll
from slimemold.runtime.events import STDOUT, Sink, printable, stamp
from slimemold.runtime.layout import load_agents
from slimemold.runtime.store import (
    FINISH_WAIT,
    NAME,
    STORE_ERRORS,
    record_observation,
)
from slimemold.scheduler.clock_io import Services
from slimemold.sessions import terminal


def parse_rfc3339_offset(value: str) -> datetime:
    parsed = work.updated_time(value)
    if parsed is None:
        raise argparse.ArgumentTypeError("expected an RFC 3339 time with an offset or Z")
    return parsed


def add_waiting(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    parser = commands.add_parser(
        "waiting", help="refresh, serve or manage items waiting for the maintainer"
    )
    actions = parser.add_subparsers(dest="waiting_command", required=True)
    snooze = actions.add_parser(
        "snooze", help="put off one item waiting for the maintainer until a time"
    )
    snooze.add_argument("key", help="item key from the waiting list")
    snooze.add_argument(
        "--until",
        required=True,
        type=parse_rfc3339_offset,
        help="RFC 3339 time with an offset or Z (at most 7 days ahead)",
    )
    unsnooze = actions.add_parser("unsnooze", help="bring back a snoozed item")
    unsnooze.add_argument("key", help="item key from the waiting list")
    answer = actions.add_parser("answer", help="record a trial outcome with optional text on stdin")
    answer.add_argument("key", help="item key from the waiting list")
    outcome = answer.add_mutually_exclusive_group(required=True)
    outcome.add_argument(
        "--confirm",
        action="store_const",
        const="confirm",
        dest="outcome",
        help="record that the trial succeeded",
    )
    outcome.add_argument(
        "--error",
        action="store_const",
        const="error",
        dest="outcome",
        help="record that the trial failed",
    )
    refresh = actions.add_parser(
        "refresh", help="request a fresh waiting list and wait for the result"
    )
    collect = actions.add_parser(
        "collect", help="rebuild the waiting list from GitHub and the task source"
    )
    serve = actions.add_parser("serve", help="run a collector command when a refresh is requested")
    serve.add_argument(
        "--exit-with-parent",
        action="store_true",
        help="exit when the parent process is gone",
    )
    serve.add_argument("collector", nargs=argparse.REMAINDER, help="-- <command> [args...]")
    for command in (snooze, unsnooze, answer, refresh, collect, serve):
        command.add_argument(
            "--as-clock", action="store_true", help="use the clock's own config and state"
        )
        command.add_argument("--config", type=Path, help="poll config (interactive only)")
        command.add_argument("--state-dir", type=Path, help="clock state directory")


def add_work(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    parser = commands.add_parser("work", help="list what every permanent agent has open")
    parser.add_argument("--json", action="store_true", help="print one JSON document (always on)")
    parser.add_argument(
        "--as-clock", action="store_true", help="read the clock's own config and state"
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="sync config, with poll.toml, work.toml and pace.toml beside it (interactive only)",
    )
    parser.add_argument("--state-dir", type=Path, help="clock state directory")


def work_waiting(poll_config: Path, state_dir: Path) -> dict[str, object]:
    found = waiting.current(poll_config, state_dir, int(time.time()))
    return waiting.incomplete(waiting.NOT_CONFIGURED) if found is None else found


def note_waiting_history(state: Path, now: int, event: Mapping[str, object]) -> None:
    try:
        record_observation(state / NAME, now, event, FINISH_WAIT)
    except STORE_ERRORS as exc:
        _common.to_stderr(json.dumps(_common.error_event("waiting-snooze-history", exc)))


def waiting_error(event_name: str, key: str, exc: BaseException, now: int) -> int:
    STDOUT.write(
        stamp({"event": event_name, "status": "error", "key": key, "error": printable(exc)}, now)
    )
    return 1


def waiting_refused(key: str, reason: str, now: int) -> int:
    STDOUT.write(
        stamp({"event": "waiting-snooze", "status": "refused", "reason": reason, "key": key}, now)
    )
    return 1


def snooze_time_problem(until_dt: datetime, now: int) -> str | None:
    if int(until_dt.timestamp()) <= now:
        return "until-past"
    if until_dt > datetime.fromtimestamp(now + waiting.SNOOZE_MAX_SECONDS, UTC):
        return "until-too-far"
    return None


def apply_waiting_snooze(
    config: Path, state: Path, key: str, until_epoch: int, now: int
) -> waiting.Snooze | str:
    snooze_path = state / waiting.SNOOZES
    with alerts_lock(state / waiting.LOCK, wait=waiting.LOCK_WAIT):
        try:
            settings = load_poll(config)
            stored = None if settings is None else waiting.load(state / waiting.NAME)
        except (OSError, ValueError, RecursionError):
            settings, stored = None, None
        if settings is None or stored is None or stored.maintainer != settings.maintainer:
            return "list-unavailable"
        item = waiting.find_item(waiting.visible(stored, waiting_answers.load(state)), key)
        if item is None:
            return "unknown-key"
        try:
            before = waiting.load_snoozes(snooze_path)
        except waiting.SnoozeDamaged:
            before = ()
        entry = waiting.Snooze(
            item.kind,
            item.key,
            waiting.moment(until_epoch),
            waiting.moment(now),
            item.since,
            item.reason,
        )
        waiting.save_snoozes(snooze_path, waiting.with_snooze(before, entry))
        return entry


def run_waiting_snooze(args: argparse.Namespace) -> int:
    now = int(time.time())
    until_dt: datetime = args.until
    if (problem := snooze_time_problem(until_dt, now)) is not None:
        return waiting_refused(args.key, problem, now)
    try:
        paths = _common.clock_paths(args)
        state = paths.state_dir
        config = args.config or paths.config_home / "slimemold/poll.toml"
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        outcome = apply_waiting_snooze(config, state, args.key, int(until_dt.timestamp()), now)
    except (OSError, ValueError) as exc:
        return waiting_error("waiting-snooze", args.key, exc, now)
    if isinstance(outcome, str):
        return waiting_refused(args.key, outcome, now)
    event = stamp(
        {
            "event": "waiting-snooze",
            "status": "snoozed",
            "key": outcome.key,
            "until": outcome.until,
            "snoozed_at": outcome.snoozed_at,
        },
        now,
    )
    STDOUT.write(event)
    note_waiting_history(state, now, event)
    return 0


def run_waiting_unsnooze(args: argparse.Namespace) -> int:
    now = int(time.time())
    try:
        paths = _common.clock_paths(args)
        state = paths.state_dir
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
    except (OSError, ValueError) as exc:
        return waiting_error("waiting-unsnooze", args.key, exc, now)
    snooze_path = state / waiting.SNOOZES
    damaged = False
    try:
        with alerts_lock(state / waiting.LOCK, wait=waiting.LOCK_WAIT):
            try:
                before = waiting.load_snoozes(snooze_path)
            except waiting.SnoozeDamaged:
                before, damaged = (), True
            after, removed = waiting.without_snooze(before, args.key)
            if removed is not None or damaged:
                waiting.save_snoozes(snooze_path, after)
    except (OSError, ValueError) as exc:
        return waiting_error("waiting-unsnooze", args.key, exc, now)
    if removed is None:
        STDOUT.write(
            stamp({"event": "waiting-unsnooze", "status": "not-snoozed", "key": args.key}, now)
        )
        return 0
    event = stamp({"event": "waiting-unsnooze", "status": "unsnoozed", "key": removed.key}, now)
    STDOUT.write(event)
    note_waiting_history(state, now, event)
    return 0


def collector_running(state: Path) -> bool:
    try:
        fd = os.open(state / waiting.COLLECT_LOCK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def waiting_json(event: str, status: str, now: int, **extra: object) -> int:
    STDOUT.write(stamp({"event": event, "status": status, **extra}, now))
    return 0 if status in ("refreshed", "collected", "busy") else 1


def load_waiting_quiet(path: Path) -> waiting.Stored | None:
    try:
        return waiting.load(path)
    except ValueError:
        return None


def waiting_status_json(
    event: str, status: str, config: Path, state: Path, refreshed_epoch: int
) -> int:
    now = int(time.time())
    doc = waiting.current(config, state, now)
    if doc is None:
        return waiting_json(event, "refused", now, reason="not-configured")
    return waiting_json(
        event,
        status,
        now,
        refreshed_at=waiting.moment(refreshed_epoch),
        complete=doc["complete"],
        problems=doc["problems"],
    )


def refresh_done(config: Path, state: Path, maintainer: str, requested_at: float) -> int | None:
    stored = load_waiting_quiet(state / waiting.NAME)
    if (
        stored is None
        or stored.maintainer != maintainer
        or stored.collected_at is None
        or stored.collected_at < requested_at
    ):
        return None
    return waiting_status_json(
        "waiting-refresh", "refreshed", config, state, int(stored.collected_at)
    )


def wait_for_refresh(
    config: Path, state: Path, maintainer: str, req_path: Path, requested_at: float
) -> int:
    deadline = time.monotonic() + waiting.REFRESH_TIMEOUT
    idle_since: float | None = None
    while True:
        try:
            if (code := refresh_done(config, state, maintainer, requested_at)) is not None:
                return code
            queued, running = req_path.exists(), collector_running(state)
            if not queued and not running:
                code = refresh_done(config, state, maintainer, requested_at)
                return (
                    code
                    if code is not None
                    else waiting_json(
                        "waiting-refresh",
                        "error",
                        int(time.time()),
                        error="collector ended without updating the waiting list",
                    )
                )
        except OSError as exc:
            with contextlib.suppress(OSError):
                req_path.unlink(missing_ok=True)
            return waiting_json("waiting-refresh", "error", int(time.time()), error=printable(exc))
        mono = time.monotonic()
        idle_since = (
            (mono if idle_since is None else idle_since) if (queued and not running) else None
        )
        remaining = deadline - mono
        if (idle_since is not None and mono - idle_since >= waiting.PICKUP_TIMEOUT) or (
            remaining <= 0
        ):
            reason = "not-picked-up" if (queued and not running) else "still-running"
            if reason == "not-picked-up":
                with contextlib.suppress(OSError):
                    req_path.unlink(missing_ok=True)
            return waiting_json("waiting-refresh", "pending", int(time.time()), reason=reason)
        time.sleep(min(waiting.REFRESH_POLL, remaining))


def run_waiting_refresh(args: argparse.Namespace) -> int:
    try:
        paths = _common.clock_paths(args)
        config = args.config or paths.config_home / "slimemold/poll.toml"
        settings = load_poll(config)
        if settings is None:
            return waiting_json(
                "waiting-refresh", "refused", int(time.time()), reason="not-configured"
            )
        requested_at = time.time()
        req_path = waiting.write_request(waiting.ensure_requests_dir(paths.state_dir), requested_at)
    except (OSError, ValueError, RecursionError) as exc:
        return waiting_json("waiting-refresh", "error", int(time.time()), error=printable(exc))
    return wait_for_refresh(config, paths.state_dir, settings.maintainer, req_path, requested_at)


def run_waiting_collect(args: argparse.Namespace) -> int:
    try:
        paths = _common.clock_paths(args)
        if args.as_clock:
            with contextlib.suppress(OSError, ValueError):
                paths = _common.installed_paths(paths) or paths
        state = paths.state_dir
        config = args.config or paths.config_home / "slimemold/poll.toml"
        req_dir = waiting.ensure_requests_dir(state)
        lock = alerts_lock(state / waiting.COLLECT_LOCK, wait=waiting.COLLECT_LOCK_WAIT)
    except BlockingIOError:
        return waiting_json("waiting-collect", "busy", int(time.time()))
    except (OSError, ValueError) as exc:
        return waiting_json("waiting-collect", "error", int(time.time()), error=printable(exc))

    def record_ended(row: Mapping[str, object], _trigger: str | None = None) -> None:
        if row.get("event") == "waiting-snooze":
            note_waiting_history(state, int(time.time()), row)

    with lock:
        try:
            waiting.drain_requests(req_dir)
            started_at = time.time()
            settings = load_poll(config)
            if settings is None:
                return waiting_json(
                    "waiting-collect", "refused", int(time.time()), reason="not-configured"
                )
            deadline = time.monotonic() + waiting.COLLECT_DEADLINE
            delivery = _common.PollDelivery(
                settings, Services(paths.env), (), paths, args.as_clock, []
            )
            _poll.collect_waiting(
                config,
                delivery,
                Sink(emit=lambda _line: None, record=record_ended),
                deadline,
                started_at=started_at,
            )
        except (OSError, ValueError, RecursionError) as exc:
            return waiting_json("waiting-collect", "error", int(time.time()), error=printable(exc))
    return waiting_status_json("waiting-collect", "collected", config, state, int(started_at))


def run_waiting_serve(args: argparse.Namespace) -> int:
    command: list[str] = args.collector
    if command[:1] == ["--"]:
        command = command[1:]
    if not command or not command[0]:
        print("slimemold waiting serve: expected -- <command> [args...]", file=sys.stderr)
        return 2
    try:
        paths = _common.clock_paths(args)
    except (OSError, ValueError) as exc:
        print(f"slimemold waiting serve: {printable(exc)}", file=sys.stderr)
        return 2
    serve_fn = (
        waiting_serve.serve_with_parent
        if getattr(args, "exit_with_parent", False)
        else waiting_serve.serve
    )
    return serve_fn(paths.state_dir, command, paths.env, Path(sys.argv[0]).absolute())


def run_waiting(args: argparse.Namespace) -> int:
    if args.as_clock and (args.config is not None or args.state_dir is not None):
        print(
            "slimemold waiting: --as-clock uses installed policy and fixed config/state locations",
            file=sys.stderr,
        )
        return 1
    commands = {
        "snooze": run_waiting_snooze,
        "unsnooze": run_waiting_unsnooze,
        "answer": waiting_answer.run,
        "refresh": run_waiting_refresh,
        "collect": run_waiting_collect,
        "serve": run_waiting_serve,
    }
    return commands[args.waiting_command](args)


def run_work(args: argparse.Namespace) -> int:
    try:
        paths = _common.clock_paths(args)
        clock = None
        if args.as_clock:
            with contextlib.suppress(OSError, ValueError):
                clock = _common.installed_paths(paths)
        paths = clock or paths
        config = args.config or paths.config_home / "slimemold/config.toml"
        agents = load_agents(load_settings(config, account_home=paths.home).agents_dir)
    except (ValueError, OSError, RecursionError) as exc:
        print(f"slimemold work: {printable(exc)}", file=sys.stderr)
        return 1
    document = work.report(
        agents,
        config.parent,
        paths.state_dir,
        env=paths.env if args.as_clock else os.environ,
        task_env=paths.env,
        run=partial(terminal.command, env=paths.env) if args.as_clock else terminal.command,
        listing=partial(_poll.listed_pulls, config.with_name("poll.toml"), paths.state_dir),
        waiting=partial(work_waiting, config.with_name("poll.toml"), paths.state_dir),
        now=int(time.time()),
        clock_unseen=args.as_clock and clock is None,
    )
    print(json.dumps(document))
    return 0
