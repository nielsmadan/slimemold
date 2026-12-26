import argparse
import contextlib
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
from slimemold.config.sync import load_settings
from slimemold.diagnostics.alerts import lock as alerts_lock
from slimemold.reviews import (
    waiting,
    work,
)
from slimemold.reviews.poll import load_settings as load_poll
from slimemold.runtime.events import STDOUT, printable, stamp
from slimemold.runtime.layout import load_agents
from slimemold.runtime.store import (
    FINISH_WAIT,
    NAME,
    STORE_ERRORS,
    record_observation,
)
from slimemold.sessions import terminal


def parse_rfc3339_offset(value: str) -> datetime:
    parsed = work.updated_time(value)
    if parsed is None:
        raise argparse.ArgumentTypeError("expected an RFC 3339 time with an offset or Z")
    return parsed


def add_waiting(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    parser = commands.add_parser(
        "waiting", help="put off or bring back items waiting for the maintainer"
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
    for command in (snooze, unsnooze):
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
        item = waiting.find_item(stored, key)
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


def run_waiting(args: argparse.Namespace) -> int:
    commands = {"snooze": run_waiting_snooze, "unsnooze": run_waiting_unsnooze}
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
