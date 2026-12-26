import argparse
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from uuid import uuid4

from slimemold import (
    __version__,
    accept_merges,
    alert_copies,
    antigravity_ends,
    attach_start,
    attempt_accept,
    attempt_close_nudge,
    attempt_drop,
    attempt_finish,
    attempt_origin,
    attempt_origin_claim,
    attempt_origin_finish,
    attempt_origin_idle,
    attempt_origin_shutdown,
    attempt_pulls,
    attempt_readiness,
    attempt_retire,
    attempt_shutdown,
    attempt_start,
    callboard_routes,
    clock_install,
    cycle,
    cycle_force,
    cycle_gate,
    cycle_record,
    cycle_request,
    cycle_request_start,
    cycle_shutdown,
    cycle_start,
    digest_rate_limits,
    digest_stalled,
    digest_tasks,
    dispatch_observation,
    dm_recovery,
    fork_attach,
    fork_start,
    launch_retention,
    leftover_alerts,
    leftover_coverage,
    pace,
    pace_cli,
    pace_config,
    pace_move,
    pace_notices,
    poll_idle,
    poll_memory,
    poll_stale,
    poll_stalled,
    poll_tasks,
    poll_updates,
    poll_worker,
    poll_worker_send,
    provider_out,
    provider_plan,
    provider_record,
    provider_return,
    provider_started,
    provider_switch,
    pull_list,
    queries,
    recipient_list,
    resource_cli,
    resource_delivery,
    restart,
    restart_record,
    reviewed_merges,
    service_policy,
    spore_levels,
    spore_list,
    spore_start,
    stale_pulls,
    stalled_probe,
    task_list,
    terminal,
    trace_links,
    triggers,
    updates,
    usage_cli,
    usage_config,
    waiting,
    work,
)
from slimemold import claims as pull_claims
from slimemold._build import ARCHIVED, build_of
from slimemold.alerts import (
    BATCH,
    CLEANUP_TIMEOUT,
    SEND_TIMEOUT,
    Alert,
    DamagedPosition,
    Retained,
    SenderConfigurationError,
    alerts,
    forced_alerts,
    load_position,
    load_room,
    reset_alert,
    save_position,
    send,
)
from slimemold.alerts import lock as alerts_lock
from slimemold.attempt_snapshot import read_snapshot, read_version
from slimemold.bindings import BINDINGS_FILE, binding_store
from slimemold.clock_io import (
    BOARD_SECONDS,
    CLOCK,
    JSON,
    ServiceError,
    Services,
    child_environment,
    inventory,
)
from slimemold.digest import (
    DigestSettings,
    Pending,
    Progress,
    Sources,
    draft,
    due,
    load_progress,
    save_progress,
)
from slimemold.digest import load_settings as load_digest
from slimemold.digest import read as read_notes
from slimemold.dispatch import (
    CallerEngine,
    LevelRequest,
    Request,
    read_brief,
    record_dispatch,
    transaction,
)
from slimemold.events import CYCLE_FORCED, STDOUT, Sink, printable, render, stamp
from slimemold.files import replace_file
from slimemold.github import TIMEOUT as GITHUB_TIMEOUT
from slimemold.github import (
    Requests,
    Unreachable,
    fetch,
    fetch_with_updates,
    review_requests,
    token_for,
)
from slimemold.health import DAY, JOBS, Launchd, Observations, document, launchd_state, unreadable
from slimemold.journal import BusyError, Journal, message_id, tick_lock
from slimemold.layout import load_agents, valid_name
from slimemold.leftover_inventory import inspect as leftover_sessions
from slimemold.leftover_sessions import companion, database_file
from slimemold.nudge import (
    NudgeSettings,
    State,
    decide,
    members_from,
    message,
    restart_near,
    trigger_id,
)
from slimemold.poll import Repo as PollRepo
from slimemold.poll import Settings as PollSettings
from slimemold.poll import (
    Snapshot,
    describe,
    resolve_cancelled,
    status_unread_line,
    survey,
    watched,
)
from slimemold.poll import load_settings as load_poll
from slimemold.poll_delivery import (
    DONE,
    FAILED,
    ROOM_FAULTS,
    TRIES,
    WAITING,
    Letter,
    letters,
    settled,
    stored,
    unknown,
    wake,
)
from slimemold.poll_delivery import batch as notice_batch
from slimemold.poll_memory import Memory, Notice, Reader, advance, told
from slimemold.restart_health import HOLD_LOOKBACK, read_restart_evidence
from slimemold.rules import skipped_rules, synchronize_rules
from slimemold.schedule import Job, Slot, parse_schedule
from slimemold.self_exit import Process, ancestors, caller, processes, request_exit
from slimemold.selfcheck import attempt, config_parses, jobs_loaded, store_opens
from slimemold.selfcheck import document as selfcheck_document
from slimemold.store import (
    FINISH_WAIT,
    NAME,
    STORE_ERRORS,
    Clock,
    Page,
    Run,
    connect,
    contended,
    events_after,
    finished_after,
    latest_seq,
    new_run_id,
    prune,
    record_observation,
    recording,
    window,
)
from slimemold.sync import Settings as SyncSettings
from slimemold.sync import load_settings, parse_settings
from slimemold.tick import JOB_ERRORS, Dispatch, TickExpired, Wait, choose, tick

PROBLEM_LIMIT = 20
RETENTION = 30 * DAY
PRUNE_RUNS = 200
BUILD = build_of(__version__, ARCHIVED)
CLOCK_ERRORS = (ValueError, OSError, TickExpired, ServiceError)
POLL_SECONDS = 45
POLL_SEND_SECONDS = 60
LOOK_SECONDS = 4
RESTART_WINDOW = "restart-window"
WORKER_SHARE = 0.25


def add_poll(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]", config_home: Path
) -> None:
    poll = commands.add_parser(
        "poll", help="tell agents what the fleet's pull requests and main branches call for"
    )
    poll.add_argument(
        "--as-clock",
        action="store_true",
        help="use the provisioned scheduler sender and configured recipient allowlist",
    )
    poll.add_argument(
        "--apply", action="store_true", help="remember and send; default previews what stands now"
    )
    poll.add_argument("--config", type=Path, help="poll config (interactive only)")
    pulls = commands.add_parser(
        "pulls", help="list the pull requests the poll last read, and what each waits for"
    )
    pulls.add_argument("--json", action="store_true", help="print one JSON document (always on)")
    pulls.add_argument(
        "--as-clock", action="store_true", help="read the clock's own config and state"
    )
    pulls.add_argument("--config", type=Path, help="poll config (interactive only)")
    pr = commands.add_parser("pr", help="say whose a pull request is, or that it rightly waits")
    actions = pr.add_subparsers(dest="pr_command", required=True)
    claim = actions.add_parser(
        "claim",
        help="record a pull request as the calling agent's, or as the calling dispatched "
        "worker's in a repository that has a lead",
    )
    park = actions.add_parser(
        "park", help="say why a pull request of the calling agent waits, so it is not called stale"
    )
    unpark = actions.add_parser(
        "unpark", help="end the parking of a pull request of the calling agent"
    )
    for command in (claim, park, unpark):
        command.add_argument("url", help="https://github.com/<owner>/<repo>/pull/<number>")
    claim.add_argument("--config", type=Path, default=config_home / "slimemold" / "poll.toml")
    park.add_argument(
        "--reason", required=True, help="what it waits for, in one line; cut at 200 characters"
    )
    for command in (poll, pulls, claim):
        command.add_argument("--state-dir", type=Path, help="clock state directory")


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


def add_dispatch(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    dispatch = commands.add_parser("dispatch", help="record a waiting spore request")
    dispatch.add_argument("--project", required=True, help="project name")
    dispatch.add_argument("--task", required=True, help="stable task key within the project")
    model = dispatch.add_mutually_exclusive_group(required=True)
    model.add_argument("--level", help="worker level in spores/levels.toml")
    model.add_argument("--profile", help="model profile when spores/levels.toml is absent")
    dispatch.add_argument(
        "--priority",
        choices=("normal", "high"),
        default="normal",
        help="allow a level dispatch when all available subscriptions are at slow or stop",
    )
    dispatch.add_argument("--brief", type=Path, required=True, help="UTF-8 task brief")
    dispatch.add_argument("--state-dir", type=Path, help="clock state directory")

    spore = commands.add_parser("spore", help="report on a dispatched task attempt")
    actions = spore.add_subparsers(dest="spore_action", required=True)
    start = actions.add_parser("start", help="advance startup for the calling lead's receipt")
    start.add_argument("--wait", action="store_true", help="advance until ready, failed, or held")
    start.add_argument("receipt", help="receipt returned by slimemold dispatch")
    answer = actions.add_parser("answer", help="answer the startup challenge from this session")
    answer.add_argument("attempt", help="attempt ID in the startup check")
    answer.add_argument("challenge", help="challenge in the startup check")
    drop = actions.add_parser("drop", help="record the dispatching lead's drop decision")
    drop.add_argument("attempt", help="exact dispatch attempt ID")
    drop.add_argument("--reason", required=True, help="reason for dropping the attempt")
    claim = actions.add_parser(
        "claim", help="record a pull request of this task as the calling attempt's"
    )
    claimed = claim.add_mutually_exclusive_group(required=True)
    claimed.add_argument("url", nargs="?", help="https://github.com/<owner>/<repo>/pull/<number>")
    claimed.add_argument("--attempt", help="ask an Antigravity worker, as the dispatching lead")
    claim.add_argument(
        "--retry", metavar="CHALLENGE", help="replace a settled or expired Antigravity exchange"
    )
    accept = actions.add_parser("accept", help="record the dispatching lead's checked result")
    accept.add_argument("attempt", help="exact dispatch attempt ID")
    accepted = accept.add_mutually_exclusive_group(required=True)
    accepted.add_argument(
        "--merged", action="append", metavar="PR_URL", help="repeat for every accepted PR"
    )
    accepted.add_argument(
        "--diagnosed",
        nargs=3,
        action="append",
        metavar=("ID", "RESULT", "SOURCE"),
        help="repeat for every checked finding",
    )
    finish = actions.add_parser("finish", help="report or verify completion of the task")
    outcome = finish.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--dropped", metavar="DECISION", help="lead's drop decision ID")
    outcome.add_argument(
        "--diagnosed",
        nargs=2,
        action="append",
        metavar=("ID", "RESULT"),
        help="repeat for every finding reported by the worker",
    )
    outcome.add_argument(
        "--merged",
        nargs=2,
        action="append",
        metavar=("URL", "SHA"),
        help="repeat for each accepted pull request and its full merge commit",
    )
    outcome.add_argument("--attempt", help="advance an Antigravity finish as the dispatching lead")
    finish.add_argument(
        "--retry", metavar="CHALLENGE", help="replace a failed Antigravity exchange"
    )
    finish.add_argument(
        "--summary", help="worker outcome summary including harness, provider and model"
    )
    close = actions.add_parser(
        "close",
        help="request and verify a spore's graceful exit",
        description=(
            "Request exit of a finished spore and verify it. For a configured Antigravity "
            "attempt the command itself types /quit once into the idle worker's terminal. "
            "Retry with the same receipt to check progress."
        ),
    )
    close.add_argument(
        "receipt", metavar="FINISH_RECEIPT", help="receipt returned by slimemold spore finish"
    )
    retire = actions.add_parser(
        "retire",
        help="request and verify exit of an unfinished spore",
        description=(
            "Record retirement for a pinned Codex, Pi or Claude attempt, or a configured Antigravity attempt, after readiness or terminal startup failure. Recording it blocks new finish, "
            "drop, acceptance and claim records. The running host or adapter must support "
            "retirement to queue the close. For a configured Antigravity attempt the command "
            "itself types /quit once into the idle worker's terminal. Retry with the same attempt "
            "ID to check progress."
        ),
    )
    retire.add_argument(
        "attempt",
        metavar="ATTEMPT_ID",
        help="pinned Codex, Pi or Claude, or configured Antigravity, dispatch attempt ID",
    )
    listed = actions.add_parser("list", help="list recorded dispatches and their outcomes")
    listed.add_argument("--json", action="store_true", help="print one JSON document (always on)")
    listed.add_argument("--state-dir", type=Path, help="clock state directory")


def add_sync(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]", config_home: Path
) -> None:
    sync = commands.add_parser("sync", help="render agent launch config")
    sync.add_argument("--config", type=Path, default=config_home / "slimemold" / "config.toml")
    sync.add_argument(
        "--rules-commit", metavar="OID", help="install only rules from this full local commit ID"
    )
    sync.add_argument(
        "--overwrite-rules", action="store_true", help="take repository versions over local edits"
    )


def add_queries(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    log = commands.add_parser("log", help="page through observed clock history, newest first")
    status = commands.add_parser(
        "status", help="show recent triggers and the latest trigger per agent"
    )
    trace = commands.add_parser("trace", help="follow a trigger through its recorded actions")
    trace.add_argument("id", help="trigger ID from status or log")
    for query in (status, trace, log):
        query.add_argument(
            "--json", action="store_true", help="print one JSON document (always on)"
        )
        query.add_argument("--state-dir", type=Path, help="clock state directory to read")
    status.add_argument(
        "--limit", type=int, default=queries.DEFAULT_LIMIT, help="recent triggers (1-200)"
    )
    log.add_argument(
        "--limit", type=int, default=queries.DEFAULT_LIMIT, help="entries per page (1-200)"
    )
    log.add_argument("--since", type=int, help="include observations from this Unix second onward")
    log.add_argument("--before", help="exclusive event ID from the previous page")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="slimemold", description="Run a fleet of coding agents.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {BUILD.version}")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("exit", help="request graceful shutdown of the calling bound session")
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    add_sync(commands, config_home)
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
    add_dispatch(commands)
    for module in (resource_cli, usage_cli, terminal, cycle, restart, fork_start):
        module.add_parsers(commands)
    pace_cli.add_parsers(commands, config_home)
    provider_plan.add_parsers(commands, config_home)
    add_poll(commands, config_home)
    add_waiting(commands)
    add_work(commands)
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
    add_queries(commands)
    return parser


@dataclass(frozen=True)
class ClockPaths:
    home: Path
    config_home: Path
    state_dir: Path
    env: dict[str, str]
    alert_command: object = None


def clock_paths(args: argparse.Namespace) -> ClockPaths:
    if args.as_clock:
        if any((args.config, getattr(args, "schedule", None), args.state_dir)):
            raise ValueError("--as-clock uses installed policy and fixed config/state locations")
        home = service_policy.service_home()
        env = {"HOME": str(home), "PATH": os.defpath, "LANG": "en_US.UTF-8"}
        alert_command = None
    else:
        home, env = service_policy.account_home(os.environ), child_environment(os.environ)
        alert_command = os.environ.get(clock_install.ALERT_COMMAND)
    config_home = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    state_home = Path(env.get("XDG_STATE_HOME") or home / ".local/state")
    return ClockPaths(
        home,
        config_home,
        (args.state_dir or state_home / "slimemold/clock").absolute(),
        env,
        alert_command,
    )


def service_paths(paths: ClockPaths) -> ClockPaths:
    return installed_paths(paths) or paths


def installed_paths(paths: ClockPaths) -> ClockPaths | None:
    installation = clock_install.discover(paths.home, os.getuid())
    if installation is None:
        return None
    env = {**paths.env, "PATH": clock_install.service_path(installation.path)}
    return replace(paths, env=env, alert_command=installation.alert_command)


def run_tick(
    args: argparse.Namespace,
    paths: ClockPaths,
    policy: service_policy.ClockPolicy | None,
    sink: Sink,
) -> int:
    config = (args.config or paths.config_home / "slimemold/config.toml").absolute()
    schedule: Path | None = args.schedule
    returned = 0
    settings: SyncSettings | None = None
    automatic: Mapping[str, int] = {}
    recipients: frozenset[str] | None = None if policy is None else frozenset()
    if schedule is None:
        settings = load_settings(config, account_home=paths.home)
        schedule = settings.schedule_file
        if schedule is None:
            raise ValueError("schedule_file is not configured")
        if policy is not None:
            recipients = recipient_list.permitted(config, settings, policy)
            if not recipients:
                raise ValueError("no configured clock_recipients allowed by installed policy")
        if (
            args.apply
            and (paths.config_home / "bellhop/config.toml").resolve()
            != settings.bellhop_config.resolve()
        ):
            raise ValueError("bellhop_config does not match the current bellhop instance")
    services = Services(paths.env, recipients, config.parent)
    if args.apply and settings is not None:
        returned, automatic = return_from_outage(paths, settings, services, config.parent, sink)
    dispatch = Dispatch(
        Journal(paths.state_dir),
        services,
        asked=partial(restart_record.open_slots, paths.state_dir),
        pacing=pace_notices.for_tick(config, paths.state_dir, services, settings),
        automatic=automatic,
    )
    return tick(schedule, dispatch, apply=args.apply, sink=sink) or returned


BACK_PROMPT = (
    "Your provider is back after an outage. You were not running because it was out. Consult your "
    "standing instructions, read your memory.md and state/current.md, and read the messages that "
    "waited for you. No new task is assigned by this notification."
)


def return_from_outage(
    paths: ClockPaths, settings: SyncSettings, services: Services, directory: Path, sink: Sink
) -> tuple[int, Mapping[str, int]]:
    def note(status: str, **more: object) -> None:
        sink.write(stamp({"event": "provider-return", "status": status, **more}, time.time()))

    def messages(names: Sequence[str]) -> dict[str, int]:
        try:
            return services.messages_waiting(names)
        except (ServiceError, ValueError, OSError):
            return {}

    tonight = None
    with contextlib.suppress(ValueError, OSError, RecursionError, OverflowError):
        pacing = pace_config.load_settings(directory / pace_config.CONFIG)
        tonight = pace_move.tonight(pacing, paths.state_dir, time.time(), sink)
    try:
        found = provider_return.put_back(
            directory, settings.bellhop_config, time.time, messages, tonight=tonight
        )
        if found is not None:
            left = found.after.moved.keys() | found.after.waiting.keys()
            before = found.before.moved.keys() | found.before.waiting.keys()
            providers = sorted(found.before.out.keys() - found.after.out.keys())
            status = "back" if providers else "finished"
            note(status, providers=providers, agents=sorted(before - left))
        due = provider_record.load(directory).returned
        failed = bool(due) and start_returned(paths, services, directory, due, note)
        return (counted_failure(directory) if failed else 0), pace_move.load(directory).asked
    except (provider_record.Busy, CycleBusy) as exc:
        note("busy", reason=str(exc))
        return 0, {}
    except (ServiceError, ValueError, OSError) as exc:
        note("error", error=printable(exc))
        return counted_failure(directory), {}


def counted_failure(directory: Path) -> int:
    try:
        return int(provider_return.first_failure(directory, time.time()))
    except (ValueError, OSError):
        return 1


def start_returned(
    paths: ClockPaths,
    services: Services,
    directory: Path,
    due: Sequence[str],
    note: Callable[..., None],
) -> bool:
    allowed = services.clock_recipients
    settled = {name for name in due if allowed is not None and name not in allowed}
    failed = False
    with cycle_lock(paths):
        for name, view in services.views([name for name in due if name not in settled]).items():
            if isinstance(view, str):
                note("error", target=name, error=view)
                failed = True
            elif view.live is not None:
                settled.add(name)
            else:
                key = f"provider-back:{name}:{int(time.time()) // provider_return.TRY_EVERY}"
                try:
                    services.request_start(
                        name, cause="provider back", key=key, prompt=BACK_PROMPT, within=30
                    )
                    note("starting", target=name)
                except (ServiceError, ValueError, OSError) as exc:
                    note("error", target=name, error=printable(exc))
                    failed = True
    if settled:
        provider_out.note_started(directory, settled)
    return failed


def run_query(args: argparse.Namespace) -> int:
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    path = (args.state_dir or state_home / "slimemold/clock") / NAME
    try:
        with queries.history(path) as db:
            if args.command == "status":
                report = triggers.status(db, args.limit)
            elif args.command == "trace":
                report, observed = triggers.trace(db, args.id)
            else:
                report = queries.log_page(db, args.limit, args.since, args.before)
        if args.command == "trace":
            data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
            report = trace_links.join(state_home, data_home, observed, report)
    except STORE_ERRORS as exc:
        code = exc.code if isinstance(exc, queries.QueryError) else "store_unreadable"
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "status": "error",
                    "warnings": [],
                    "error": {"code": code, "message": str(exc)},
                }
            )
        )
        return 2
    print(json.dumps({"schema_version": 1, "status": "ok", **report}))
    return 0


def launchd_evidence(explicit: str | None, home: Path, uid: int) -> Launchd:
    try:
        label = clock_install.launchd_label(explicit, home, uid)
    except (OSError, ValueError) as exc:
        return Launchd(None, warning=f"launchd evidence unavailable: {exc}")
    return launchd_state(label, uid)


def run_health(args: argparse.Namespace) -> int:
    now = int(time.time())
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    clock = (state_home / "slimemold/clock").absolute()
    path = (args.state_dir or clock).absolute() / NAME
    try:
        since = now - DAY
        page = (
            window(path, since, JOBS, events_since=since - HOLD_LOOKBACK)
            if history_exists(path)
            else None
        )
    except STORE_ERRORS as exc:
        print(json.dumps(unreadable(now, BUILD, f"{type(exc).__name__}: {exc}")))
        return 2
    if page is None:
        page, noted = Page([], [], 0), ["no run history yet"]
    else:
        noted = [f"history row {p.seq}: {p.message}" for p in page.problems[:PROBLEM_LIMIT]]
        if len(page.problems) > PROBLEM_LIMIT:
            noted.append(f"{len(page.problems) - PROBLEM_LIMIT} more unreadable history rows")
    home = service_policy.account_home(os.environ)
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    if link_warning := antigravity_ends.health_warning(config_home, home):
        noted.append(link_warning)
    launchd = launchd_evidence(args.launchd_label, home, os.getuid())
    restarts = read_restart_evidence(path.parent, now)
    decision = service_policy.installed_start_decision() if restarts.misses else None
    report = document(Observations(page.records, launchd, noted, restarts, decision), now, BUILD)
    if path.parent == clock:
        try:
            report["leftover_sessions"] = leftover_sessions(
                clock / "launches", state_home / BINDINGS_FILE, now
            )
        except Exception:  # noqa: BLE001
            report["leftover_sessions"] = {
                "status": "unavailable",
                "issues": ["observation_failed"],
                "findings": [],
            }
    print(json.dumps(report))
    jobs = report["jobs"]
    return int(not all(job["healthy"] for job in jobs)) if isinstance(jobs, list) else 1


def run_selfcheck(args: argparse.Namespace) -> int:
    home = service_policy.account_home(os.environ)
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    state_home = Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state")
    config = args.config or config_home / "slimemold/config.toml"
    store = (args.state_dir or state_home / "slimemold/clock").absolute() / NAME
    uid = os.getuid()

    def loaded() -> str:
        return jobs_loaded(clock_install.launchd_label(args.launchd_label, home, uid), uid)

    checks = [
        attempt("binary_starts", lambda: f"slimemold {BUILD.version}"),
        attempt("config_parses", partial(config_parses, config, home)),
        attempt("store_opens", partial(store_opens, store)),
        attempt("jobs_loaded", loaded),
    ]
    print(json.dumps(selfcheck_document(checks, int(time.time()), BUILD)))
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
    start = {"job": job, "version": BUILD.version, "service": service, "pid": os.getpid()}
    return recording(path, start, new_run_id(), Clock(), report_store)


def run_nudge(
    args: argparse.Namespace,
    paths: ClockPaths,
    policy: service_policy.ClockPolicy | None,
    sink: Sink,
) -> int:
    config = args.config or paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    if settings.nudge is None:
        sink.write(stamp({"event": "nudge", "status": "disabled"}, time.time()))
        return 0
    recipients = None if policy is None else recipient_list.permitted(config, settings, policy)
    services = Services(paths.env, recipients, config.absolute().parent)
    for member in settings.nudge.members:
        services.check_recipient(member)
    jobs = scheduled(settings.schedule_file)
    path = paths.state_dir / "nudge.json"
    try:
        with tick_lock(paths.state_dir) if args.apply else contextlib.nullcontext():
            event, state = nudge_once(
                settings.nudge,
                services,
                State.load(path),
                restarting=any_restarting(paths, jobs, settings.nudge.members, time.time()),
                apply=args.apply,
                attached_lookup=partial(attached_clients, binding_store(paths.env)),
            )
            sink.write(event, trigger_id(event, os.urandom(4).hex()))
            if args.apply:
                state.save(path)
    except BusyError as exc:
        busy = {"event": "nudge", "status": "busy-lock", "reason": str(exc)}
        sink.write(stamp(busy, time.time()))
    return 0


def scheduled(
    schedule: Path | None, read_text: Callable[[Path], str] = Path.read_text
) -> list[Job]:
    jobs, errors = parse_schedule(read_text(schedule) if schedule else "")
    if errors:
        raise ValueError(f"{schedule}: " + "; ".join(errors))
    return jobs


def any_restarting(
    paths: ClockPaths, jobs: Sequence[Job], agents: Sequence[str], now: float
) -> bool:
    return restart_near(jobs, agents, now) or any(
        restart_record.under_way(paths.state_dir, agent, now) for agent in agents
    )


def receipt(reply: Mapping[str, object]) -> str | None:
    sent = reply.get("message")
    try:
        return message_id(sent.get("id") if isinstance(sent, dict) else None)
    except ValueError:
        return None


def attached_clients(store: Path) -> tuple[frozenset[str], str | None]:
    try:
        bound = terminal.bound_sessions(store)
    except (OSError, ValueError, sqlite3.Error) as exc:
        return frozenset(), f"bindings unavailable: {printable(exc)}"
    return terminal.attached_agents(bound, terminal.command), None


def nudge_once(  # noqa: PLR0913
    nudge: NudgeSettings,
    services: Services,
    state: State,
    *,
    restarting: bool,
    apply: bool,
    attached_lookup: Callable[[], tuple[frozenset[str], str | None]],
) -> tuple[dict[str, object], State]:
    now = time.time()
    sessions = inventory(services.call("bellhop", "sessions"), "sessions")
    problems: list[str] = []

    def attached() -> frozenset[str]:
        found, problem = attached_lookup()
        problems.extend([problem] if problem else [])
        return found

    held = frozenset(member for member in nudge.members if services.provider_hold(member))
    decision = decide(
        nudge,
        state,
        members_from(sessions, nudge.members),
        now,
        restarting=restarting,
        attached=attached,
        held=held,
    )
    event = {
        "event": "nudge",
        "status": decision.status,
        "target": decision.target,
        "apply": apply,
        **({"attached_unknown": problems[0]} if problems else {}),
        **({"waiting_for_provider": sorted(held)} if held else {}),
    }
    if not apply or decision.target is None:
        return stamp(event, time.time()), decision.state
    reply = services.board("dm", decision.target, message(nudge))
    return stamp({**event, "message": receipt(reply)}, time.time()), decision.state


def report_pause(
    command: str, store: Path, decision: service_policy.StartDecision, *, apply: bool
) -> None:
    now = int(time.time())
    event = stamp(
        {
            "event": command,
            "status": "paused",
            "decision": decision.decision,
            "reason": decision.reason,
            "apply": apply,
        },
        now,
    )
    STDOUT.write(event)
    if apply:
        try:
            record_observation(store, now, event)
        except STORE_ERRORS as exc:
            to_stderr(json.dumps(error_event("pause-history", exc)))


type ClockCommand = Callable[
    [argparse.Namespace, ClockPaths, service_policy.ClockPolicy | None, Sink], int
]


def service_usage(paths: ClockPaths) -> None:
    config = paths.config_home / "slimemold"
    usage_cli.schedule_refresh(
        config / usage_config.CONFIG, paths.state_dir, home=paths.home, env=paths.env
    )
    try:
        pacing = pace_config.load_settings(config / pace_config.CONFIG)
        if pacing is not None:
            pace.refresh(
                paths.state_dir,
                pacing,
                paths.env,
                time.time,
                report=lambda exc: to_stderr(json.dumps(error_event("pace", exc))),
            )
            if pacing.move is not None:
                now = time.time()
                items = pace.standings(paths.state_dir, pacing, now)
                full = pace_move.full(items, now)
                pace_move.clear_changed(
                    config, {name for name, item in items.items() if item.known}, full
                )
                automatic_outages(paths, full, STDOUT)
    except (OSError, ValueError, RecursionError) as exc:
        to_stderr(json.dumps(error_event("pace", exc)))


def run_clock(args: argparse.Namespace) -> int:
    paths = clock_paths(args)
    store = paths.state_dir / NAME
    policy: service_policy.ClockPolicy | None = None
    policy_error = None
    install_error = None
    if args.as_clock:
        try:
            policy = service_policy.installed_policy()
        except service_policy.POLICY_ERRORS as exc:
            policy_error = exc
        else:
            decision = service_policy.pause_decision(policy.pause_marker)
            if decision.decision != "allowed":
                report_pause(args.command, store, decision, apply=args.apply)
                if decision.decision == "paused" and args.command == "tick" and args.apply:
                    serve_cycle_request(policy, store)
                return 0
        try:
            paths = service_paths(paths)
        except (OSError, ValueError) as exc:
            install_error = exc

    faults: list[Alert] = []
    commands: dict[str, ClockCommand] = {
        "tick": run_tick,
        "nudge": run_nudge,
        "poll": partial(run_poll_job, faults=faults),
    }
    command = commands[args.command]

    def execute(sink: Sink) -> int:
        if policy_error is not None:
            raise policy_error
        if install_error is not None:
            raise install_error
        if args.apply and policy is not None:
            if args.command == "tick":
                start_after_request(policy, paths, sink, faults)
            elif args.command == "nudge":
                recover_direct_messages(paths, policy, sink)
        return command(args, paths, policy, sink)

    if not args.apply:
        return execute(STDOUT)
    with recorded(store, f"clock-{args.command}", service=args.as_clock) as run, failing(run):
        run.exit = execute(Sink(record=run.record))
    if (
        args.as_clock
        and args.command == "tick"
        and not run.failure
        and install_error is None
        and policy_error is None
    ):
        service_usage(paths)
    if args.as_clock and args.command == "nudge" and not run.failure and install_error is None:
        now = int(time.time())
        before = now - RETENTION
        reconcile_antigravity_ends(paths, args.config, now)
        prune_history(store, before)
        prune_launches(paths.state_dir / "launches", before)
        send_alerts(paths, store, faults)
        if policy_error is None:
            send_digest(paths, datetime.now())
            deliver_resource_findings(paths)
        deliver_close_nudges(paths)
    copy_faults(
        paths,
        faults,
        lambda row: to_stderr(render(row, time.time())),
        as_clock=args.as_clock,
    )
    return 1 if run.failure else run.exit


def recover_direct_messages(
    paths: ClockPaths, policy: service_policy.ClockPolicy, sink: Sink
) -> None:
    config = paths.config_home / "slimemold/config.toml"

    def settings() -> SyncSettings:
        sync = parse_settings(config, dm_recovery.read_regular(config), account_home=paths.home)
        if (paths.config_home / "bellhop/config.toml").resolve() != sync.bellhop_config.resolve():
            raise ValueError("bellhop_config does not match the current bellhop instance")
        return sync

    try:
        allowed = recipient_list.permitted(config, settings(), policy)
    except recipient_list.Damaged:
        raise
    except (OSError, ValueError):
        sink.write(
            stamp(
                {
                    "event": dm_recovery.EVENT,
                    "status": "skipped",
                    "reason": "recovery recipient list unavailable",
                },
                time.time(),
            )
        )
        return
    if not allowed:
        return

    def gate(agent: str) -> str | None:
        sync = settings()
        reason = clock_send_gate(
            config,
            agent,
            recipient_list.listed(config, sync),
            scheduled(sync.schedule_file, dm_recovery.read_regular),
            as_clock=True,
        )
        if reason is not None:
            return reason
        pending = Journal(paths.state_dir).pending_restarts(
            agent, read_text=dm_recovery.read_regular
        )
        return "pending-restart" if next(pending, None) is not None else None

    allowed -= provider_record.load(config.parent).waiting.keys()
    dm_recovery.recover(
        paths.state_dir, Services(paths.env, allowed, config.parent), allowed, gate, sink
    )


def deliver_resource_findings(paths: ClockPaths) -> None:
    try:
        if not (paths.config_home / "slimemold/resources.toml").exists():
            return
        recipients = partial(resource_cli.recipients, paths.config_home, paths.home)
        services = Services(paths.env, recipients(), paths.config_home / "slimemold")
        resource_delivery.deliver(
            paths.config_home,
            paths.state_dir,
            services,
            int(time.time()),
            allowed=lambda name: name in recipients() and services.provider_hold(name) is None,
        )
    except (OSError, ValueError, ServiceError, sqlite3.Error) as exc:
        to_stderr(json.dumps(error_event("resources-delivery", exc)))


def send_digest(paths: ClockPaths, now: datetime) -> None:
    try:
        with alerts_lock(paths.state_dir / "digest.lock"):
            deliver_digest(paths, now)
    except BlockingIOError:
        return
    except (*STORE_ERRORS, subprocess.SubprocessError, RuntimeError) as exc:
        to_stderr(json.dumps(error_event("digest", exc)))


def listed_updates(paths: ClockPaths) -> dict[str, updates.Entry]:
    try:
        enabled = updates.load_settings(paths.config_home / "slimemold" / updates.NAME)
    except (OSError, ValueError):
        return {}
    return updates.load(paths.state_dir / updates.LIST, enabled) if enabled else {}


def listed_merges(paths: ClockPaths) -> tuple[str | None, dict[str, reviewed_merges.Repository]]:
    try:
        label = reviewed_merges.load_label(paths.config_home / "slimemold" / reviewed_merges.CONFIG)
        return label, reviewed_merges.load(paths.state_dir / reviewed_merges.LIST) if label else {}
    except (OSError, ValueError) as exc:
        to_stderr(json.dumps(error_event("reviewed-merges", exc)))
        return None, {}


def listed_standing(paths: ClockPaths) -> tuple[stale_pulls.Standing, ...] | None:
    try:
        found = stale_inputs(paths.config_home / "slimemold/poll.toml", paths.state_dir)
    except (OSError, ValueError) as exc:
        to_stderr(json.dumps(error_event("stale-pulls", exc)))
        return None
    if found is None:
        return ()
    return stale_pulls.standing(found.settings, found.stored, found.parked, found.quiet_days)


def listed_waiting(paths: ClockPaths, now: datetime) -> dict[str, object] | None:
    config = paths.config_home / "slimemold/poll.toml"
    return waiting.current(config, paths.state_dir, int(now.timestamp()))


def outage_line(paths: ClockPaths, now: datetime) -> str | None:
    directory = paths.config_home / "slimemold"
    try:
        record = provider_record.load(directory)
    except ValueError:
        return "provider-out.json is unreadable, so no agent can start."
    outage = provider_plan.outage_summary(record, now.timestamp())
    try:
        nightly = pace_move.load(directory).summary()
    except ValueError:
        nightly = "The nightly move record is unreadable."
    return "\n".join(line for line in (outage, nightly) if line) or None


def warn_ignored_digest(config_path: Path, settings: DigestSettings, old: Path) -> None:
    if settings.ignored_keys:
        ignored_keys = {
            "event": "digest",
            "status": "old-key-ignored",
            "file": config_path.name,
            "keys": list(settings.ignored_keys),
        }
        to_stderr(render(ignored_keys, time.time()))
    if settings.tasks and old.exists(follow_symlinks=False):
        ignored = {"event": "digest", "status": "old-task-file-ignored", "file": old.name}
        to_stderr(render(ignored, time.time()))


def send_digest_part(paths: ClockPaths, room: str, key: str, text: str) -> bool:
    try:
        send(room, Alert(key, text, 0), paths.env, command=paths.alert_command)
    except Retained as exc:
        kept = {"event": "digest", "status": exc.status, "key": key, "error": str(exc)}
        to_stderr(render(kept, time.time()))
        return exc.status != "undeliverable"
    return True


def deliver_digest(paths: ClockPaths, now: datetime) -> None:
    state = paths.state_dir / "digest.json"
    config_path = paths.config_home / "slimemold/digest.toml"
    settings = load_digest(config_path, paths.home)
    if settings is None:
        state.unlink(missing_ok=True)
        return
    progress = load_progress(state)
    memory = paths.state_dir / digest_tasks.STATE
    fence = paths.state_dir / digest_tasks.DAY
    today = f"{now:%Y-%m-%d}"
    try:
        reserved = digest_tasks.reserved_day(fence)
    except (OSError, ValueError):
        if progress is None or progress.pending is None:
            raise ValueError(
                "unreadable digest task day; restore it before building a digest"
            ) from None
        reserved = max(today, progress.pending.date)
    if progress is None or progress.pending is None:
        if reserved and reserved >= today and (progress is None or progress.sent != today):
            return
        building = due(settings, progress or Progress(None, {}), now)
        old = paths.config_home / "slimemold" / digest_tasks.CONFIG
        if building:
            warn_ignored_digest(config_path, settings, old)
        tasks = digest_tasks.prepare(
            settings.tasks or old,
            memory,
            paths.env,
            today if building else None,
            initialized=reserved is not None,
        )
        label, merges = listed_merges(paths) if building else (None, {})
        recovery_notices: tuple[str, ...] = ()
        recovery_seen: tuple[str, ...] = ()
        if building:
            now_seconds = int(now.timestamp())
            seen = progress.seen.get(dm_recovery.DIGEST_SEEN, ()) if progress else ()
            recovery_notices, recovery_seen = dm_recovery.digest_notices(
                paths.state_dir / NAME, now_seconds - RETENTION, now_seconds, seen
            )
        drafted = draft(
            settings,
            progress,
            Sources(
                {name: read_notes(file) for name, file in settings.next},
                listed_updates(paths),
                label,
                merges,
                tasks,
                rate_limited=(
                    digest_rate_limits.observe(settings.rate_limit_sessions, paths.env)
                    if building and settings.rate_limit_sessions
                    else ()
                ),
                standing=listed_standing(paths) if building else (),
                waiting=listed_waiting(paths, now) if building else None,
                outage=outage_line(paths, now) if building else None,
                recovery_notices=recovery_notices,
                recovery_seen=recovery_seen,
                stalled=(
                    digest_stalled.listed(
                        paths.config_home / "slimemold",
                        paths.state_dir,
                        paths.env,
                        now,
                    )
                    if building
                    else ()
                ),
            ),
            now,
        )
        if drafted != progress:
            save_progress(state, drafted)
        progress = drafted
    pending = progress.pending
    if pending is None:
        return
    # A saved message may retry its key. A new message must never reuse that key.
    through = max(today, pending.date)
    if (reserved is None or reserved < through) and (
        reserved or pending.task_batch or memory.exists()
    ):
        replace_file(fence, through + "\n", durable=True)
    key = f"slimemold-digest-{pending.date}{pending.key_suffix}"
    delivered = send_digest_part(paths, pending.room, key, pending.text)
    if pending.follow_up is not None:
        follow_up = Pending(
            pending.date,
            pending.room,
            pending.follow_up,
            pending.seen,
            pending.task_batch,
            key_suffix="-report",
        )
        save_progress(state, Progress(progress.sent, progress.seen, follow_up))
        key = f"slimemold-digest-{pending.date}-report"
        delivered = send_digest_part(paths, pending.room, key, pending.follow_up)
    if pending.task_batch and not digest_tasks.settle(
        memory, pending.task_batch, delivered=delivered
    ):
        to_stderr(json.dumps({"event": "digest", "status": "task-memory-unreadable", "key": key}))
    reported = pending.seen if delivered else progress.seen
    save_progress(state, Progress(today, reported))


def deliver_close_nudges(paths: ClockPaths) -> None:
    if service_policy.installed_start_decision().decision != "allowed":
        return
    deadline = time.monotonic() + attempt_close_nudge.STEP_TIMEOUT

    def call(args: tuple[str, ...]) -> JSON:
        remaining = max(0.1, min(12.0, deadline - time.monotonic()))
        return attempt_readiness.session_command(args, env=paths.env, timeout=remaining)

    def log(message: str) -> None:
        to_stderr(json.dumps({"event": "close-nudge", "status": "error", "error": message}))

    try:
        attempt_close_nudge.nudge_pending_closes(
            paths.state_dir,
            call,
            timeout=attempt_close_nudge.STEP_TIMEOUT,
            log=log,
        )
    except (*STORE_ERRORS, subprocess.SubprocessError, RuntimeError) as exc:
        to_stderr(json.dumps(error_event("close-nudge", exc)))


def send_alerts(paths: ClockPaths, store: Path, faults: list[Alert]) -> None:
    try:
        with alerts_lock(paths.state_dir / "alerts.lock"):
            deliver_alerts(paths, store, faults)
    except BlockingIOError:
        return
    except (*STORE_ERRORS, subprocess.SubprocessError, RuntimeError) as exc:
        to_stderr(json.dumps(error_event("alert", exc)))


def alert_time_left(deadline: float) -> float:
    return deadline - time.monotonic() - CLEANUP_TIMEOUT


def deliver_one_alert(paths: ClockPaths, room: str, alert: Alert, *, timeout: float) -> None:
    try:
        send(room, alert, paths.env, timeout=timeout, command=paths.alert_command)
    except Retained as exc:
        kept = {"event": "alert", "status": exc.status, "key": alert.key, "error": str(exc)}
        to_stderr(render(kept, time.time()))


def deliver_alerts(paths: ClockPaths, store: Path, faults: list[Alert]) -> None:
    deadline = time.monotonic() + BATCH * (SEND_TIMEOUT + CLEANUP_TIMEOUT)
    position = paths.state_dir / "alerts.json"
    room = load_room(paths.config_home / "slimemold/alerts.toml")
    if room is None:
        position.unlink(missing_ok=True)
        return
    try:
        after = load_position(position)
    except DamagedPosition as exc:
        top = latest_seq(store)
        alert = reset_alert(exc.key, top)
        faults.append(alert)
        deliver_one_alert(paths, room, alert, timeout=alert_time_left(deadline))
        save_position(position, top)
        return
    if after is None:
        save_position(position, latest_seq(store))
        deliver_pace_alerts(paths, room, BATCH, deadline)
        return
    top = latest_seq(store)
    page = finished_after(store, after)
    forced = forced_alerts(events_after(store, after, CYCLE_FORCED))
    due = sorted(
        (alert for alert in [*alerts(page, after), *forced] if alert.through <= top),
        key=lambda alert: alert.through,
    )
    faults.extend(due)
    for alert in due[:BATCH]:
        timeout = alert_time_left(deadline)
        if timeout <= 0:
            return
        deliver_one_alert(paths, room, alert, timeout=timeout)
        save_position(position, alert.through)
    if alert_time_left(deadline) <= 0:
        return
    seen = [r.seq for r in page.records if r.entry.kind == "run-finish" and r.seq <= top]
    end = max([after, *seen, *(alert.through for alert in due)])
    if len(due) <= BATCH and end > after:
        save_position(position, end)
    if len(due) < BATCH:
        slots = deliver_pace_alerts(paths, room, BATCH - len(due), deadline)
        if slots:
            deliver_leftover_alerts(paths, room, slots, deadline, faults)


def deliver_pace_alerts(paths: ClockPaths, room: str, slots: int, deadline: float) -> int:
    try:
        pending = pace.pending(
            paths.config_home / "slimemold" / pace_config.CONFIG, paths.state_dir, time.time()
        )
        for alert in pending[:slots]:
            timeout = alert_time_left(deadline)
            if timeout <= 0:
                return 0
            deliver_one_alert(paths, room, alert, timeout=timeout)
            pace.delivered(paths.state_dir, alert)
            slots -= 1
    except (OSError, ValueError, RecursionError) as exc:
        to_stderr(json.dumps(error_event("pace", exc)))
    return slots


def deliver_leftover_alerts(
    paths: ClockPaths, room: str, slots: int, deadline: float, faults: list[Alert]
) -> None:
    if not leftover_alerts.enabled(paths.config_home / "slimemold" / leftover_alerts.CONFIG):
        return
    if service_policy.installed_start_decision().decision != "allowed":
        return
    timeout = min(leftover_alerts.SCAN_TIMEOUT, alert_time_left(deadline))
    if timeout <= 0:
        return
    try:
        report = leftover_alerts.observe(
            paths.state_dir / "launches", binding_store(paths.env), paths.env, timeout
        )
        candidates = leftover_alerts.complete_alerts(report)
    except (leftover_alerts.ScanUnavailable, ValueError) as exc:
        to_stderr(json.dumps(error_event("alert", exc)))
        issue = (
            exc.issue if isinstance(exc, leftover_alerts.ScanUnavailable) else "observation_invalid"
        )
        report = {"status": "unavailable", "issues": [issue]}
        candidates = None
    deliver_leftover_coverage(
        paths, room, report, deadline, faults, complete=candidates is not None
    )
    if candidates is None:
        return
    state = paths.state_dir / leftover_alerts.STATE
    handled = leftover_alerts.load_handled(state)
    new = [candidate for candidate in candidates if candidate.key not in handled]
    faults.extend(new)
    for alert in new[:slots]:
        if len(handled) >= leftover_alerts.MAX_KEYS:
            raise ValueError("leftover alert state is full; kept existing keys")
        if service_policy.installed_start_decision().decision != "allowed":
            return
        timeout = alert_time_left(deadline)
        if timeout <= 0:
            return
        deliver_one_alert(paths, room, alert, timeout=timeout)
        handled.add(alert.key)
        leftover_alerts.save_handled(state, handled)


def deliver_leftover_coverage(  # noqa: PLR0913
    paths: ClockPaths,
    room: str,
    report: object,
    deadline: float,
    faults: list[Alert],
    *,
    complete: bool,
) -> None:
    try:
        if not leftover_alerts.enabled(paths.config_home / "slimemold" / leftover_coverage.CONFIG):
            return
        state = paths.state_dir / leftover_coverage.STATE
        episode = leftover_coverage.load(state)
        if complete:
            if episode is not None:
                leftover_coverage.save(state, None)
            return
        try:
            observation = leftover_coverage.incomplete(report)
        except ValueError as exc:
            to_stderr(json.dumps(error_event("leftover-coverage-alert", exc)))
            observation = leftover_coverage.Incomplete("unavailable", ("observation_invalid",))
        now = int(time.time())
        observed = (
            leftover_coverage.Episode(now, now, uuid4().hex)
            if episode is None
            else leftover_coverage.advance(episode, now)
        )
        if observed != episode:
            leftover_coverage.save(state, observed)
        alert = leftover_coverage.due_alert(observed, observation)
        if alert is None or service_policy.installed_start_decision().decision != "allowed":
            return
        faults.append(alert)
        timeout = alert_time_left(deadline)
        if timeout <= 0:
            return
        deliver_one_alert(paths, room, alert, timeout=timeout)
        leftover_coverage.save(state, replace(observed, handled=True))
    except (*STORE_ERRORS, subprocess.SubprocessError, RuntimeError) as exc:
        to_stderr(json.dumps(error_event("leftover-coverage-alert", exc)))


def restart_pending(journal: Journal, agent: str) -> bool:
    try:
        return next(journal.pending_restarts(agent), None) is not None
    except (OSError, ValueError):
        return True


def unrung(
    paths: ClockPaths,
    services: Services,
    agents: Sequence[str],
    report: Callable[[dict[str, object]], None],
) -> frozenset[str]:
    # A ring can open a second session for an agent whose restart or start is still under way.
    journal = Journal(paths.state_dir)
    restarting = frozenset(agent for agent in agents if restart_pending(journal, agent))
    if not (paths.state_dir / cycle_record.NAME).exists():
        return restarting

    try:
        seen = {
            kind: services.call("bellhop", kind, timeout=LOOK_SECONDS)
            for kind in ("agents", "sessions")
        }
    except SEND_ERRORS as exc:
        report({"event": alert_copies.EVENT, "status": "bellhop-unavailable", "error": str(exc)})
        return frozenset(agents)

    def running(agent: str) -> bool:
        try:
            return services.inspect(agent, observe=seen.__getitem__).live is not None
        except (*SEND_ERRORS, KeyError, TypeError):
            return False

    return restarting | {agent for agent in agents if not running(agent)}


def copy_faults(
    paths: ClockPaths,
    faults: Sequence[Alert],
    report: Callable[[dict[str, object]], None],
    *,
    as_clock: bool,
) -> None:
    try:
        if faults:
            deliver_copies(paths, faults, report, as_clock=as_clock)
    except Exception as exc:  # noqa: BLE001
        report(error_event(alert_copies.EVENT, exc))


def deliver_copies(
    paths: ClockPaths,
    faults: Sequence[Alert],
    report: Callable[[dict[str, object]], None],
    *,
    as_clock: bool,
) -> None:
    agents = alert_copies.load_agents(paths.config_home / "slimemold" / alert_copies.CONFIG)
    if not agents:
        return
    deadline = time.monotonic() + alert_copies.SECONDS
    known = alert_copies.read_ledger(paths.state_dir, alert_copies.SECONDS)
    copies = alert_copies.untold(faults, agents, known)
    if not copies:
        return
    config = paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    allowed = recipient_list.listed(config, settings)
    services = Services(paths.env, allowed if as_clock else None, config.parent)
    unrung_for = (RESTART_WINDOW, provider_record.HELD, provider_record.UNREADABLE)
    try:
        jobs = scheduled(settings.schedule_file)
    except (OSError, ValueError) as exc:
        report({"event": alert_copies.EVENT, "status": "schedule-unreadable", "error": str(exc)})
        jobs, quiet = [], frozenset(agents)
    else:
        quiet = unrung(paths, services, [agent for agent in agents if agent in allowed], report)

    def gate(agent: str) -> alert_copies.Reach:
        current = recipient_list.listed(config, settings)
        held = clock_send_gate(config, agent, current, jobs, as_clock=as_clock)
        if held is not None and held not in unrung_for:
            return alert_copies.Reach("hold", held)
        return alert_copies.Reach("ring" if held is None and agent not in quiet else "store")

    def post(agent: str, text: str, ring: bool) -> tuple[str | None, str]:
        try:
            return direct_message(services, agent, text, *(() if ring else ("--no-ping",)))
        except OSError as exc:
            raise alert_copies.Refused(str(exc)) from exc
        except ServiceError as exc:
            if isinstance(exc.payload.get("error"), dict):
                raise alert_copies.Refused(str(exc)) from exc
            raise

    edges = alert_copies.Edges(gate, post, report, now=time.time, elapsed=time.monotonic)
    alert_copies.deliver(copies, paths.state_dir, edges, deadline)


def prune_history(store: Path, before: int) -> None:
    try:
        with closing(connect(store)) as connection:
            prune(connection, before, JOBS, PRUNE_RUNS)
    except STORE_ERRORS as exc:
        if not contended(exc):
            to_stderr(json.dumps(error_event("prune-history", exc)))


def reconcile_antigravity_ends(paths: ClockPaths, config: Path | None, now: int) -> None:
    try:
        antigravity_home, _ = antigravity_ends.configured_antigravity(
            paths.config_home, paths.home, config=config
        )
        result = antigravity_ends.reconcile(paths.state_dir / "launches", antigravity_home, now)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        to_stderr(json.dumps(error_event("antigravity-ends", exc)))
    else:
        for problem in result.errors:
            to_stderr(json.dumps(error_event("antigravity-ends", ValueError(problem))))


def prune_launches(directory: Path, before: int) -> None:
    try:
        launch_retention.prune(directory, before)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        to_stderr(json.dumps(error_event("prune-launches", exc)))


def clock_command(args: argparse.Namespace) -> int:
    try:
        return run_clock(args)
    except CLOCK_ERRORS as exc:
        to_stderr(json.dumps(error_event(args.command, exc)))
        return 1


def clock_state_dir(state_dir: Path | None) -> Path:
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return (state_dir or state_home / "slimemold/clock").absolute()


def calling_agent(bindings: Path | None = None) -> str:
    try:
        agent = caller(bindings or binding_store(os.environ), os.getpid(), processes()).agent
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise ValueError(f"no fleet agent's session is calling ({exc})") from None
    if not isinstance(agent, str) or not valid_name(agent):
        raise ValueError("the calling session's agent has no usable name")
    return agent


REFUSED = 2
UNREADABLE = 3
INTERRUPTED = 130
UNREADABLE_GRACE = 15

REQUEST_ASKS_WITHIN = 120


class Refused(Exception):
    pass


class CycleBusy(Refused):
    pass


def service_clock_paths() -> ClockPaths:
    service = argparse.Namespace(as_clock=True, config=None, schedule=None, state_dir=None)
    return service_paths(clock_paths(service))


def cycle_caller(store: Path) -> str | None:
    try:
        return cycle_gate.calling_agent(store, os.getpid(), processes())
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise Refused(f"it could not be established who is calling ({exc})") from None


@dataclass(frozen=True)
class CycleClock:
    paths: ClockPaths
    store: Path
    services: Services
    marker: Path | None
    default_cwd: Path
    agents_dir: Path


@dataclass(frozen=True)
class HandGate:
    typed: bool
    caller: str | None
    pause: service_policy.StartDecision

    def refusal(self, *, paused: bool) -> str | None:
        return cycle_gate.refusal(self.typed, self.caller, self.pause, paused=paused)


def hand_gate(paths: ClockPaths, policy: service_policy.ClockPolicy) -> HandGate:
    pause = service_policy.pause_decision(policy.pause_marker)
    return HandGate(sys.stdin.isatty(), cycle_caller(binding_store(paths.env)), pause)


def cycle_clock(*, needs_pause: bool) -> CycleClock:
    paths = service_clock_paths()
    policy = service_policy.installed_policy()
    if reason := hand_gate(paths, policy).refusal(paused=needs_pause):
        raise Refused(reason)
    return cycle_services(paths, policy)


def cycle_services(paths: ClockPaths, policy: service_policy.ClockPolicy) -> CycleClock:
    config = paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    recipients = recipient_list.permitted(config, settings, policy)
    if not recipients:
        raise Refused("no configured clock_recipients are allowed by the installed policy")
    return clock_for(paths, policy, settings, recipients)


def attach_services(
    paths: ClockPaths, policy: service_policy.ClockPolicy, agent: str
) -> CycleClock:
    config = paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    if all(known.name != agent for known in load_agents(settings.agents_dir)):
        raise Refused(f"it is not an agent of the clock's own sync config, {config}")
    return clock_for(paths, policy, settings, frozenset({agent}))


def clock_for(
    paths: ClockPaths,
    policy: service_policy.ClockPolicy,
    settings: SyncSettings,
    agents: frozenset[str],
) -> CycleClock:
    if (paths.config_home / "bellhop/config.toml").resolve() != settings.bellhop_config.resolve():
        raise Refused("bellhop_config does not match the current bellhop instance")
    return CycleClock(
        paths,
        binding_store(paths.env),
        Services(paths.env, agents, paths.config_home / "slimemold"),
        policy.pause_marker,
        settings.default_cwd,
        settings.agents_dir,
    )


@contextmanager
def cycle_lock(paths: ClockPaths) -> Iterator[None]:
    paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        held = alerts_lock(paths.state_dir / cycle_record.LOCK)
    except BlockingIOError:
        raise CycleBusy("another cycle command, an attach start or a restart is running") from None
    with held:
        yield


def cycle_console(wait: float) -> cycle_shutdown.Console:
    return cycle_shutdown.Console(print, time.time, time.monotonic, time.sleep, wait)


def fleet_look(clock: CycleClock) -> cycle_shutdown.Look:
    return look_at(clock.store)


def look_at(store: Path) -> cycle_shutdown.Look:
    return lambda: (terminal.bound_sessions(store), processes())


def note_forced(store: Path, now: Callable[[], float], event: Mapping[str, object]) -> None:
    at = int(now())
    record_observation(store, at, stamp(event, at), FINISH_WAIT)


def shutdown_options(
    clock: CycleClock, console: cycle_shutdown.Console, new_id: str, *, force: bool, unseen: bool
) -> cycle_shutdown.Options:
    forcing = cycle_force.Forcing(
        force_edges(clock, console), clock.paths.state_dir, console, unseen
    )
    return cycle_shutdown.Options(
        new_id,
        partial(cycle_force.surviving, forcing=forcing),
        partial(cycle_force.force_all, forcing=forcing) if force or unseen else None,
    )


def force_edges(clock: CycleClock, console: cycle_shutdown.Console) -> cycle_force.Edges:
    return cycle_force.Edges(
        look=fleet_look(clock),
        processes=processes,
        panes=partial(terminal.panes_on, run=terminal.command),
        close=partial(terminal.close_pane, run=terminal.command),
        pause=lambda: service_policy.pause_decision(clock.marker),
        unsaved=lambda: cycle.held_work(
            cycle.places(clock.default_cwd, load_agents(clock.agents_dir)), cycle.git
        ),
        note=partial(note_forced, clock.paths.state_dir / NAME, console.now),
        own=os.getpid(),
    )


def unarmed(directory: Path, cycle_id: str) -> str | None:
    try:
        cycle_request_start.arm(directory / cycle_request_start.NAME, cycle_id)
    except (OSError, ValueError) as exc:
        return cycle_record.plain(exc)
    return None


def run_cycle_shutdown(args: argparse.Namespace) -> int:
    ending = args.force or args.force_unseen
    if ending and args.wait < cycle_force.LEAST_WAIT:
        raise Refused(
            f"--force and --force-unseen need --wait of at least {cycle_force.LEAST_WAIT} "
            f"seconds: a session gets {cycle_force.FORCE_AFTER} seconds with its notice, and "
            "the notice takes time to arrive"
        )
    clock = cycle_clock(needs_pause=True)
    directory = clock.paths.state_dir
    console = cycle_console(args.wait)
    options = shutdown_options(
        clock, console, uuid4().hex, force=args.force, unseen=args.force_unseen
    )
    with cycle_lock(clock.paths):
        if ending:
            cycle_force.load(directory / cycle_force.NAME)
        outcome = cycle_shutdown.shut_down(
            clock.services, directory, fleet_look(clock), console, options
        )
    return 0 if outcome.done else cycle_shutdown.EXIT_UNFINISHED


def unspoken(text: str) -> None:
    return None


def marker_request(policy: service_policy.ClockPolicy) -> cycle_request.Request | None:
    if policy.pause_marker is None:
        return None
    found = service_policy.marker_file(policy.pause_marker, cycle_request.LIMIT)
    request = None if found is None else cycle_request.parsed(found.raw, found.whole)
    if request is not None and found is not None and found.writable:
        raise ValueError("the shared user or others could have written the pause marker")
    return request


def left_behind(outcome: cycle_shutdown.Outcome) -> dict[str, object]:
    return {
        "status": "unfinished",
        "reason": cycle_record.plain(
            "; ".join(
                [
                    *(
                        [f"not ended: {', '.join(i.agent for i in outcome.not_ended)}"]
                        if outcome.not_ended
                        else []
                    ),
                    *outcome.problems,
                ]
            )
        ),
    }


def asked_on_request(
    policy: service_policy.ClockPolicy, request: cycle_request.Request
) -> dict[str, object]:
    console = cycle_shutdown.Console(
        say=unspoken,
        now=time.time,
        elapsed=time.monotonic,
        sleep=time.sleep,
        wait=0,
        ask_within=REQUEST_ASKS_WITHIN,
        counts_from=request.at,
    )
    try:
        clock = cycle_services(service_clock_paths(), policy)
        directory = clock.paths.state_dir
        with cycle_lock(clock.paths):
            options = shutdown_options(clock, console, request.id, force=False, unseen=False)
            outcome = cycle_shutdown.shut_down(
                clock.services, directory, fleet_look(clock), console, options
            )
            problem = unarmed(directory, outcome.cycle)
    except CycleBusy:
        return {"status": "busy-lock"}
    except Refused as exc:
        return {"status": "refused", "reason": cycle_record.plain(exc)}
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError) as exc:
        return {"status": "error", "error": cycle_record.plain(exc)}
    return {
        **({"status": "ended"} if outcome.done else left_behind(outcome)),
        "cycle": outcome.cycle,
        "sessions": outcome.sessions,
        "not_ended": [
            {"agent": i.agent, "session": i.session_id, "asked": i.asked, "process": i.process}
            for i in outcome.not_ended
        ],
        "problems": list(outcome.problems),
        **({} if problem is None else {"start": f"not noted: {problem}"}),
    }


def requested_shutdown(policy: service_policy.ClockPolicy, now: int) -> dict[str, object] | None:
    try:
        request = marker_request(policy)
    except ValueError as exc:
        return {"status": "ignored", "reason": cycle_record.plain(exc)}
    except OSError as exc:
        return {"status": "error", "error": cycle_record.plain(exc)}
    if request is None:
        return None
    if reason := cycle_request.refusal(request, now):
        return {"request": request.id, "status": "ignored", "reason": reason}
    return {"request": request.id, **asked_on_request(policy, request)}


def serve_cycle_request(policy: service_policy.ClockPolicy, store: Path) -> None:
    found = requested_shutdown(policy, int(time.time()))
    if found is None:
        return
    now = int(time.time())
    event = stamp({"event": "cycle-request", **found}, now)
    if found["status"] == "error":
        to_stderr(json.dumps(event))
    else:
        STDOUT.write(event)
    try:
        record_observation(store, now, event)
    except STORE_ERRORS as exc:
        to_stderr(json.dumps(error_event("cycle-request-history", exc)))


def start_held() -> str | None:
    decision = service_policy.installed_start_decision()
    if decision.decision == "allowed":
        return None
    return f"starts are no longer allowed ({decision.reason})"


def request_start_step(
    policy: service_policy.ClockPolicy, paths: ClockPaths
) -> cycle_request_start.Step | None:
    directory = paths.state_dir
    if not cycle_request_start.pending(directory):
        return None
    console = replace(cycle_console(0), say=unspoken)
    try:
        with cycle_lock(paths):
            services = cycle_services(paths, policy).services
            return cycle_request_start.step(services, directory, console, uuid4().hex, start_held)
    except CycleBusy:
        return cycle_request_start.Step({"status": "busy-lock"})
    except Refused as exc:
        return cycle_request_start.gave_up(directory, "refused", exc)
    except Exception as exc:  # noqa: BLE001
        return cycle_request_start.gave_up(directory, "failed", exc)


def start_after_request(
    policy: service_policy.ClockPolicy, paths: ClockPaths, sink: Sink, faults: list[Alert]
) -> None:
    found = request_start_step(policy, paths)
    if found is None:
        return
    now = int(time.time())
    sink.write(stamp({"event": "cycle-start", **found.event}, now))
    if found.alert is None:
        return
    report = Alert(f"slimemold-cycle-start-{uuid4().hex}", found.alert, 0)
    problem = start_report_problem(
        paths, report, faults, failed=found.event["status"] != cycle_request_start.BACK
    )
    if problem is not None:
        failed = {"event": "cycle-start-report", "status": "error", "error": problem}
        to_stderr(json.dumps(stamp(failed, now)))


def run_cycle_start(args: argparse.Namespace) -> int:
    clock = cycle_clock(needs_pause=False)
    run = uuid4().hex
    with cycle_lock(clock.paths):
        cycle_request_start.drop(clock.paths.state_dir / cycle_request_start.NAME)
        status, verdict = cycle_start.start(
            clock.services, clock.paths.state_dir, cycle_console(args.wait), run
        )
    faults: list[Alert] = []
    report = Alert(f"slimemold-cycle-start-{run}", verdict, 0)
    report_start(clock.paths, report, faults, failed=status != 0)
    try:
        copy_faults(clock.paths, faults, say_copy_problem, as_clock=True)
    except KeyboardInterrupt:
        print("slimemold cycle start: copying the report was interrupted", file=sys.stderr)
    return status


def say_copy_problem(row: Mapping[str, object]) -> None:
    whom = f"the copy for {row['agent']}" if "agent" in row else "the copies"
    detail = f": {cycle_record.plain(row['error'])}" if "error" in row else ""
    waiting = f" ({row['waiting']} not sent)" if row["status"] == "out-of-time" else ""
    print(f"slimemold cycle start: {whom}: {row['status']}{waiting}{detail}", file=sys.stderr)


def start_report_problem(
    paths: ClockPaths, report: Alert, faults: list[Alert], *, failed: bool
) -> str | None:
    try:
        room = load_room(paths.config_home / "slimemold/alerts.toml")
        if room is not None:
            if failed:
                faults.append(report)
            send(room, report, paths.env, command=paths.alert_command)
    except (*STORE_ERRORS, subprocess.SubprocessError, RuntimeError, Retained) as exc:
        return cycle_record.plain(exc)
    return None


def report_start(paths: ClockPaths, report: Alert, faults: list[Alert], *, failed: bool) -> None:
    try:
        problem = start_report_problem(paths, report, faults, failed=failed)
    except KeyboardInterrupt:
        problem = "interrupted"
    if problem is not None:
        print(f"slimemold cycle start: the report was not sent: {problem}", file=sys.stderr)


def attach_note(store: Path, now: Callable[[], float], event: Mapping[str, object]) -> None:
    try:
        note_forced(store, now, event)
    except STORE_ERRORS as exc:
        print(
            f"slimemold attach: the run history was not written: {printable(exc)}", file=sys.stderr
        )


def attach_edges(store: Path) -> attach_start.Edges:
    return attach_start.Edges(
        say=print,
        note=partial(attach_note, store, time.time),
        now=time.time,
        elapsed=time.monotonic,
        sleep=time.sleep,
    )


def attach_jobs(paths: ClockPaths, policy: service_policy.ClockPolicy, agent: str) -> list[Job]:
    config = paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    clock_starts = agent in recipient_list.permitted(config, settings, policy)
    if settings.schedule_file is None or not clock_starts:
        return []
    return parse_schedule(settings.schedule_file.read_text(encoding="utf-8"))[0]


def attach_started(agent: str, ready: terminal.Ready) -> terminal.Place:
    paths = service_clock_paths()
    try:
        policy = service_policy.installed_policy()
    except service_policy.POLICY_ERRORS as exc:
        raise attach_start.Stop(
            attach_start.UNAVAILABLE, f"the clock policy could not be read ({printable(exc)})"
        ) from None
    gate = hand_gate(paths, policy)
    if reason := gate.refusal(paused=False):
        raise attach_start.Stop(attach_start.gate_code(gate.typed, gate.caller, gate.pause), reason)
    yours, clocks = binding_store(os.environ), binding_store(paths.env)
    if yours.resolve() != clocks.resolve():
        raise Refused(
            f"this shell reads Bellhop's sessions from {yours}, but the clock starts agents "
            f"through {clocks}; run attach without a different HOME or XDG_STATE_HOME"
        )
    clock = attach_services(paths, policy, agent)
    with cycle_lock(paths):
        if cycle_request_start.pending(paths.state_dir):
            raise Refused("the clock is starting the fleet after a shutdown on request")
        try:
            jobs = attach_jobs(paths, policy, agent)
        except recipient_list.Damaged as exc:
            raise Refused(printable(exc)) from None
        except (OSError, ValueError) as exc:
            raise Refused(f"the clock's schedule could not be read ({printable(exc)})") from None
        if restart_record.under_way(paths.state_dir, agent, time.time()):
            raise Refused(
                "an interrupted `slimemold restart` of it is not finished; the clock goes on "
                "with it, or run that command again"
            )
        records = attach_start.Records(clock.services, jobs, Journal(paths.state_dir))
        edges = attach_edges(paths.state_dir / NAME)
        return attach_start.start(agent, records, ready, edges, run_id=uuid4().hex)


def attach_stop(exc: BaseException) -> attach_start.Stop:
    if isinstance(exc, attach_start.Stop):
        return exc
    if isinstance(exc, CycleBusy):
        reason = (
            "a cycle command, another attach start or a restart is running; try again in a moment"
        )
        return attach_start.Stop(attach_start.REFUSED, reason)
    if isinstance(exc, KeyboardInterrupt):
        reason = "interrupted before anything was started"
        return attach_start.Stop(attach_start.INTERRUPTED, reason)
    return attach_start.Stop(attach_start.REFUSED, str(exc))


def start_for_attach(agent: str, ready: terminal.Ready) -> terminal.Place | int:
    try:
        return attach_started(agent, ready)
    except (attach_start.Stop, Refused, KeyboardInterrupt) as exc:
        stop = attach_stop(exc)
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError) as exc:
        print(f"slimemold attach: {printable(exc)}", file=sys.stderr)
        return 1
    head = f"{agent}: " if stop.under_way else f"{agent} was not started: "
    print(f"slimemold attach: {head}{printable(stop)}", file=sys.stderr)
    return stop.code


def fork_attached(agent: str, *, new: bool) -> terminal.Opened:
    paths = service_clock_paths()
    try:
        policy = service_policy.installed_policy()
    except service_policy.POLICY_ERRORS as exc:
        raise attach_start.Stop(
            attach_start.UNAVAILABLE, f"the clock policy could not be read ({printable(exc)})"
        ) from None
    settings = load_settings(paths.config_home / "slimemold/config.toml", account_home=paths.home)

    def look() -> fork_attach.Original:
        gate = hand_gate(paths, policy)
        if reason := gate.refusal(paused=False):
            code = attach_start.gate_code(gate.typed, gate.caller, gate.pause)
            raise attach_start.Stop(code, reason)
        if all(known.name != agent for known in load_agents(settings.agents_dir)):
            raise Refused("it is not a configured agent, and only those can be forked by name")
        return fork_attach.original(agent, settings.bellhop_config)

    data_home = Path(os.environ.get("XDG_DATA_HOME") or paths.home / ".local/share")
    tools = fork_attach.tools(settings, paths.home, data_home)
    search = os.pathsep.join(filter(None, (os.environ.get("PATH"), paths.env["PATH"])))
    forwarded = {
        key: os.environ[key] for key in ("XDG_DATA_HOME", "CODEX_SQLITE_HOME") if key in os.environ
    }
    env = {**paths.env, **forwarded, "PATH": search}
    edges = fork_attach.Edges(paths.home, env, partial(terminal.command, env=env), print)
    return fork_attach.open_fork(agent, tools, edges, look, new=new)


def fork_for_attach(agent: str, new: bool) -> terminal.Opened | int:
    try:
        return fork_attached(agent, new=new)
    except (attach_start.Stop, Refused, KeyboardInterrupt) as exc:
        stop = attach_stop(exc)
        print(f"slimemold attach: no fork of {agent}: {printable(stop)}", file=sys.stderr)
        return stop.code
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError) as exc:
        print(f"slimemold attach: no fork of {agent}: {printable(exc)}", file=sys.stderr)
        return 1


def run_cycle(args: argparse.Namespace) -> int:
    commands = {
        "status": cycle.run_status,
        "shutdown": run_cycle_shutdown,
        "start": run_cycle_start,
    }
    name = f"slimemold cycle {args.cycle_command}"
    try:
        return commands[args.cycle_command](args)
    except Refused as exc:
        print(f"{name}: refused: {exc}", file=sys.stderr)
        return REFUSED
    except KeyboardInterrupt:
        ending = getattr(args, "force", False) or getattr(args, "force_unseen", False)
        lost = (
            "The lines above say who was ended by force and whether one was being ended. "
            "Run it again to continue."
            if ending
            else "Nothing is lost: run it again to continue."
        )
        print(f"{name}: interrupted. {lost}", file=sys.stderr)
        return INTERRUPTED
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError) as exc:
        print(f"{name}: {printable(exc)}", file=sys.stderr)
        return 1


@dataclass(frozen=True)
class RestartView:
    paths: ClockPaths
    policy: service_policy.ClockPolicy
    settings: SyncSettings
    known: restart.Known
    earlier: restart_record.Round | None
    scope: restart.Scope
    manner: cycle_force.Manner = restart.FORCED


def restart_view(args: argparse.Namespace) -> RestartView:
    paths = service_clock_paths()
    policy = service_policy.installed_policy()
    config = paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    agents = load_agents(settings.agents_dir)
    if args.agent is not None and all(agent.name != args.agent for agent in agents):
        raise Refused(
            f"{printable(args.agent)} is not an agent of the clock's own sync config, {config}"
        )
    allowed = recipient_list.permitted(config, settings, policy)
    if args.agent is not None and args.agent not in allowed:
        raise Refused(f"{args.agent} {restart.NOT_ALLOWED}")
    services = Services(paths.env, allowed, config.parent)
    holds = {
        agent.name: reason
        for agent in agents
        if agent.name in allowed and (reason := services.provider_hold(agent.name))
    }
    known = replace(
        restart.known_now(agents, allowed, look_at(binding_store(paths.env))), holds=holds
    )
    earlier = restart_record.load(paths.state_dir)
    everyone = args.agent is None
    joins = restart_record.continues(earlier, time.time(), everyone=everyone)
    scope = (
        restart.scope_of_all(known, earlier, Journal(paths.state_dir), continuing=joins)
        if everyone
        else restart.scope_of_one(args.agent, earlier if joins else None, holds.get(args.agent))
    )
    return RestartView(paths, policy, settings, known, earlier, scope)


def asked_by(table: Mapping[int, Process]) -> dict[str, object]:
    chain = [pid for pid in ancestors(os.getpid(), table)[1:] if pid != 1]
    try:
        terminal_name = os.ttyname(sys.stdin.fileno())
    except (OSError, ValueError, AttributeError):
        terminal_name = None
    return {
        "user": service_policy.service_user(),
        "terminal": terminal_name,
        "through": [printable(Path(table[pid].executable).name) for pid in chain],
    }


def clock_jobs(settings: SyncSettings) -> list[Job]:
    if settings.schedule_file is None:
        return []
    return parse_schedule(settings.schedule_file.read_text(encoding="utf-8"))[0]


def clock_work_due(jobs: Sequence[Job], allowed: frozenset[str], journal: Journal) -> bool:
    restarts = {job.agent: job for job in jobs if job.action == "restart"}
    return any(
        choose(job, journal, time.time(), datetime.fromtimestamp, restarts.get(job.agent))
        is not None
        for job in jobs
        if job.agent in allowed
    )


def restart_desk(
    view: RestartView,
    clock: CycleClock,
    console: cycle_shutdown.Console,
    sink: Sink,
    ending: str | None,
) -> restart.Desk:
    directory = clock.paths.state_dir
    services = restart.Asking(
        clock.paths.env,
        clock.services.clock_recipients,
        clock.paths.config_home / "slimemold",
        elapsed=console.elapsed,
    )
    dispatch = Dispatch(
        Journal(directory),
        services,
        Wait(console.elapsed, console.sleep),
        asked=partial(restart_record.open_slots, directory),
    )

    def clock_work(jobs: Sequence[Job], exited: Sequence[Slot]) -> None:
        schedule = view.settings.schedule_file
        try:
            if schedule is None:
                return
            if not exited and not clock_work_due(jobs, view.known.allowed, dispatch.journal):
                return
            console.say("The clock has work due; doing that first.")
            tick(schedule, replace(dispatch, asked=lambda now: exited), apply=True, sink=sink)
        except (*JOB_ERRORS, TickExpired) as exc:
            console.say(f"the clock's scheduled work was not all done: {cycle_record.plain(exc)}")

    edges = replace(force_edges(clock, console), barred=restart.barred)
    return restart.Desk(
        dispatch,
        services,
        partial(clock_jobs, view.settings),
        console,
        fleet_look(clock),
        cycle_force.Forcing(edges, directory, console, ending == "force-unseen", view.manner),
        ending is not None,
        lambda: restart.barred(service_policy.pause_decision(clock.marker)),
        clock_work,
        sink,
    )


def show_restart_preview(args: argparse.Namespace) -> int:
    view = restart_view(args)
    held = restart.barred(service_policy.pause_decision(view.policy.pause_marker))
    if args.json:
        found = restart.document(view.scope, view.scope.settled, restart_id=None, held=held)
        print(json.dumps(found))
    else:
        for text in restart.preview(view.scope, view.known, held):
            print(text)
    return 0


def apply_restart(args: argparse.Namespace) -> int:
    paths = service_clock_paths()
    if reason := hand_gate(paths, service_policy.installed_policy()).refusal(paused=False):
        raise Refused(reason)
    console = replace(cycle_console(0), say=to_stderr if args.json else say_now)
    ending = "force" if args.force else "force-unseen" if args.force_unseen else None
    with restart_turn(paths):
        view = restart_view(args)
        if view.scope.earlier is not None and view.scope.everyone:
            console.say("Continuing the restart that was begun and not finished.")
        request = {
            "event": "restart-request",
            "all": view.scope.everyone,
            "agents": list(view.scope.names),
            "ending": ending,
            "asked_by": asked_by(processes()),
        }
        done = restart_round(view, console, ending, [request])
    console.say(restart.verdict(done.results))
    if args.json:
        print(json.dumps(restart.document(view.scope, done.results, restart_id=done.id, held=None)))
    return done.status


@contextmanager
def restart_turn(paths: ClockPaths) -> Iterator[None]:
    with cycle_lock(paths):
        if cycle_request_start.pending(paths.state_dir):
            raise Refused("the clock is starting the fleet after a shutdown on request")
        yield


@dataclass(frozen=True)
class RoundDone:
    id: str
    results: tuple[restart.Done, ...]
    status: int


def restart_round(
    view: RestartView,
    console: cycle_shutdown.Console,
    ending: str | None,
    requests: Sequence[Mapping[str, object]],
    *,
    mark: Callable[[Slot], None] | None = None,
) -> RoundDone:
    paths = view.paths
    clock = clock_for(paths, view.policy, view.settings, view.known.allowed)
    current = restart_record.joined(
        view.earlier,
        Journal(paths.state_dir),
        console.now(),
        uuid4().hex,
        everyone=view.scope.everyone,
    )
    with recorded(paths.state_dir / NAME, "restart", service=mark is not None) as run:
        sink = Sink(unspoken, run.record)
        for request in requests:
            sink.write(stamp({**request, "restart": current.id}, console.now()))
        desk = restart_desk(view, clock, console, sink, ending)
        results = (
            restart.carry_out(desk, view.scope, current)
            if mark is None
            else restart.ask_once(desk, view.scope, current, mark)
        )
        run.exit = restart.exit_code(results)
    return RoundDone(current.id, results, run.exit or int(run.failure is not None))


def say_now(text: str) -> None:
    print(text, flush=True)


def run_restart(args: argparse.Namespace) -> int:
    name = "slimemold restart"
    try:
        return apply_restart(args) if args.apply else show_restart_preview(args)
    except CycleBusy:
        reason = "a cycle command, an attach start or another restart is running"
        print(f"{name}: refused: {reason}; try again in a moment", file=sys.stderr)
        return REFUSED
    except Refused as exc:
        print(f"{name}: refused: {exc}", file=sys.stderr)
        return REFUSED
    except KeyboardInterrupt:
        print(
            f"{name}: interrupted. The lines above say how far each agent got. The clock still "
            "starts an agent that was asked and exits within the next half hour; run this again "
            "to continue.",
            file=sys.stderr,
        )
        return INTERRUPTED
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError) as exc:
        print(f"{name}: {printable(exc)}", file=sys.stderr)
        return 1


def provider_fleet(settings: SyncSettings, bindings: Path, directory: Path) -> provider_plan.Fleet:
    table = processes()
    found = terminal.binding_snapshot(bindings, include_starting=True)[1]
    live = terminal.bound_sessions(bindings)
    bound = cycle_shutdown.listed(live)[0]
    profiles = settings.agents_dir / "spores/profiles.toml"
    agents = load_agents(settings.agents_dir)
    return provider_plan.Fleet(
        agents,
        spore_start.valid_profiles(spore_start.profile_entries(settings.agents_dir))
        if profiles.exists()
        else {},
        {
            item.agent: provider_plan.Session(
                item.harness,
                seen == "running",
                provider_plan.started(item.process_started_at),
                item,
            )
            for item in bound
            if (seen := cycle_shutdown.seen(item, table)) != "ended"
        },
        {
            name: provider_plan.Session(binding.harness, verified=False)
            for name, binding in found.items()
            if name not in live
        },
        provider_started.load(directory),
        pace_move.load(directory).for_seats(provider_out.seats(agents)),
    )


def show_provider_status(args: argparse.Namespace) -> int:
    now = time.time()
    record = provider_record.load(args.config.absolute().parent)
    directory = args.config.absolute().parent
    fleet = provider_fleet(load_settings(args.config), binding_store(os.environ), directory)
    if args.json:
        print(json.dumps(provider_plan.document(fleet, record, now)))
    else:
        print("\n".join(provider_plan.status_lines(fleet, record, now)))
    return 0


@dataclass(frozen=True)
class ProviderView:
    paths: ClockPaths
    policy: service_policy.ClockPolicy
    config: Path
    settings: SyncSettings
    fleet: provider_plan.Fleet
    caller: provider_switch.Caller
    automatic: bool = False


def provider_view(provider: str | None, *, clock: ClockPaths | None = None) -> ProviderView:
    paths = clock or service_clock_paths()
    policy = service_policy.installed_policy()
    config = paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    allowed = recipient_list.permitted(config, settings, policy)
    bindings = binding_store(paths.env)
    fleet = provider_fleet(settings, bindings, config.parent)
    if provider is not None:
        provider_plan.check_provider(provider, fleet, provider_record.load(config.parent))
    caller = provider_switch.Caller(
        CLOCK if clock is not None else cycle_caller(bindings),
        allowed,
        restart_record.load(paths.state_dir),
        Journal(paths.state_dir),
    )
    return ProviderView(paths, policy, config, settings, fleet, caller, clock is not None)


def force_refused(args: argparse.Namespace, caller: provider_switch.Caller) -> str | None:
    if not args.force or args.no_session or caller.agent is not None:
        return None
    return (
        "no agent's session was found that this command was called from, so --force could end the "
        "very one that called it; run it inside that session, without detaching it"
    )


def show_provider_plan(args: argparse.Namespace) -> int:
    now = time.time()
    until = provider_plan.until_time(args.until, now) if args.provider_action == "out" else None
    view = provider_view(args.provider)
    directory = view.config.parent
    record = provider_record.load(directory)
    plan = provider_switch.planned(view.fleet, record, view.caller, (args.provider, until), now)
    plan = replace(plan, force=args.force)
    refused = force_refused(args, view.caller) or provider_out.moved_on(
        view.config, view.settings, view.fleet.agents
    )
    if args.json:
        print(json.dumps(provider_switch.plan_document(view.fleet, plan, refused)))
    else:
        print("\n".join(provider_switch.plan_lines(view.fleet, plan, refused)))
    return 0


def restart_after_switch(
    view: ProviderView,
    synced: provider_out.Synced,
    requests: Mapping[str, int | None],
    console: cycle_shutdown.Console,
    ending: str | None = None,
) -> tuple[provider_plan.Fleet, RoundDone]:
    # Whoever started before the entries were written may be on the old provider.
    paths, caller = view.paths, view.caller
    fleet = provider_fleet(view.settings, binding_store(paths.env), view.config.parent)
    record = synced.after
    pending: dict[str, provider_record.Outage] = {}
    state = pace_move.State()
    if view.automatic:
        state = pace_move.load(view.config.parent)
        pending = pace_move.unserved(record, state, console.now())
        record = replace(record, out=pending)
    scope = provider_switch.scope_of(fleet, record, caller, console.now)
    requested = list(scope.names)
    more = False
    if pending:
        first = min(outage.since for outage in pending.values())
        scope, more = provider_switch.next_group(scope, caller.journal, state.asked, first)
        if not requests:
            scope = replace(scope, settled=())
    for provider in requests:
        for line in provider_switch.outcome_lines(fleet, synced, provider):
            console.say(line)
    known = restart.Known(fleet.agents, caller.allowed, frozenset(fleet.sessions))
    joins = restart_record.continues(caller.earlier, console.now(), everyone=False)
    scope = replace(scope, earlier=caller.earlier if joins else None)
    who = {**asked_by(processes()), "agent": caller.agent}
    events = [
        {
            "event": "provider-request",
            "action": "out" if until is not None else "back",
            "provider": provider,
            "until": until,
            "agents": requested,
            "ending": ending,
            "asked_by": who,
        }
        for provider, until in requests.items()
    ]
    round_view = RestartView(
        paths,
        view.policy,
        view.settings,
        known,
        caller.earlier,
        scope,
        provider_switch.FORCED,
    )
    mark = partial(pace_move.note_asked, view.config.parent) if view.automatic else None
    done = restart_round(round_view, console, ending, events, mark=mark)
    if pending and not more and done.status == 0:
        pace_move.note_served(
            view.config.parent, {name: out.since for name, out in pending.items()}
        )
    provider_out.note_started(
        view.config.parent,
        provider_switch.dealt_with(fleet, synced.after, caller, done.results),
    )
    if scope.names:
        console.say(restart.verdict(done.results))
    return fleet, done


def automatic_outages(paths: ClockPaths, full: Mapping[str, int], sink: Sink) -> int:
    directory = paths.config_home / "slimemold"

    def due() -> tuple[dict[str, int], bool]:
        now = time.time()
        record = provider_record.load(directory)
        active = record.active(now)
        state = pace_move.load(directory)
        return {
            name: reset
            for name, reset in full.items()
            if now < reset and name not in active and state.held.get(name) != reset
        }, bool(pace_move.unserved(record, state, now))

    try:
        if not any(due()):
            return 0
        with restart_turn(paths):
            view = provider_view(None, clock=paths)
            new, pending = due()
            outages = {p: reset for p, reset in new.items() if p in view.fleet.providers}
            if not outages and not pending:
                return 0
            clock_for(paths, view.policy, view.settings, view.caller.allowed)
            if outages:
                source = provider_out.Source(view.config, time.time, paths.home)
                synced = provider_out.take_out_all(source, outages, CLOCK)
            else:
                record = provider_record.load(directory)
                synced = provider_out.Synced(view.fleet.agents, record, record, view.fleet.nightly)
            console = replace(cycle_console(0), say=unspoken)
            _, done = restart_after_switch(view, synced, outages, console)
            return int(done.status != 0)
    except (CycleBusy, provider_record.Busy, BusyError) as exc:
        sink.write(
            stamp({"event": "provider-out", "status": "busy", "reason": str(exc)}, time.time())
        )
        return 0
    except (*STORE_ERRORS, ServiceError, Refused, subprocess.SubprocessError) as exc:
        sink.write(
            stamp(
                {"event": "provider-out", "status": "error", "error": printable(exc)}, time.time()
            )
        )
        return counted_failure(directory)


def apply_provider(args: argparse.Namespace) -> int:
    console = replace(cycle_console(0), say=to_stderr if args.json else say_now)
    out = args.provider_action == "out"
    until = provider_plan.until_time(args.until, console.now()) if out else None
    ending = "force" if args.force else None
    with restart_turn(service_clock_paths()):
        view = provider_view(args.provider)
        paths, caller = view.paths, view.caller
        if reason := force_refused(args, caller):
            raise Refused(reason)
        clock_for(paths, view.policy, view.settings, caller.allowed)
        source = provider_out.Source(view.config, console.now, paths.home)
        if until is None:
            try:
                hold = pace_move.hold_until(
                    view.config.parent, paths.state_dir, args.provider, console.now()
                )
            except (OSError, ValueError, RecursionError, OverflowError) as exc:
                hold = None
                console.say(f"Could not note the hold for {args.provider} ({printable(exc)}).")
            synced = provider_out.bring_back(source, args.provider, hold_until=hold)
        else:
            by = caller.agent or service_policy.service_user()
            synced = provider_out.take_out(source, args.provider, until, by)
        fleet, done = restart_after_switch(view, synced, {args.provider: until}, console, ending)
    if args.json:
        print(
            json.dumps(
                provider_switch.outcome_document(fleet, synced, args.provider, until, done.results)
            )
        )
    return done.status


def run_provider(args: argparse.Namespace) -> int:
    name = f"slimemold provider {args.provider_action}"
    try:
        if args.provider_action == "status":
            return show_provider_status(args)
        return apply_provider(args) if args.yes else show_provider_plan(args)
    except CycleBusy:
        reason = "a cycle command, an attach start or a restart is running"
        print(f"{name}: refused: {reason}; try again in a moment", file=sys.stderr)
        return REFUSED
    except (Refused, provider_out.Moved) as exc:
        print(f"{name}: refused: {exc}", file=sys.stderr)
        return REFUSED
    except KeyboardInterrupt:
        print(
            f"{name}: interrupted. The lines above say how far it got. Run the same command again "
            "to finish it.",
            file=sys.stderr,
        )
        return INTERRUPTED
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError) as exc:
        print(f"{name}: {printable(exc)}", file=sys.stderr)
        return 1


def _spore_start_output(progress: attempt_start.StartupProgress) -> tuple[str, str, str | None]:
    status = progress.status
    state: str
    if isinstance(status, service_policy.StartDecision):
        state, detail, session = status.decision, status.reason, None
    else:
        state, detail, session = status.state, status.detail, status.session
    if progress.notice_failed:
        detail = f"{detail}; worker was not told to begin, write to it"
    if progress.retain_failed:
        detail = f"{detail}; session was not retained ({progress.retain_failed})"
    return state, detail, session


def run_spore_start(args: argparse.Namespace) -> int:
    directory = clock_state_dir(None)
    unreadable_errors = (
        attempt_readiness.UnreadableReport,
        ServiceError,
        subprocess.SubprocessError,
    )
    try:
        lead = calling_agent()
        deadline = int(time.time()) + 300
        grace_until: float | None = None
        env = child_environment(os.environ)
        while True:
            try:
                progress = attempt_start.advance_startup(
                    directory,
                    args.receipt,
                    partial(spore_start.launcher_for, directory, env),
                    attempt_readiness.session_command,
                    deadline=deadline,
                    lead=lead,
                    origin_call=partial(spore_start.native_command, env),
                )
            except unreadable_errors as exc:
                if not args.wait:
                    print(
                        f"slimemold spore start: {printable(exc)}; try again with the same receipt",
                        file=sys.stderr,
                    )
                    return 1
                now = time.time()
                effective_deadline = (
                    attempt_start.saved_deadline(directory, args.receipt) or deadline
                )
                if now < effective_deadline:
                    grace_until = None
                elif grace_until is None:
                    grace_until = max(effective_deadline, now) + UNREADABLE_GRACE
                if grace_until is not None and now >= grace_until:
                    print(
                        f"slimemold spore start: {printable(exc)}; attempt stays waiting, "
                        "try again with the same receipt",
                        file=sys.stderr,
                    )
                    return UNREADABLE
                time.sleep(1)
                lead = calling_agent()
                continue
            if not args.wait or not isinstance(progress.status, attempt_readiness.Readiness):
                break
            if progress.status.state != "waiting":
                break
            time.sleep(1)
            lead = calling_agent()
    except KeyboardInterrupt:
        print("slimemold spore start: interrupted; retry with the same receipt", file=sys.stderr)
        return INTERRUPTED
    except (*STORE_ERRORS, KeyError, TypeError) as exc:
        print(f"slimemold spore start: {printable(exc)}", file=sys.stderr)
        return 1
    state, detail, session = _spore_start_output(progress)
    print(
        json.dumps(
            {"attempt": progress.attempt_id, "state": state, "detail": detail, "session": session}
        )
    )
    return int(state in ("failed", "unavailable"))


def run_spore_answer(args: argparse.Namespace) -> int:
    try:
        result = attempt_readiness.answer_startup(
            clock_state_dir(None), args.attempt, args.challenge, attempt_readiness.session_command
        )
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        print(f"slimemold spore answer: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"state": result.state, "detail": result.detail, "session": result.session}))
    return int(result.state == "failed")


def run_spore_drop(args: argparse.Namespace) -> int:
    try:
        decision = attempt_drop.record_drop(
            clock_state_dir(None), args.attempt, args.reason, calling_agent
        )
    except STORE_ERRORS as exc:
        print(f"slimemold spore drop: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"attempt": args.attempt, "decision": decision}))
    return 0


def poll_settings(config: Path) -> PollSettings:
    settings = load_poll(config)
    if settings is None:
        raise ValueError(f"the poll is off: {config} does not exist")
    return settings


def stored_pulls(settings: PollSettings, state: Path) -> dict[str, pull_list.Entry]:
    path = state / pull_list.NAME
    stored = pull_list.load(path, settings.dev)
    if stored is None:
        raise ValueError(f"{path}: no pull request list yet; the poll writes it")
    return stored


def poll_config_path() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home / "slimemold" / "poll.toml"


def run_spore_claim(args: argparse.Namespace) -> int:
    if args.attempt is not None:
        return run_origin_claim(args)
    return claim_for_attempt(args.url, "slimemold spore claim")


def claim_settings() -> tuple[PollSettings, Callable[[], bool]]:
    config = poll_config_path()
    settings, revision = accept_merges.scoped_settings(config)

    def config_current() -> bool:
        try:
            return accept_merges.revision(config.stat()) == revision
        except FileNotFoundError:
            return False

    return settings, config_current


def run_origin_claim(args: argparse.Namespace) -> int:
    directory = clock_state_dir(None).resolve()
    try:
        lead = managed_lead(directory)()
        home = managed_origin_home(directory, args.attempt)
        if home is None:
            raise ValueError("claim --attempt requires a configured Antigravity attempt")
        settings, config_current = claim_settings()
        controller = attempt_origin_claim.ClaimController(
            directory,
            home,
            partial(spore_start.native_command, child_environment(os.environ)),
            settings=settings,
            config_current=config_current,
        )
        result = controller.step(args.attempt, lead, retry=args.retry)
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        print(f"slimemold spore claim: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"attempt": args.attempt, **asdict(result)}))
    return int(result.state == "failed")


def claim_for_attempt(url: str, said: str) -> int:
    try:
        slug, number = pull_claims.parse(url)
        settings, config_current = claim_settings()
        task, new = attempt_pulls.claim_pull(
            clock_state_dir(None),
            (slug, number),
            settings,
            attempt_readiness.session_command,
            config_current,
        )
    except FileNotFoundError:
        print(f"{said}: no dispatch attempt is on record on this machine", file=sys.stderr)
        return 1
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        print(f"{said}: {exc}", file=sys.stderr)
        return 1
    status = "claimed" if new else "already-claimed"
    claim = {"attempt": task.attempt_id, "repo": slug.lower(), "number": number, "status": status}
    print(json.dumps(claim))
    return 0


def managed_origin_home(directory: Path, attempt: str) -> Path | None:
    with transaction(directory, initialize=False, read_only=True) as db:
        return attempt_origin.managed_home(db, attempt)


def run_spore_accept(args: argparse.Namespace) -> int:
    try:
        directory = clock_state_dir(None)
        if managed_origin_home(directory, args.attempt) is not None:
            directory = directory.resolve()
            caller = managed_lead(directory)
            if args.merged is not None:
                when = accept_merges.accept_merges(
                    directory,
                    args.attempt,
                    args.merged,
                    caller,
                    poll_config_path(),
                    store=attempt_origin_finish.MERGES,
                )
            else:
                when = attempt_origin_finish.accept_diagnosis(
                    directory, args.attempt, args.diagnosed, caller()
                )
        elif args.merged is not None:
            when = accept_merges.accept_merges(
                directory, args.attempt, args.merged, calling_agent, poll_config_path()
            )
        else:
            when = attempt_accept.accept_diagnosis(
                directory, args.attempt, args.diagnosed, calling_agent
            )
    except STORE_ERRORS as exc:
        print(f"slimemold spore accept: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"attempt": args.attempt, "accepted_at": when}))
    return 0


def run_origin_finish(args: argparse.Namespace) -> int:
    directory = clock_state_dir(None).resolve()
    try:
        lead = managed_lead(directory)()
        home = managed_origin_home(directory, args.attempt)
        if home is None:
            raise ValueError("finish --attempt requires a configured Antigravity attempt")
        call = partial(spore_start.native_command, child_environment(os.environ))
        controller = attempt_origin_finish.FinishController(directory, home, call)
        result = controller.step(args.attempt, lead, retry=args.retry)
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        print(f"slimemold spore finish: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"attempt": args.attempt, **asdict(result)}))
    return int(result.state == "failed")


def run_spore_finish(args: argparse.Namespace) -> int:
    if args.attempt is not None:
        return run_origin_finish(args)
    directory = clock_state_dir(None)
    observe: (
        Callable[[attempt_finish.Task], attempt_finish.Completion | None]
        | attempt_finish.StoredObservation
    )
    try:
        if args.merged is not None:
            report = attempt_finish.FinishReport(
                "merged", args.summary, attempt_accept.merge_report(args.merged)
            )
            observe = attempt_finish.StoredObservation(attempt_accept.observe_merged_acceptance)
        elif args.diagnosed is not None:
            checked = attempt_accept.findings(args.diagnosed, with_sources=False)
            report = attempt_finish.FinishReport(
                "diagnosed", args.summary, {k: v[0] for k, v in checked.items()}
            )
            observe = attempt_finish.StoredObservation(attempt_accept.observe_diagnosis)
        else:
            report = attempt_finish.FinishReport(
                "dropped", args.summary, {"decision": args.dropped}
            )
            observe = partial(attempt_drop.observe_drop, directory)
        receipt = attempt_finish.finish_attempt(
            directory, report, attempt_readiness.session_command, observe
        )
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        print(f"slimemold spore finish: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"receipt": receipt}))
    return 0


def run_spore_close(args: argparse.Namespace) -> int:
    directory = clock_state_dir(None)
    try:
        with transaction(directory, initialize=False, read_only=True) as db:
            attempt = attempt_finish.origin_finish_attempt(db, args.receipt)
        if attempt is not None:
            home = managed_origin_home(directory, attempt)
            if home is None:
                raise ValueError("close requires a configured Antigravity attempt")
            action = attempt_origin_shutdown.Action(attempt, "close", args.receipt)
            return run_managed_shutdown(directory.resolve(), home, action)
        state = attempt_shutdown.close_spore(directory, args.receipt, calling_agent)
    except (*STORE_ERRORS, subprocess.SubprocessError) as exc:
        print(f"slimemold spore close: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"receipt": args.receipt, "state": state}))
    if state == "requested":
        print_close_gap("close", directory, args.receipt)
    return 0


def print_close_gap(command: str, directory: Path, reference: str) -> None:
    if gap := attempt_shutdown.close_gap(directory, reference, os.environ):
        print(f"slimemold spore {command}: {gap}", file=sys.stderr)


def retirement_caller(directory: Path, bindings: Path) -> Callable[[], str]:
    dispatch = dispatch_observation.store_identity(directory)
    if dispatch is None:
        raise ValueError("dispatch state is missing")

    def binding_identity() -> tuple[int, int]:
        if bindings != bindings.resolve():
            raise ValueError("retirement requires both stores under the same state root")
        source = database_file(bindings)
        if source is None:
            raise ValueError("Bellhop bindings are missing")
        for suffix in ("-wal", "-shm", "-journal"):
            database_file(companion(bindings, suffix))
        return source.device, source.inode

    def lead() -> str:
        before = binding_identity()
        agent = calling_agent(bindings)
        if before != binding_identity() or dispatch != dispatch_observation.store_identity(
            directory
        ):
            raise ValueError("the fleet stores changed while checking the calling lead")
        return agent

    return lead


def managed_lead(directory: Path) -> Callable[[], str]:
    return retirement_caller(directory, directory.parent.parent / BINDINGS_FILE)


def run_managed_shutdown(
    directory: Path, home: Path, action: attempt_origin_shutdown.Action
) -> int:
    env = child_environment(os.environ)
    call = partial(spore_start.native_command, env)
    native = attempt_origin_shutdown.Input(
        env, partial(attempt_origin_idle.busy_reason, app_home=home, call=call)
    )
    report = attempt_origin_shutdown.shutdown(directory, action, managed_lead(directory), native)
    print(
        json.dumps(
            {
                "attempt": report.attempt_id,
                "receipt": report.receipt,
                "state": "exited" if report.exited else "pending",
                "queued": report.submission == "submitted",
                "submission": report.submission,
                "processes": asdict(report.processes),
                "detail": report.detail,
            }
        )
    )
    return 0


def run_spore_retire(args: argparse.Namespace) -> int:
    status = 0
    try:
        root = clock_state_dir(None).parent.parent.resolve()
        directory = root / "slimemold/clock"
        if (home := managed_origin_home(directory, args.attempt)) is not None:
            return run_managed_shutdown(
                directory, home, attempt_origin_shutdown.Action(args.attempt, "retire")
            )
        retirement = attempt_retire.retire(directory, args.attempt, managed_lead(directory))
    except attempt_retire.ExitUnverified as exc:
        retirement = exc.retirement
        print(f"slimemold spore retire: {exc}", file=sys.stderr)
        status = 1
    except (*STORE_ERRORS, subprocess.SubprocessError) as exc:
        print(f"slimemold spore retire: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "attempt": retirement.attempt,
                "receipt": retirement.receipt,
                "state": retirement.state,
                "queued": retirement.queued_at is not None,
            }
        )
    )
    if status == 0 and retirement.state == "requested":
        print(
            "slimemold spore retire: request saved; no close acknowledged or exit verified. "
            "Retry spore retire with the same attempt ID to check progress. "
            "A host-queued close requires retirement support in the original host or adapter.",
            file=sys.stderr,
        )
    if retirement.state == "requested":
        print_close_gap("retire", directory, retirement.attempt)
    return status


def run_spore_list(args: argparse.Namespace) -> int:
    try:
        document = spore_list.list_dispatches(clock_state_dir(args.state_dir))
    except STORE_ERRORS as exc:
        print(f"slimemold spore list: {printable(exc)}", file=sys.stderr)
        return 1
    print(json.dumps(document))
    return 0


def run_spore(args: argparse.Namespace) -> int:
    commands = {
        "start": run_spore_start,
        "answer": run_spore_answer,
        "claim": run_spore_claim,
        "drop": run_spore_drop,
        "finish": run_spore_finish,
        "accept": run_spore_accept,
        "close": run_spore_close,
        "retire": run_spore_retire,
        "list": run_spore_list,
    }
    return commands[args.spore_action](args)


CALLER_PROBE_TIMEOUT = 2.0


def caller_engine(
    lead: str,
    *,
    bindings: Path | None = None,
    run: terminal.Run | None = None,
) -> CallerEngine:
    harness: str | None = None
    try:
        bound = terminal.bound_sessions(bindings or binding_store(os.environ))
        binding = bound.get(lead)
        if binding is None:
            return CallerEngine()
        harness = binding.harness
        probe = run or partial(terminal.command, timeout=CALLER_PROBE_TIMEOUT)
        reported, _, ok = terminal.reporter_answer(probe)
        if not ok:
            return CallerEngine(harness=harness)
        record = terminal.its_record(binding, reported)
        if record is None:
            return CallerEngine(harness=harness)
        session = terminal.part(record, "session")
        return CallerEngine(
            harness=harness,
            model=terminal.text(session, "model"),
            effort=terminal.text(session, "effort"),
        )
    except Exception:  # noqa: BLE001
        return CallerEngine(harness=harness)


def run_dispatch(args: argparse.Namespace) -> int:
    try:
        lead = calling_agent()
        brief = read_brief(args.brief)
        directory = clock_state_dir(args.state_dir)
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "slimemold"
        now = time.time()
        request: Request | LevelRequest
        require_level = False
        if args.level is not None:
            select = spore_levels.selector(config, directory, args.level, args.priority, now)
            request = LevelRequest(
                args.project, args.task, lead, args.level, brief, args.priority, select
            )
        else:
            if args.priority == "high":
                raise ValueError("--priority high requires --level")
            require_level = spore_levels.require_level(config, args.profile, now)
            request = Request(args.project, args.task, lead, args.profile, brief)
        receipt = record_dispatch(
            directory,
            request,
            caller=caller_engine(lead),
            now=int(now),
            require_level=require_level,
        )
    except spore_levels.Deferred as exc:
        print(f"slimemold dispatch: {exc}", file=sys.stderr)
        return 3
    except STORE_ERRORS as exc:
        print(f"slimemold dispatch: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "project": request.project,
                "task": request.task,
                "lead": lead,
                "status": "waiting",
                **receipt,
            }
        )
    )
    return 0


def run_claim(args: argparse.Namespace) -> int:
    directory = clock_state_dir(args.state_dir)
    try:
        slug, number = pull_claims.parse(args.url)
        settings = poll_settings(args.config)
        lead = next((r.lead for r in settings.repos if r.slug.lower() == slug.lower()), None)
        if lead is not None:
            owned = f"slimemold pr claim: pull requests in {slug} belong to {lead}"
            return claim_for_attempt(args.url, f"{owned}; only a dispatched worker can claim one")
        agent = calling_agent()
        with pull_claims.locked(directory):
            held = pull_claims.load(directory / pull_claims.NAME)
            after = pull_claims.claimed(settings, held, slug, number, agent)
            if after != held:
                attempt_pulls.require_unclaimed(directory, slug, number, agent)
                pull_claims.save(directory / pull_claims.NAME, after)
    except (ValueError, OSError) as exc:
        print(f"slimemold pr claim: {exc}", file=sys.stderr)
        return 1
    status = "claimed" if after != held else "already-claimed"
    claim = {"event": "claim", "status": status, "repo": slug, "number": number, "agent": agent}
    STDOUT.write(stamp(claim, time.time()))
    return 0


def claimant(settings: PollSettings, repo: PollRepo, number: int, state: Path) -> str:
    path = state / pull_claims.NAME
    observed, ambiguous = poll_worker.observed_claims(settings, pull_claims.load(path))
    if (repo.slug, number) in ambiguous:
        raise ValueError(f"{path}: the claims of {repo.slug}#{number} name different agents")
    holder = observed.get(repo.slug, {}).get(number)
    if holder is None:
        raise ValueError(f"no agent has claimed {repo.slug}#{number}; its agent claims it first")
    return holder


def parking_agent(settings: PollSettings, repo: PollRepo, number: int, state: Path) -> str:
    holder = repo.lead or claimant(settings, repo, number, state)
    rule = (
        f"only {holder}, the agent of {repo.slug}#{number}, may park or unpark it, "
        f"and a dispatched worker asks {holder}"
    )
    try:
        agent = calling_agent()
    except ValueError as exc:
        raise ValueError(f"{exc}; {rule}") from None
    if agent != holder:
        raise ValueError(f"{agent} is calling; {rule}")
    return agent


def check_listed(settings: PollSettings, repo: PollRepo, number: int, state: Path) -> None:
    if not stale_pulls.listed_open(stored_pulls(settings, state), repo, number):
        raise ValueError(
            f"the list does not show {repo.slug}#{number} as open or draft; a new pull request "
            "is listed after the next poll, and of more than 50 open ones only the 50 last updated"
        )


def run_park(args: argparse.Namespace) -> int:
    return change_parking(args, args.reason)


def run_unpark(args: argparse.Namespace) -> int:
    return change_parking(args, None)


def change_parking(args: argparse.Namespace, given: str | None) -> int:
    state, config = clock_state_dir(None), poll_config_path()
    path, switch = state / stale_pulls.NAME, config.with_name(stale_pulls.CONFIG)
    try:
        slug, number = pull_claims.parse(args.url)
        settings = poll_settings(config)
        if stale_pulls.load_quiet_days(switch) is None:
            raise ValueError(f"parking is off: {switch} does not exist")
        repo = watched(settings, slug)
        reason = None if given is None else stale_pulls.reason_text(given)
        agent = parking_agent(settings, repo, number, state)
        with stale_pulls.locked(state):
            held = stale_pulls.load(path)
            if reason is None:
                after = stale_pulls.without_parked(held, repo.slug, number)
            else:
                check_listed(settings, repo, number, state)
                parked = stale_pulls.Parked(reason, int(time.time()), agent)
                after = stale_pulls.with_parked(held, repo.slug, number, parked)
            if after != held:
                stale_pulls.save(path, after)
    except (ValueError, OSError) as exc:
        print(f"slimemold pr {args.pr_command}: {printable(exc)}", file=sys.stderr)
        return 1
    done, same = ("unparked", "not-parked") if reason is None else ("parked", "already-parked")
    kept = stale_pulls.find(after, repo.slug, number)
    said = {
        "event": args.pr_command,
        "status": same if after == held else done,
        "repo": repo.slug,
        "number": number,
        "agent": agent,
        "parked": None if kept is None else asdict(kept),
    }
    STDOUT.write(stamp(said, time.time()))
    return 0


def run_pr(args: argparse.Namespace) -> int:
    commands = {"claim": run_claim, "park": run_park, "unpark": run_unpark}
    return commands[args.pr_command](args)


def judging(repo: PollRepo, read: Callable[..., Snapshot]) -> Callable[..., Snapshot]:
    ignored = repo.ignored_status
    return partial(read, ignored=ignored) if ignored else read


def read_updates(
    repo: PollRepo,
    token: str,
    bots: updates.Settings,
    remembered: frozenset[str] = frozenset(),
) -> Snapshot:
    read = judging(repo, fetch_with_updates)
    snapshot = read(repo.slug, token, notify=True) if bots.notify else read(repo.slug, token)
    return resolve_cancelled(snapshot, remembered)[0]


def poll_claim_inputs(
    settings: PollSettings, state: Path
) -> tuple[poll_memory.Claims, pull_claims.Claims | None, list[dict[str, object]]]:
    path = state / pull_claims.NAME
    if not any(repo.owners for repo in settings.repos):
        return pull_claims.load(path), {}, []
    dispatch = read_snapshot(state)
    claims = pull_claims.load(path)
    targets = (
        None
        if dispatch is None
        else poll_worker.retired_finding_targets(settings, claims, dispatch)
    )
    observed, conflicts = poll_worker.observed_claims(settings, claims)
    return observed, targets, poll_worker.claim_conflicts(conflicts)


def run_poll(config: Path, paths: ClockPaths, recipients: frozenset[str] | None) -> int:
    now = time.time()
    try:
        settings = load_poll(config)
        state = paths.state_dir
        claims, finding_targets, diagnostics = (
            poll_claim_inputs(settings, state) if settings else ({}, {}, [])
        )
        memory = poll_memory.load(state / poll_memory.NAME) if settings else None
        bots = updates.load_settings(config.with_name(updates.NAME)) if settings else None
    except (ValueError, OSError) as exc:
        to_stderr(json.dumps(error_event("poll", exc)))
        return 1
    if settings is None:
        STDOUT.write(stamp({"event": "poll", "status": "disabled"}, now))
        return 0
    deadline = time.monotonic() + POLL_SECONDS

    read: dict[str, Snapshot] = {}

    def reading(repo: PollRepo) -> Snapshot:
        token = token_for(repo.slug, os.environ)
        remembered = (
            memory.repos[repo.slug].cancelled
            if memory and repo.slug in memory.repos
            else frozenset()
        )
        read[repo.slug] = (
            read_updates(repo, token, bots, remembered)
            if bots
            else judging(repo, fetch)(repo.slug, token)
        )
        return read[repo.slug]

    lines, failed = survey(
        settings,
        reading,
        Unreachable,
        lambda: time.monotonic() >= deadline,
        poll_memory.known(memory, claims, finding_targets=finding_targets),
    )
    waiting = [
        updates.describe(item)
        for repo in settings.repos
        if bots and repo.slug in read
        for item in updates.leftovers(bots, settings.maintainer, repo, read[repo.slug])
    ]
    if bots and bots.notify:
        try:
            assigned = poll_updates.assignments(poll_updates.load(state / poll_updates.NAME))
        except (OSError, ValueError) as exc:
            to_stderr(json.dumps(error_event("poll", exc)))
            return 1
        waiting.extend(
            describe(event)
            for repo in settings.repos
            if repo.slug in read
            for pull in read[repo.slug].pulls
            if pull.author in bots.bots
            if (item := poll_updates.finding(repo.slug, pull, now))
            if (event := poll_updates.event_for(item, repo, assigned))
        )
    if finding_targets is None:
        STDOUT.write(stamp({"event": "poll", "status": "dispatch-unread"}, now))
    for line in (*diagnostics, *lines, *waiting):
        STDOUT.write(stamp(line, now))
    idle_failed = preview_idle(config, paths, recipients, deadline)
    task_preview(config, settings, paths, recipients, deadline + POLL_SEND_SECONDS)
    stale_failed = preview_stale(config, settings, paths, recipients)
    stalled_failed = preview_stalled(config, paths, recipients, deadline + POLL_SEND_SECONDS)
    return int(failed or idle_failed or stale_failed or stalled_failed)


@dataclass(frozen=True)
class PollDelivery:
    settings: PollSettings
    services: Services
    jobs: Sequence[Job]
    paths: ClockPaths
    as_clock: bool
    faults: list[Alert]
    round_is_current: Callable[[], bool] = lambda: True
    recovered: frozenset[Notice] = frozenset()


def run_poll_job(
    args: argparse.Namespace,
    paths: ClockPaths,
    policy: service_policy.ClockPolicy | None,
    sink: Sink,
    *,
    faults: list[Alert],
) -> int:
    config = args.config or paths.config_home / "slimemold/poll.toml"
    sync = paths.config_home / "slimemold/config.toml"
    if not args.apply:
        recipients = None if policy is None else recipient_list.ceiling(sync, policy)
        return run_poll(config, paths, recipients)
    settings = load_poll(config)
    if settings is None:
        sink.write(stamp({"event": "poll", "status": "disabled"}, time.time()))
        return 0
    jobs: Sequence[Job] = ()
    recipients = None
    if policy is not None or sync.exists():
        loaded = load_settings(sync, account_home=paths.home)
        jobs = scheduled(loaded.schedule_file)
        if policy is not None:
            recipients = recipient_list.permitted(sync, loaded, policy)
    delivery = PollDelivery(
        settings,
        Services(paths.env, recipients, paths.config_home / "slimemold"),
        jobs,
        paths,
        args.as_clock,
        faults,
    )
    deadline = time.monotonic() + POLL_SECONDS
    polled = ordinary_round(config, delivery, sink, deadline)
    if polled is None:
        return 0
    result, listed = polled
    waiting_failed = waiting_round(config, delivery, sink, deadline + POLL_SEND_SECONDS)
    idle_failed = run_idle_round(config, delivery, sink, deadline + POLL_SEND_SECONDS)
    task_round(config, delivery, sink, deadline + POLL_SEND_SECONDS)
    stale_failed = run_stale_round(
        config, delivery, sink, deadline + POLL_SEND_SECONDS, listed=listed
    )
    stalled_failed = run_stalled_round(config, delivery, sink, deadline + POLL_SEND_SECONDS)
    return int(bool(result) or waiting_failed or idle_failed or stale_failed or stalled_failed)


def waiting_round(config: Path, delivery: PollDelivery, sink: Sink, deadline: float) -> bool:
    state = delivery.paths.state_dir
    if time.monotonic() + GITHUB_TIMEOUT + task_list.SECONDS > deadline:
        sink.write(stamp({"event": "poll", "status": "waiting-skipped"}, time.time()))
        return False
    try:
        with alerts_lock(state / waiting.LOCK):
            return collect_waiting(config, delivery, sink, deadline)
    except BlockingIOError:
        return False
    except Exception as exc:  # noqa: BLE001
        update_error(sink, "waiting-error", ValueError(printable(f"{type(exc).__name__}: {exc}")))
        return True


def collect_waiting(config: Path, delivery: PollDelivery, sink: Sink, deadline: float) -> bool:
    settings, paths = delivery.settings, delivery.paths
    path = paths.state_dir / waiting.NAME
    try:
        before = waiting.load(path)
    except ValueError as exc:
        update_error(sink, "waiting-unread", exc)
        before = None
    if before is None or before.maintainer != settings.maintainer:
        before = waiting.Stored(settings.maintainer)
    now = int(time.time())
    tokens, missing = waiting.search_tokens(settings, os.environ)
    answers: list[Requests] = []
    bad, unanswered = False, bool(missing)
    for token in tokens:
        if time.monotonic() + GITHUB_TIMEOUT + task_list.SECONDS > deadline:
            unanswered = True
            break
        try:
            answers.append(review_requests(settings.maintainer, token))
        except (Unreachable, ValueError) as exc:
            update_error(sink, "waiting-search-failed", exc)
            unanswered, bad = True, bad or isinstance(exc, ValueError)
    listed, pulls = waiting.read_listed(settings, paths.state_dir / pull_list.NAME, now)
    search = waiting.search_part(
        answers,
        failed=unanswered,
        before=before.search,
        now=now,
        context=(settings, pulls),
    )
    search = replace(search, items=waiting.owned(search.items, settings, pulls))
    tasks = waiting.read_tasks(config.parent, paths.env, before.tasks, now)
    stored = waiting.Stored(settings.maintainer, search, listed, tasks)
    waiting.save(path, stored)
    clean_waiting_snoozes(paths.state_dir / waiting.SNOOZES, stored, now, sink)
    return bad


def clean_waiting_snoozes(path: Path, stored: waiting.Stored, now: int, sink: Sink) -> None:
    damaged = False
    try:
        before = waiting.load_snoozes(path)
    except waiting.SnoozeDamaged as exc:
        update_error(sink, "waiting-snooze-unread", exc)
        before, damaged = (), True
    except (OSError, waiting.SnoozeError) as exc:
        update_error(sink, "waiting-snooze-unread", exc)
        return
    kept, ended = waiting.prune_snoozes(stored, before, now)
    if damaged or kept != before:
        try:
            waiting.save_snoozes(path, kept)
        except (OSError, ValueError) as exc:
            update_error(sink, "waiting-snooze-error", exc)
            return
    for snooze, why in ended:
        sink.write(
            stamp(
                {
                    "event": "waiting-snooze",
                    "status": "ended",
                    "key": snooze.key,
                    "reason": why,
                },
                now,
            )
        )


def ordinary_round(
    config: Path, delivery: PollDelivery, sink: Sink, deadline: float
) -> tuple[int, bool] | None:
    paths = delivery.paths
    with contextlib.ExitStack() as locks:
        try:
            with alerts_lock(paths.state_dir / "poll.lock"):
                before_cancelled = poll_memory.load_cancelled(
                    paths.state_dir / poll_memory.CANCELLED_NAME
                )
                code, snapshots, listed = poll_once(
                    delivery, sink, config.with_name(reviewed_merges.CONFIG)
                )
                # Reserve the update turn in survey order, then release poll.lock before any work.
                try:
                    locks.enter_context(alerts_lock(paths.state_dir / "updates.lock"))
                    memory_path = paths.state_dir / poll_memory.NAME
                    # Pin this inode while a later round can replace poll.json.
                    memory_file = locks.enter_context(memory_path.open("rb"))
                    saved = os.fstat(memory_file.fileno())
                except BlockingIOError:
                    return code, listed
                except OSError as exc:
                    update_error(sink, "updates-unread", exc)
                    return code, listed
        except BlockingIOError:
            sink.write(stamp({"event": "poll", "status": "busy-lock"}, time.time()))
            return None
        try:
            updates_delivery = replace(
                delivery, round_is_current=lambda: os.path.samestat(saved, memory_path.stat())
            )
            failed = update_round(
                config, updates_delivery, snapshots, sink, deadline, cancelled=before_cancelled
            )
        except (OSError, ValueError) as exc:
            update_error(sink, "update-notices-error", exc)
            failed = True
    return int(bool(code) or failed), listed


def refresh_updates(  # noqa: PLR0913
    config: Path,
    delivery: PollDelivery,
    bots: updates.Settings | None,
    sink: Sink,
    deadline: float,
    *,
    cancelled: Mapping[str, frozenset[str]] | None = None,
) -> tuple[str, Snapshot | None] | None:
    settings = delivery.settings
    path = delivery.paths.state_dir / updates.LIST
    if bots is None:
        path.unlink(missing_ok=True)
        return None
    now = int(time.time())
    listing = updates.kept(path, bots)
    repo = updates.due(listing, settings.repos, now)
    if repo is None or deadline - time.monotonic() < GITHUB_TIMEOUT:
        return None
    remembered = (cancelled or {}).get(repo.slug, frozenset())
    read = partial(read_updates, bots=bots, remembered=remembered)
    found, line, snapshot = updates.entry(
        bots, settings.maintainer, repo, lambda r: read(r, token_for(r.slug, os.environ)), now
    )
    current = updates.load_settings(config)
    if current != bots:
        if current is None:
            path.unlink(missing_ok=True)
        return None
    slugs = {known.slug for known in settings.repos}
    still = {slug: seen for slug, seen in listing.items() if slug in slugs}
    try:
        updates.save(path, {**still, repo.slug: found}, bots)
    except OSError as exc:
        update_error(sink, "updates-unread", exc)
    unread = None if snapshot is None else status_unread_line(repo, snapshot)
    for said in (line, unread):
        if said is not None:
            sink.write(stamp(said, now))
    return repo.slug, snapshot


def update_error(sink: Sink, status: str, error: Exception) -> None:
    sink.write(stamp({"event": "poll", "status": status, "error": str(error)}, time.time()))


def update_round(  # noqa: PLR0913
    poll_config: Path,
    delivery: PollDelivery,
    snapshots: Mapping[str, Snapshot],
    sink: Sink,
    deadline: float,
    *,
    cancelled: Mapping[str, frozenset[str]] | None = None,
) -> bool:
    config = poll_config.with_name(updates.NAME)
    path = delivery.paths.state_dir / poll_updates.NAME
    send_until = deadline + POLL_SEND_SECONDS
    refreshed = None
    try:
        bots = updates.load_settings(config)
    except (ValueError, OSError) as exc:
        update_error(sink, "updates-unread", exc)
        return (
            deliver_updates(poll_updates.load(path), (), delivery, sink, send_until)
            if path.exists()
            else False
        )
    try:
        refreshed = refresh_updates(config, delivery, bots, sink, deadline, cancelled=cancelled)
    except (ValueError, OSError) as exc:
        update_error(sink, "updates-unread", exc)
    if not (bots and bots.notify) and not path.exists():
        return False

    saved = poll_updates.load(path)
    try:
        current = updates.load_settings(config)
        settings = load_poll(poll_config)
    except (ValueError, OSError) as exc:
        update_error(sink, "updates-unread", exc)
        return deliver_updates(saved, (), delivery, sink, send_until)
    repos = settings.repos if settings else ()
    enabled = current.bots if current and current.notify else ()
    ledger = poll_updates.current(saved, enabled, repos)
    fresh_repo = None
    if refreshed and enabled and current == bots and any(r.slug == refreshed[0] for r in repos):
        fresh_repo, snapshot = refreshed
        ledger = poll_updates.refresh(ledger, fresh_repo, snapshot, time.time())
    ledger, ready = poll_updates.advance(ledger, repos, snapshots, fresh_repo)
    for notice in saved.pending:
        if notice not in ledger.pending:
            sink.write(stamp(poll_memory.withdrawn(notice), time.time()))
    if ledger != saved:
        poll_updates.save(path, ledger)
    return deliver_updates(ledger, ready, delivery, sink, send_until)


def poll_once(
    delivery: PollDelivery, sink: Sink, review_config: Path
) -> tuple[int, Mapping[str, Snapshot], bool]:
    now = time.time()
    state = delivery.paths.state_dir
    claims, finding_targets, diagnostics = poll_claim_inputs(delivery.settings, state)
    known = poll_memory.load(state / poll_memory.NAME)
    label = None
    review_failed = False
    try:
        label = reviewed_merges.load_label(review_config)
    except (OSError, ValueError) as exc:
        update_error(sink, "reviewed-merges-error", exc)
        review_failed = True
    deadline = time.monotonic() + POLL_SECONDS

    def expired() -> bool:
        return time.monotonic() >= deadline

    read_at: dict[str, int] = {}

    def read(repo: PollRepo, since: str | None) -> Snapshot:
        token = token_for(repo.slug, os.environ)
        started = int(time.time())
        found = judging(repo, fetch)(
            repo.slug, token, since=since, expired=expired, label=label, listing=True
        )
        read_at[repo.slug] = started
        return found

    reader = Reader(read, Unreachable, expired)
    found = advance(
        delivery.settings, known, claims, reader, int(now), finding_targets=finding_targets
    )
    if finding_targets is None:
        sink.write(stamp({"event": "poll", "status": "dispatch-unread", "apply": True}, now))
    recovered = recovered_notices(found.ready, claims, finding_targets or {})
    for line in (*diagnostics, *found.lines):
        sink.write(stamp(line, now))
    branches = {
        n.trigger_id: found.snapshots[n.repo].branch for n in found.ready if n.kind == "red-main"
    }
    memory, delivery_failed = deliver_poll(
        replace(delivery, recovered=recovered), found.memory, found.ready, sink, branches
    )
    poll_memory.save(state / poll_memory.NAME, memory)
    path = state / reviewed_merges.LIST
    try:
        if not review_failed:
            if label != reviewed_merges.load_label(review_config):
                raise ValueError("reviewed merge settings changed during the poll")
            if label is None:
                path.unlink(missing_ok=True)
            else:
                progress = load_progress(state / "digest.json")
                reported = progress.seen.get(reviewed_merges.SEEN, ()) if progress else ()
                previous = (
                    {name: entry.merged_at for name, entry in known.repos.items()} if known else {}
                )
                reviewed_merges.refresh(
                    path, delivery.settings, found.snapshots, previous, reported, label=label
                )
    except (OSError, ValueError) as exc:
        update_error(sink, "reviewed-merges-error", exc)
        review_failed = True
    reading = pull_list.Reading(
        settings=delivery.settings,
        seen={slug: repo.pulls for slug, repo in memory.repos.items()},
        claims=claims,
        finding_targets=finding_targets or {},
        snapshots=found.snapshots,
        read_at=read_at,
        label=label,
        now=int(time.time()),
    )
    listed = store_pull_list(state, reading, sink, review_config.with_name(stale_pulls.CONFIG))
    return int(found.failed or delivery_failed or review_failed), found.snapshots, listed


def store_pull_list(state: Path, reading: pull_list.Reading, sink: Sink, switch: Path) -> bool:
    listed = False
    try:
        stored = keep_pull_list(state / pull_list.NAME, reading, sink)
        listed = True
        forget_parked(reading.settings, stored, sink, switch=switch, state=state)
    except Exception as exc:  # noqa: BLE001
        update_error(sink, "pulls-error", ValueError(printable(f"{type(exc).__name__}: {exc}")))
    return listed


def keep_pull_list(
    path: Path, reading: pull_list.Reading, sink: Sink
) -> dict[str, pull_list.Entry]:
    unlisted = sorted(slug for slug, found in reading.snapshots.items() if not found.has_listing)
    if unlisted:
        line = {"event": "poll", "status": "listing-unread", "repos": unlisted}
        sink.write(stamp(line, reading.now))
    dev, label = reading.settings.dev, reading.label
    kept = pull_list.previous(path, dev, label)
    stored = pull_list.refreshed(kept, reading)
    pull_list.save(path, stored, dev, label)
    return stored


def forget_parked(
    settings: PollSettings,
    stored: Mapping[str, pull_list.Entry],
    sink: Sink,
    *,
    switch: Path,
    state: Path,
) -> None:
    path = state / stale_pulls.NAME
    try:
        if stale_pulls.load_quiet_days(switch) is None or not path.exists():
            return
        with stale_pulls.locked(state, wait=False):
            held = stale_pulls.load(path)
            left = stale_pulls.remaining(held, settings, stored)
            if left != held:
                stale_pulls.save(path, left)
    except BlockingIOError:
        return
    except (OSError, ValueError) as exc:
        update_error(sink, "stale-pulls-error", exc)


def listed_pulls(config: Path, state_dir: Path) -> dict[str, object]:
    settings = poll_settings(config)
    facts, warnings = stale_pulls.facts(
        rule=config.with_name(stale_pulls.CONFIG), store=state_dir / stale_pulls.NAME
    )
    stored = stored_pulls(settings, state_dir)
    return pull_list.document(settings, stored, int(time.time()), facts, warnings)


def run_pulls(args: argparse.Namespace) -> int:
    try:
        paths = clock_paths(args)
        config = args.config or paths.config_home / "slimemold/poll.toml"
        document = listed_pulls(config, paths.state_dir)
    except (ValueError, OSError) as exc:
        print(f"slimemold pulls: {printable(exc)}", file=sys.stderr)
        return 1
    print(json.dumps(document))
    return 0


def work_waiting(poll_config: Path, state_dir: Path) -> dict[str, object]:
    found = waiting.current(poll_config, state_dir, int(time.time()))
    return waiting.incomplete(waiting.NOT_CONFIGURED) if found is None else found


def note_waiting_history(state: Path, now: int, event: Mapping[str, object]) -> None:
    try:
        record_observation(state / NAME, now, event, FINISH_WAIT)
    except STORE_ERRORS as exc:
        to_stderr(json.dumps(error_event("waiting-snooze-history", exc)))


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
        paths = clock_paths(args)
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
        paths = clock_paths(args)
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
        paths = clock_paths(args)
        clock = None
        if args.as_clock:
            with contextlib.suppress(OSError, ValueError):
                clock = installed_paths(paths)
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
        listing=partial(listed_pulls, config.with_name("poll.toml"), paths.state_dir),
        waiting=partial(work_waiting, config.with_name("poll.toml"), paths.state_dir),
        now=int(time.time()),
        clock_unseen=args.as_clock and clock is None,
    )
    print(json.dumps(document))
    return 0


def recovered_notices(
    ready: Sequence[Notice], initial: poll_memory.Claims, targets: pull_claims.Claims
) -> frozenset[Notice]:
    return frozenset(
        n
        for n in ready
        if n.message is None
        and n.number is not None
        and n.to is not None
        and n.kind in poll_worker.KINDS
        and targets.get(n.repo, {}).get(n.number) == n.to
        and initial.get(n.repo, {}).get(n.number) != n.to
    )


def post_letter(delivery: PollDelivery, letter: Letter) -> tuple[str | None, str]:
    if letter.to is None:
        alert = Alert(letter.key or "", letter.text, 0)
        paths = delivery.paths
        if any(notice.kind in ROOM_FAULTS for notice in letter.notices):
            delivery.faults.append(alert)
        send(delivery.settings.alerts_room, alert, paths.env, command=paths.alert_command)
        return None, DONE
    return direct_message(delivery.services, letter.to, letter.text)


def direct_message(
    services: Services, agent: str, text: str, *flags: str
) -> tuple[str | None, str]:
    services.check_recipient(agent)
    try:
        reply = services.board("dm", agent, text, *flags)
    except ServiceError as exc:
        if message := receipt(exc.payload):
            return message, FAILED
        raise
    written = reply.get("message")
    receipts = written.get("receipts") if isinstance(written, dict) else None
    return receipt(reply), wake(receipts, agent)


def held(delivery: PollDelivery, agent: str | None) -> str | None:
    if delivery.as_clock and service_policy.installed_start_decision().decision != "allowed":
        return "paused"
    if agent is not None and any_restarting(delivery.paths, delivery.jobs, [agent], time.time()):
        return RESTART_WINDOW
    return provider_held(delivery.paths.config_home / "slimemold", agent)


def provider_held(directory: Path, agent: str | None) -> str | None:
    if agent is None:
        return None
    try:
        waits = provider_record.hold(directory, agent, time.time())
    except ValueError:
        return provider_record.UNREADABLE
    return None if waits is None else provider_record.HELD


def worker_reach(delivery: PollDelivery, until: float) -> poll_worker_send.Reach:
    services, state, env = delivery.services, delivery.paths.state_dir, delivery.paths.env

    def stopped() -> str | None:
        return held(delivery, None) or ("out of time" if time.monotonic() >= until else None)

    return poll_worker_send.Reach(
        call=poll_worker_send.probe(env),
        send=lambda session, text, key: services.call(
            *("bellhop", "send", "--session-only", session, text),
            *(*services.sender, "--key", key),
            timeout=poll_worker_send.PROBE_SECONDS,
        ),
        status=lambda written: services.call(
            "bellhop", "status", written, timeout=poll_worker_send.PROBE_SECONDS
        ),
        version=lambda: read_version(state),
        roster=lambda: callboard_routes.snapshot(env),
        table=processes,
        stopped=stopped,
        nonce=lambda: uuid4().hex,
        keep=lambda ledger: poll_worker.save(state / poll_worker.NAME, ledger),
    )


Stored = tuple[tuple[str, str], tuple[Notice, ...]]
StaleView = tuple[poll_stale.View, Mapping[str, pull_list.Entry]]
SEND_ERRORS = (Retained, RuntimeError, ValueError, OSError, subprocess.SubprocessError)


@dataclass
class Posting:
    delivery: PollDelivery
    sink: Sink
    pending: tuple[Notice, ...]
    save: Callable[[tuple[Notice, ...], Sequence[Notice]], None]
    now: float
    deadline: float
    failed: bool = False
    late: bool = False

    def out_of_time(self) -> bool:
        if time.monotonic() < self.deadline:
            return False
        if not self.late:
            self.note("out-of-time", waiting=len(self.pending))
        self.late = True
        return True

    def unchecked_first(self, groups: Sequence[Stored]) -> None:
        unchecked = [n for _, notices in groups for n in notices if n in self.pending]
        rest = [n for n in self.pending if n not in unchecked]
        self.pending = (*unchecked, *rest)

    def note(self, status: str, **more: object) -> None:
        event = {"event": "poll", "status": status, "apply": True, **more}
        self.sink.write(stamp(event, self.now))

    def settle(
        self, sent: Sequence[Notice], target: str, state: str, message: str | None, error: str
    ) -> None:
        pending, given_up = settled(self.pending, sent, state, message)
        self.pending = pending
        if state == DONE:
            for notice in sent:
                row = {
                    "event": "poll",
                    "status": "sent",
                    "kind": notice.kind,
                    **(
                        {"task": notice.repo, "attempt": poll_idle.attempt(notice)}
                        if notice.kind == poll_idle.KIND
                        else {"task": notice.repo}
                        if notice.kind == poll_stalled.KIND
                        else {"repo": notice.repo, "number": notice.number}
                    ),
                    "target": target,
                    "message": message,
                    "apply": True,
                }
                self.sink.write(stamp(row, self.now), notice.trigger_id)
        elif given_up:
            self.failed = True
            stale = [n for n in given_up if n.kind == poll_stale.KIND]
            refs = [
                *([poll_stale.refs(stale)] if stale else []),
                *(n.repo for n in given_up if n.kind == poll_stalled.KIND),
            ]
            subjects = f" ({', '.join(refs)})" if refs else ""
            reason = (
                f"{len(given_up)} poll notices for {target} were not delivered: {error}{subjects}"
            )
            self.note("gave-up", target=target, error=reason)
        elif state == WAITING:
            self.note("waiting", target=target, message=message)
        else:
            self.note("send-failed", target=target, message=message, reason=error)
        self.save(self.pending, sent if state == DONE else given_up)

    def reconcile(self, groups: Sequence[Stored], until: float) -> Sequence[Stored]:
        for index, ((agent, written), notices) in enumerate(groups):
            if time.monotonic() >= until:
                return groups[index:]
            error = f"stored as {written} but {agent} was not woken"
            try:
                receipts = self.delivery.services.board("receipts", written).get("receipts")
                state = wake(receipts, agent)
            except SEND_ERRORS as exc:
                state, error = FAILED, f"stored as {written}; its receipt could not be read: {exc}"
            if state == DONE or (state == FAILED and held(self.delivery, agent) is None):
                self.settle(notices, agent, state, written, error)
        return ()

    def finish_receipts(self, later: Sequence[Stored]) -> None:
        left = self.reconcile(later, self.deadline)
        if left:
            self.out_of_time()
            self.unchecked_first(left)

    def permitted(self, agent: str | None) -> bool:
        try:
            self.delivery.services.check_recipient(agent or "")
        except ValueError:
            return False
        return True

    def trail(
        self, status: str, notice: Notice, step: poll_worker_send.Step, **more: object
    ) -> None:
        row = {
            "event": "poll",
            "status": status,
            "kind": notice.kind,
            "repo": notice.repo,
            "number": notice.number,
            "apply": True,
            **({} if step.worker is None else {"worker": step.worker}),
            **({"reason": step.reason} if step.reason else {}),
            **more,
        }
        self.sink.write(stamp(row, self.now), notice.trigger_id)

    def keep(self, path: Path, ledger: poll_worker.Ledger) -> None:
        try:
            poll_worker.save(path, ledger)
        except (OSError, ValueError) as exc:
            self.failed = True
            self.note("worker-ledger-unwritten", error=f"{path.name} could not be written: {exc}")

    def workers(self, ready: Sequence[Notice]) -> tuple[Notice, ...]:
        path = self.delivery.paths.state_dir / poll_worker.NAME
        repos = {repo.slug: repo for repo in self.delivery.settings.repos}
        mine = [
            n for n in ready if poll_worker.applies(repos.get(n.repo), n) and self.permitted(n.to)
        ]
        ledger, problem = poll_worker.load(path)
        if problem is not None:
            self.note("worker-ledger-unread", error=problem)
        until = min(self.deadline, time.monotonic() + POLL_SEND_SECONDS * WORKER_SHARE)
        reach = worker_reach(self.delivery, until)
        snapshot = read_snapshot(self.delivery.paths.state_dir) if mine else None
        dispatched = (
            {
                (pull["repo"], pull["number"], row["lead"])
                for row in snapshot["attempts"]
                for pull in row["pulls"]
            }
            if snapshot is not None
            else set()
        )
        mine = [
            n
            for n in mine
            if repos[n.repo].lead
            or (n.repo.lower(), n.number, n.to) in dispatched
            or poll_worker.slot(n) in ledger
        ]
        back: list[Notice] = []
        for index, notice in enumerate(mine):
            if reach.stopped() is not None:
                back.extend(mine[index:])
                break
            before = ledger.get(poll_worker.slot(notice), poll_worker.Entry())
            step, ledger = poll_worker_send.advance(reach, snapshot, ledger, notice)
            if step.to == poll_worker.WORKER:
                pending, _ = settled(self.pending, (notice,), DONE)
                self.pending = pending
                self.trail("sent", notice, step, key=step.key)
                self.save(self.pending, ())
            elif step.to == poll_worker.LEAD:
                if poll_worker.slot(notice) in ledger and step.reason != poll_worker_send.GIVEN_UP:
                    self.trail("worker-to-lead", notice, step, target=notice.to)
            else:
                back.append(notice)
                runs = ledger.get(poll_worker.slot(notice), before).runs
                if step.to == poll_worker.DEFER:
                    self.trail("worker-deferred", notice, step, runs=runs)
                elif step.to == poll_worker.WAIT and before.told is None:
                    self.trail("worker-waiting", notice, step)
        self.keep(path, poll_worker.kept(ledger, self.pending))
        return tuple(back)

    def forget(self) -> tuple[Notice, ...]:
        path = self.delivery.paths.state_dir / poll_worker.NAME
        ledger, _ = poll_worker.load(path)
        left = poll_worker.kept(ledger, self.pending)
        if left != ledger:
            self.keep(path, left)
        return ()

    def post(self, letter: Letter) -> None:
        target = letter.to or self.delivery.settings.alerts_room
        try:
            message, state = post_letter(self.delivery, letter)
            error = f"stored as {message} but {target} was not woken"
        except SenderConfigurationError as exc:
            self.failed = True
            self.note("send-blocked", target=target, error=str(exc))
            return
        except SEND_ERRORS as exc:
            message, state, error = None, FAILED, str(exc)
        self.settle(letter.notices, target, state, message, error)

    def available[T](self, items: Iterable[T], recipient: Callable[[T], str | None]) -> Iterator[T]:
        for item in items:
            if self.out_of_time():
                break
            target = recipient(item)
            reason = held(self.delivery, target)
            if reason == "paused":
                self.note("paused", waiting=len(self.pending))
                break
            if reason is not None:
                self.note(reason, target=target)
                continue
            if not self.delivery.round_is_current():
                self.note("superseded", waiting=len(self.pending))
                break
            yield item

    def send_due(self, due: Sequence[Notice], branches: Mapping[str, str | None] | None) -> None:
        for letter in self.available(letters(due, branches), lambda letter: letter.to):
            self.post(letter)

    def send_findings(
        self, due: Sequence[Notice], branches: Mapping[str, str | None] | None = None
    ) -> None:
        waiting = self.forget() if held(self.delivery, None) else self.workers(due)
        self.send_due([n for n in due if n in self.pending and n not in waiting], branches)

    def send_recovered(self, memory: Memory, ready: set[Notice]) -> None:
        prior_receipts = {n.trigger_id for n in memory.pending if n.message is not None}
        duplicates = {n for n in ready if n.trigger_id in prior_receipts}
        if duplicates:
            self.pending = tuple(n for n in self.pending if n not in duplicates)
            self.save(self.pending, ())
        ready = ready - duplicates
        if not ready or self.out_of_time():
            return
        state = self.delivery.paths.state_dir
        with contextlib.ExitStack() as locks:
            try:
                locks.enter_context(pull_claims.locked(state, wait=False))
                current = pull_claims.load(state / pull_claims.NAME)
            except BlockingIOError:
                self.note("claims-busy", waiting=len(ready))
                return
            except (OSError, ValueError) as exc:
                self.note("claims-unread", error=str(exc))
                return
            due = tuple(n for n in self.pending if n in ready)
            found = poll_memory.Round(replace(memory, pending=self.pending), (), False, due)
            found = poll_worker.reroute_recovered(found, ready, current)
            for line in found.lines:
                self.sink.write(stamp({**line, "apply": True}, self.now))
            self.pending = found.memory.pending
            self.save(self.pending, ())
            if found.ready:
                self.send_findings(found.ready)


def deliver_poll(
    delivery: PollDelivery,
    memory: Memory,
    ready: Sequence[Notice],
    sink: Sink,
    branches: Mapping[str, str | None] | None = None,
) -> tuple[Memory, bool]:
    odd = unknown(memory.pending)
    kept = replace(memory, pending=tuple(n for n in memory.pending if n not in odd))
    deadline = time.monotonic() + POLL_SEND_SECONDS

    def persist(pending: tuple[Notice, ...], finished: Sequence[Notice]) -> None:
        nonlocal kept
        kept = replace(kept, pending=pending)
        for notice in finished:
            kept = told(kept, notice)
        poll_memory.save(delivery.paths.state_dir / poll_memory.NAME, kept)

    posting = Posting(
        delivery, sink, kept.pending, persist, time.time(), deadline, failed=bool(odd)
    )
    for notice in odd:
        posting.note("dropped", error=f"no message is known for {notice.trigger_id}; dropped")
    groups = list(stored(posting.pending).items())
    later = posting.reconcile(groups, deadline - POLL_SEND_SECONDS / 2)
    due = [n for n in posting.pending if n in ready and n not in delivery.recovered]
    posting.send_findings(due, branches)
    posting.send_recovered(memory, set(posting.pending) & delivery.recovered)
    posting.finish_receipts(later)
    return replace(kept, pending=posting.pending), posting.failed


def deliver_updates(
    ledger: poll_updates.Ledger,
    ready: Sequence[Notice],
    delivery: PollDelivery,
    sink: Sink,
    deadline: float,
) -> bool:
    def persist(pending: tuple[Notice, ...], finished: Sequence[Notice]) -> None:
        nonlocal ledger
        ledger = poll_updates.remember(ledger, pending, finished)
        poll_updates.save(delivery.paths.state_dir / poll_updates.NAME, ledger)

    posting = Posting(delivery, sink, ledger.pending, persist, time.time(), deadline)
    groups = list(stored(ledger.pending).items())
    later = posting.reconcile(groups, (time.monotonic() + deadline) / 2)
    branches = {n.trigger_id: o.base for o in ledger.observations for n in ready if o.matches(n)}
    posting.send_due(ready, branches)
    posting.finish_receipts(later)
    if posting.pending != ledger.pending:
        persist(posting.pending, ())
    return posting.failed


def idle_recipients(paths: ClockPaths, allowed: frozenset[str] | None) -> frozenset[str]:
    sync = paths.config_home / "slimemold/config.toml"
    configured = recipient_list.listed(sync, load_settings(sync, account_home=paths.home))
    return configured if allowed is None else configured & allowed


def preview_idle(
    config: Path, paths: ClockPaths, allowed: frozenset[str] | None, deadline: float
) -> bool:
    try:
        threshold = poll_idle.settings(config.with_name(poll_idle.CONFIG))
        if threshold is None:
            return False
        ledger = poll_idle.load(paths.state_dir / poll_idle.NAME)
        recipients = idle_recipients(paths, allowed)
        watch = poll_idle.Watch.open(paths.state_dir, paths.env, deadline)
        samples = watch.observe(recipients, threshold) if watch else None
        if samples is None:
            return False
        waiting = poll_idle.unsent(ledger)
        for key, seen in samples.items():
            if seen.notice and key not in ledger.closed:
                notice = poll_idle.reusable(waiting.get(key), seen.notice)
                STDOUT.write(
                    stamp(
                        {
                            "event": "poll",
                            "status": "preview",
                            "kind": notice.kind,
                            "task": notice.repo,
                            "attempt": key,
                            "idle_minutes": seen.minutes,
                            "to": [notice.to],
                            "trigger": notice.trigger_id,
                        },
                        time.time(),
                    )
                )
        return False
    except (ValueError, OSError) as exc:
        to_stderr(json.dumps(error_event("poll", exc)))
        return True


def run_idle_round(config: Path, delivery: PollDelivery, sink: Sink, deadline: float) -> bool:
    switch = config.with_name(poll_idle.CONFIG)
    state = delivery.paths.state_dir
    try:
        path = state / poll_idle.NAME
        if not switch.exists() and not path.exists():
            return False
        with alerts_lock(state / "worker-idle.lock"):
            queue = IdleQueue(path, poll_idle.load(path), sink)
            send = partial(send_idle, switch, queue)
            return deliver_queue(queue, send, delivery, deadline, "worker-idle-error")
    except BlockingIOError:
        return False
    except (OSError, ValueError) as exc:
        update_error(sink, "worker-idle-error", exc)
        return True


@dataclass
class IdleQueue:
    path: Path
    ledger: poll_idle.Ledger
    sink: Sink

    def advance(self, current: poll_idle.Ledger) -> None:
        if current == self.ledger:
            return
        for n in self.ledger.pending:
            if n not in current.pending:
                self.sink.write(
                    stamp(
                        {
                            "event": "poll",
                            "status": "withdrawn",
                            "task": n.repo,
                            "attempt": poll_idle.attempt(n),
                            "trigger": n.trigger_id,
                        },
                        time.time(),
                    )
                )
        poll_idle.save(self.path, current)
        self.ledger = current

    def persist(self, pending: tuple[Notice, ...], finished: Sequence[Notice]) -> None:
        self.ledger = poll_idle.settled(self.ledger, pending, finished)
        poll_idle.save(self.path, self.ledger)


@dataclass
class StaleQueue:
    path: Path
    ledger: poll_stale.Ledger
    sink: Sink

    def keep(self, current: poll_stale.Ledger) -> None:
        if current == self.ledger:
            return
        triggers = {n.trigger_id for n in current.pending}
        gone = [n for n in self.ledger.pending if n.trigger_id not in triggers]
        poll_stale.save(self.path, current)
        self.ledger = current
        for n in gone:
            self.sink.write(stamp(poll_memory.withdrawn(n), time.time()))

    def persist(self, pending: tuple[Notice, ...], finished: Sequence[Notice]) -> None:
        now = int(time.time())
        self.ledger = poll_stale.settled(self.ledger, pending, finished, now)
        poll_stale.save(self.path, self.ledger)


def deliver_queue(
    queue: "IdleQueue | StaleQueue | StalledQueue",
    send: Callable[[Posting], None],
    delivery: PollDelivery,
    deadline: float,
    status: str,
) -> bool:
    until = deadline - BOARD_SECONDS
    pending = queue.ledger.pending
    posting = Posting(delivery, queue.sink, pending, queue.persist, time.time(), until)
    later = posting.reconcile(list(stored(pending).items()), (time.monotonic() + until) / 2)
    try:
        send(posting)
    except (OSError, ValueError) as exc:
        update_error(queue.sink, status, exc)
        posting.failed = True
    posting.finish_receipts(later)
    if posting.pending != queue.ledger.pending:
        queue.persist(posting.pending, ())
    return posting.failed


def poll_send_gate(
    delivery: PollDelivery, target: str | None, allowed: frozenset[str]
) -> str | None:
    sync = delivery.paths.config_home / "slimemold/config.toml"
    reason = clock_send_gate(sync, target, allowed, delivery.jobs, as_clock=delivery.as_clock)
    if reason is not None or target is None:
        return reason
    under_way = restart_record.under_way(delivery.paths.state_dir, target, time.time())
    return "restart-window" if under_way else None


def clock_send_gate(
    sync: Path,
    target: str | None,
    allowed: frozenset[str],
    jobs: Sequence[Job],
    *,
    as_clock: bool,
) -> str | None:
    if as_clock:
        policy = service_policy.installed_policy()
        if service_policy.pause_decision(policy.pause_marker).decision != "allowed":
            return "paused"
        allowed = allowed & recipient_list.ceiling(sync, policy)
    if target is None or target not in allowed:
        return "recipient-removed"
    if restart_near(jobs, [target], time.time()):
        return RESTART_WINDOW
    return provider_held(sync.parent, target)


def send_idle(switch: Path, queue: IdleQueue, posting: Posting) -> None:
    delivery = posting.delivery
    paths = delivery.paths
    threshold = poll_idle.settings(switch)
    if threshold is None:
        queue.advance(poll_idle.disabled(queue.ledger))
        posting.pending = queue.ledger.pending
        return
    watch = poll_idle.Watch.open(paths.state_dir, paths.env, posting.deadline)
    if watch is None:
        return
    recipients = idle_recipients(paths, delivery.services.clock_recipients)
    samples = watch.observe(recipients, threshold)
    if samples is None:
        return
    current, ready = poll_idle.advance(queue.ledger, samples)
    queue.advance(current)
    posting.pending = queue.ledger.pending
    for notice in posting.available(ready, lambda n: n.to):
        key = poll_idle.attempt(notice)
        fresh = watch.observe(recipients, threshold, only=key)
        if fresh is None:
            break
        current_threshold = poll_idle.settings(switch)
        if current_threshold != threshold:
            if current_threshold is None:
                queue.advance(poll_idle.disabled(queue.ledger))
                posting.pending = queue.ledger.pending
            break
        allowed = idle_recipients(paths, delivery.services.clock_recipients)
        hold = poll_send_gate(delivery, notice.to, allowed)
        if hold == "paused":
            posting.note(hold, target=notice.to)
            break
        if hold == "recipient-removed":
            fresh[key] = poll_idle.Sample("excluded")
        samples.update(fresh)
        current, still_due = poll_idle.advance(queue.ledger, samples)
        queue.advance(current)
        posting.pending = queue.ledger.pending
        if notice not in still_due or posting.out_of_time():
            continue
        if hold is not None:
            posting.note(hold, target=notice.to)
            continue
        if not watch.current():
            break
        posting.post(Letter(notice.to, (notice,), poll_idle.body(notice, fresh[key].minutes)))


@dataclass(frozen=True)
class StaleInputs:
    settings: PollSettings
    quiet_days: int
    parked: stale_pulls.Store
    stored: Mapping[str, pull_list.Entry]


def stale_inputs(
    config: Path, state: Path, settings: PollSettings | None = None
) -> StaleInputs | None:
    quiet_days = stale_pulls.load_quiet_days(config.with_name(stale_pulls.CONFIG))
    if quiet_days is None:
        return None
    settings = settings or poll_settings(config)
    parked = stale_pulls.load(state / stale_pulls.NAME)
    return StaleInputs(settings, quiet_days, parked, stored_pulls(settings, state))


def stale_view(inputs: StaleInputs, state: Path) -> poll_stale.View:
    claims = pull_claims.load(state / pull_claims.NAME)
    return poll_stale.view(
        inputs.settings,
        inputs.stored,
        inputs.parked,
        quiet_days=inputs.quiet_days,
        agent_now=poll_worker.agent_now(inputs.settings, claims),
    )


def preview_stale(
    config: Path, settings: PollSettings, paths: ClockPaths, allowed: frozenset[str] | None
) -> bool:
    state = paths.state_dir
    try:
        inputs = stale_inputs(config, state, settings)
        if inputs is None:
            return False
        seen = stale_view(inputs, state)
    except (ValueError, OSError) as exc:
        update_error(STDOUT, "stale-pulls-error", exc)
        return False
    try:
        _, ready = poll_stale.advance(
            poll_stale.load(state / poll_stale.NAME), seen, int(time.time())
        )
        recipients = idle_recipients(paths, allowed) if ready else frozenset()
    except (ValueError, OSError) as exc:
        to_stderr(json.dumps(error_event("poll", exc)))
        return True
    for agent in dict.fromkeys(n.to or "" for n in ready):
        mine, waiting = notice_batch(ready, agent)
        shown = (
            {"status": "preview", "to": [agent], "text": poll_stale.body(seen, mine, waiting)}
            if agent in recipients
            else {"status": "recipient-removed", "target": agent}
        )
        triggers = [n.trigger_id for n in mine]
        line = {"event": "poll", "kind": poll_stale.KIND, **shown, "triggers": triggers}
        STDOUT.write(stamp(line, time.time()))
    return False


def run_stale_round(
    config: Path, delivery: PollDelivery, sink: Sink, deadline: float, *, listed: bool
) -> bool:
    state = delivery.paths.state_dir
    path = state / poll_stale.NAME

    def look() -> StaleView | None:
        try:
            if not listed or load_poll(config) != delivery.settings:
                return None
            inputs = stale_inputs(config, state, delivery.settings)
            return None if inputs is None else (stale_view(inputs, state), inputs.stored)
        except (OSError, ValueError):
            return None

    try:
        looked = look()
        if looked is None:
            needed = poll_stale.awaits_receipt(path)
        else:
            needed = bool(looked[0].sure) or path.exists()
        if not needed:
            return False
        with alerts_lock(state / poll_stale.LOCK):
            queue = StaleQueue(path, poll_stale.load(path), sink)
            send = partial(send_stale, look, queue)
            return deliver_queue(queue, send, delivery, deadline, "stale-nudge-error")
    except BlockingIOError:
        return False
    except (OSError, ValueError) as exc:
        update_error(sink, "stale-nudge-error", exc)
        return True


def send_stale(look: Callable[[], StaleView | None], queue: StaleQueue, posting: Posting) -> None:
    delivery = posting.delivery

    def refresh() -> tuple[poll_stale.View, tuple[Notice, ...]] | None:
        looked = look()
        if looked is None:
            return None
        seen, stored = looked
        told = stale_pulls.remaining(queue.ledger.told, delivery.settings, stored)
        ledger, ready = poll_stale.advance(replace(queue.ledger, told=told), seen, int(time.time()))
        queue.keep(ledger)
        posting.pending = queue.ledger.pending
        return seen, ready

    first = refresh()
    if first is None:
        return
    agents = dict.fromkeys(n.to for n in first[1])
    for agent in posting.available(agents, lambda agent: agent):
        allowed = idle_recipients(delivery.paths, delivery.services.clock_recipients)
        hold = poll_send_gate(delivery, agent, allowed)
        if hold is not None:
            posting.note(hold, target=agent)
            if hold == "paused":
                break
            continue
        current = refresh()
        if current is None:
            break
        seen, ready = current
        mine, waiting = notice_batch(ready, agent or "")
        if mine and not posting.out_of_time():
            posting.post(Letter(agent, mine, poll_stale.body(seen, mine, waiting)))


TASK_ERRORS = (ValueError, OSError, TypeError, KeyError, RecursionError, OverflowError)
STALLED_ERROR = "stalled-task-error"
StalledSample = tuple[poll_stalled.View, stalled_probe.Observation | None]


@dataclass(frozen=True)
class StalledRound:
    switch: Path
    paths: ClockPaths
    hours: int

    @property
    def sync(self) -> Path:
        return self.paths.config_home / "slimemold/config.toml"

    def rule_current(self) -> bool:
        return poll_stalled.settings(self.switch) == self.hours

    def look(self, deadline: float) -> StalledSample | None:
        if time.monotonic() + stalled_probe.READ_SECONDS > deadline:
            return None
        if not self.rule_current():
            return None
        sync = load_settings(self.sync, account_home=self.paths.home)
        recipients = recipient_list.listed(self.sync, sync)
        agents = load_agents(sync.agents_dir)
        if deadline - time.monotonic() < stalled_probe.READ_SECONDS:
            return None
        path = self.sync.with_name(work.CONFIG)
        listed, settings = work.read_tasks(path, self.paths.env, int(time.time()))
        if listed.value is None:
            raise ValueError(f"{work.CONFIG}: the task list could not be read")
        observed = stalled_probe.observe(
            agents, self.paths.state_dir, self.paths.env, self.hours, deadline
        )
        if (
            not self.rule_current()
            or work.settings(path) != settings
            or load_settings(self.sync, account_home=self.paths.home) != sync
            or recipient_list.listed(self.sync, sync) != recipients
            or load_agents(sync.agents_dir) != agents
        ):
            return None
        if observed is not None and not observed.current():
            observed = None
        return (
            poll_stalled.View(
                poll_stalled.tasks(listed.value),
                frozenset(a.name for a in agents),
                recipients,
                None if observed is None else observed.activity,
                int(time.time()) if observed is None else observed.observation_time,
                self.hours,
            ),
            observed,
        )


def preview_stalled(
    config: Path, paths: ClockPaths, allowed: frozenset[str] | None, deadline: float
) -> bool:
    switch = config.with_name(poll_stalled.CONFIG)
    try:
        hours = poll_stalled.settings(switch)
        if hours is None or (sample := StalledRound(switch, paths, hours).look(deadline)) is None:
            return False
        view, _ = sample
        ledger = poll_stalled.load(paths.state_dir / poll_stalled.NAME)
        _, ready = poll_stalled.advance(ledger, view)
        for agent in dict.fromkeys(n.to for n in ready if n.to is not None):
            if allowed is not None and agent not in allowed:
                continue
            mine, waiting = notice_batch(ready, agent)
            line = {
                "event": "poll",
                "status": "preview",
                "kind": poll_stalled.KIND,
                "to": [agent],
                "text": poll_stalled.body(mine, waiting, view.now),
                "triggers": [n.trigger_id for n in mine],
            }
            STDOUT.write(stamp(line, time.time()))
    except TASK_ERRORS as exc:
        update_error(STDOUT, STALLED_ERROR, exc)
        return True
    return False


@dataclass
class StalledQueue:
    path: Path
    ledger: poll_stalled.Ledger
    sink: Sink

    def keep(self, current: poll_stalled.Ledger) -> None:
        if current == self.ledger:
            return
        live = {n.trigger_id for n in current.pending}
        gone = [n for n in self.ledger.pending if n.trigger_id not in live]
        poll_stalled.save(self.path, current)
        self.ledger = current
        for n in gone:
            self.sink.write(
                stamp(
                    {
                        "event": "poll",
                        "status": "withdrawn",
                        "kind": n.kind,
                        "task": n.repo,
                        "trigger": n.trigger_id,
                    },
                    time.time(),
                ),
                n.trigger_id,
            )

    def persist(self, pending: tuple[Notice, ...], finished: Sequence[Notice]) -> None:
        self.ledger = poll_stalled.settled(self.ledger, pending, finished, int(time.time()))
        try:
            poll_stalled.save(self.path, self.ledger)
        except OSError:
            poll_stalled.save(self.path, self.ledger)


def run_stalled_round(config: Path, delivery: PollDelivery, sink: Sink, deadline: float) -> bool:
    switch = config.with_name(poll_stalled.CONFIG)
    state = delivery.paths.state_dir
    try:
        if time.monotonic() >= deadline - BOARD_SECONDS:
            return False
        hours = poll_stalled.settings(switch)
        if hours is None:
            return False
        with alerts_lock(state / poll_stalled.LOCK):
            path = state / poll_stalled.NAME
            queue = StalledQueue(path, poll_stalled.load(path), sink)
            round_ = StalledRound(switch, delivery.paths, hours)
            return deliver_queue(
                queue, partial(send_stalled, round_, queue), delivery, deadline, STALLED_ERROR
            )
    except BlockingIOError:
        return False
    except TASK_ERRORS as exc:
        update_error(sink, STALLED_ERROR, exc)
        return True


def send_stalled(round_: StalledRound, queue: StalledQueue, posting: Posting) -> None:
    def refresh() -> tuple[StalledSample, tuple[Notice, ...]] | None:
        sample = round_.look(posting.deadline)
        if sample is None:
            return None
        view, observed = sample
        delivery = posting.delivery
        recipients = view.recipients
        if delivery.services.clock_recipients is not None:
            recipients &= delivery.services.clock_recipients
        if delivery.as_clock:
            recipients &= recipient_list.ceiling(round_.sync, service_policy.installed_policy())
        view = replace(view, recipients=recipients)
        current, ready = poll_stalled.advance(queue.ledger, view)
        queue.keep(current)
        posting.pending = current.pending
        return (view, observed), ready

    first = refresh()
    if first is None:
        return
    delivery = posting.delivery
    agents = dict.fromkeys(n.to for n in first[1] if n.to is not None)
    original = {n.trigger_id for n in first[1]}
    for agent in posting.available(agents, lambda agent: agent):
        allowed = idle_recipients(delivery.paths, delivery.services.clock_recipients)
        hold = poll_send_gate(delivery, agent, allowed)
        if hold is not None:
            posting.note(hold, target=agent)
            if hold == "paused":
                break
            continue
        fresh = refresh()
        if fresh is None:
            break
        (view, observed), ready = fresh
        mine, waiting = notice_batch([n for n in ready if n.trigger_id in original], agent)
        allowed = idle_recipients(delivery.paths, delivery.services.clock_recipients)
        hold = poll_send_gate(delivery, agent, allowed)
        if hold is not None:
            posting.note(hold, target=agent)
            if hold == "paused":
                break
            continue
        if not round_.rule_current():
            break
        if mine and observed is not None and observed.current() and not posting.out_of_time():
            posting.post(Letter(agent, mine, poll_stalled.body(mine, waiting, view.now)))


def task_error(sink: Sink, error: Exception) -> None:
    reason = (
        str(error) if isinstance(error, task_list.ReadError) else "task config or state unavailable"
    )
    sink.write(stamp({"event": "poll", "status": "tasks-unread", "reason": reason}, time.time()))


def task_queue(
    switch: Path, delivery: PollDelivery, deadline: float, *, apply: bool
) -> tuple[task_list.Settings, poll_tasks.Ledger] | None:
    config = task_list.settings(switch)
    if config is None:
        return None
    directory = delivery.paths.state_dir
    ledger = poll_tasks.load(directory / poll_tasks.NAME)
    attempted = poll_tasks.last_attempt(directory)
    now = int(time.time())
    if attempted is not None and 0 <= now - attempted < poll_tasks.INTERVAL:
        return (
            (config, ledger)
            if (ledger.read_at, ledger.config) == (attempted, config.fingerprint)
            else None
        )
    if deadline - time.monotonic() < task_list.SECONDS:
        return None
    if apply:
        poll_tasks.reserve(directory, now)
        if deadline - time.monotonic() < task_list.SECONDS:
            return None
    items = task_list.read(config, delivery.paths.env)
    if task_list.settings(switch) != config:
        return None
    current = poll_tasks.reconcile(ledger, items, config.fingerprint, now)
    if apply:
        poll_tasks.save(directory / poll_tasks.NAME, current)
    return config, current


def task_send_gate(
    switch: Path, config: task_list.Settings, delivery: PollDelivery, target: str
) -> str | None:
    allowed = idle_recipients(delivery.paths, delivery.services.clock_recipients)
    if task_list.settings(switch) != config:
        return "settings-changed"
    return poll_send_gate(delivery, target, allowed)


def task_preview(
    config: Path,
    settings: PollSettings,
    paths: ClockPaths,
    recipients: frozenset[str] | None,
    deadline: float,
) -> None:
    switch = config.with_name(task_list.CONFIG)
    try:
        if not switch.exists():
            return
        sync = load_settings(paths.config_home / "slimemold/config.toml", account_home=paths.home)
        delivery = PollDelivery(
            settings,
            Services(paths.env, recipients, paths.config_home / "slimemold"),
            scheduled(sync.schedule_file),
            paths,
            recipients is not None,
            [],
        )
        queue = task_queue(switch, delivery, deadline, apply=False)
        if queue:
            for target, batch in poll_tasks.batches(queue[1]).items():
                if deadline - time.monotonic() < BOARD_SECONDS:
                    break
                hold = task_send_gate(switch, queue[0], delivery, target)
                if (
                    hold in ("paused", "settings-changed")
                    or deadline - time.monotonic() < BOARD_SECONDS
                ):
                    break
                if hold is None:
                    STDOUT.write(
                        stamp(
                            {
                                "event": "poll",
                                "status": "preview",
                                "kind": "task-pickup",
                                "to": [target],
                                "text": poll_tasks.body(batch),
                            },
                            time.time(),
                        )
                    )
    except TASK_ERRORS as exc:
        task_error(STDOUT, exc)


def task_round(config: Path, delivery: PollDelivery, sink: Sink, deadline: float) -> None:
    switch = config.with_name(task_list.CONFIG)
    try:
        if not switch.exists():
            return
        with alerts_lock(delivery.paths.state_dir / "tasks.lock"):
            queue = task_queue(switch, delivery, deadline, apply=True)
            if queue:
                deliver_tasks(switch, delivery, sink, deadline, queue)
    except BlockingIOError:
        pass
    except TASK_ERRORS as exc:
        task_error(sink, exc)


@dataclass
class TaskOutbox:
    path: Path
    ledger: poll_tasks.Ledger
    sink: Sink

    def keep(self, ledger: poll_tasks.Ledger) -> None:
        poll_tasks.save(self.path, ledger)
        self.ledger = ledger

    def note(self, status: str, target: str, count: int, **more: object) -> None:
        self.sink.write(
            stamp(
                {
                    "event": "poll",
                    "kind": "task-pickup",
                    "status": status,
                    "target": target,
                    "count": count,
                    "apply": True,
                    **more,
                },
                time.time(),
            )
        )

    def settle(self, batch: Sequence[poll_tasks.Entry], state: str, message: str | None) -> None:
        self.keep(poll_tasks.settle(self.ledger, batch, state, message))
        target = batch[0].to
        exhausted = sum(e.tries + 1 == TRIES for e in batch) if state == FAILED else 0
        if exhausted:
            self.note(
                "gave-up", target, exhausted, reason="delivery attempts exhausted", message=message
            )
        if remaining := len(batch) - exhausted:
            status = "sent" if state == DONE else "send-failed" if state == FAILED else "waiting"
            self.note(status, target, remaining, message=message)


def deliver_tasks(
    switch: Path,
    delivery: PollDelivery,
    sink: Sink,
    deadline: float,
    queue: tuple[task_list.Settings, poll_tasks.Ledger],
) -> None:
    config, ledger = queue
    outbox = TaskOutbox(delivery.paths.state_dir / poll_tasks.NAME, ledger, sink)

    groups = deque(poll_tasks.receipts(ledger).items())

    def check_receipts(until: float) -> None:
        while groups and until - time.monotonic() >= BOARD_SECONDS:
            if task_list.settings(switch) != config or until - time.monotonic() < BOARD_SECONDS:
                return
            (target, receipt_id), batch = groups.popleft()
            try:
                state = wake(
                    delivery.services.board("receipts", receipt_id).get("receipts"), target
                )
            except SEND_ERRORS:
                state = FAILED
            if state == DONE or (state == FAILED and held(delivery, target) is None):
                outbox.settle(batch, state, receipt_id)

    batches = poll_tasks.batches(ledger)
    left = deadline - time.monotonic()
    until = deadline - left / 2 if batches else deadline
    if groups and batches and BOARD_SECONDS <= left < 2 * BOARD_SECONDS:
        until = deadline if ledger.receipt_first else until
        outbox.keep(replace(ledger, receipt_first=not ledger.receipt_first))
    check_receipts(until)
    for target, batch in batches.items():
        if deadline - time.monotonic() < BOARD_SECONDS:
            break
        letter = Letter(target, (), poll_tasks.body(batch))
        if held(delivery, target) == "paused":
            break
        hold = task_send_gate(switch, config, delivery, target)
        if hold in ("paused", "settings-changed") or deadline - time.monotonic() < BOARD_SECONDS:
            break
        if hold:
            outbox.note(hold, target, len(batch))
            continue
        try:
            message, state = post_letter(delivery, letter)
        except SEND_ERRORS:
            message, state = None, FAILED
        outbox.settle(batch, state, message)
    check_receipts(deadline)
    if groups and task_list.settings(switch) == config:
        ledger = outbox.ledger
        unchecked = {key for key, _ in groups}
        first = tuple(sorted(ledger.entries, key=lambda e: (e.to, e.message) not in unchecked))
        if first != ledger.entries:
            outbox.keep(replace(ledger, entries=first))


def run_start_check() -> int:
    decision = service_policy.installed_start_decision()
    print(
        json.dumps({"schema_version": 1, "decision": decision.decision, "reason": decision.reason})
    )
    return {"allowed": 0, "paused": 75, "unavailable": 69}[decision.decision]


def run_sync(args: argparse.Namespace) -> int:
    try:
        settings = load_settings(args.config)
        if args.rules_commit is not None:
            for line in synchronize_rules(
                settings, args.config, args.rules_commit, overwrite=args.overwrite_rules
            ):
                print(line)
            warn_recipients(args.config, settings)
            warn(recipient_list.entry_notes(args.config, settings, args.rules_commit))
            return 0
        if args.overwrite_rules:
            raise ValueError("--overwrite-rules requires --rules-commit")
        notice = skipped_rules(settings, args.config)
        spore_levels.load_levels(settings.agents_dir)
        synced = provider_out.sync_available(args.config, time.time)
    except (ValueError, OSError) as exc:
        print(f"slimemold sync: {exc}", file=sys.stderr)
        return 1
    if notice:
        print(notice)
    if synced.warning:
        print(synced.warning)
    names = [agent.name for agent in synced.agents]
    print(f"Synced {len(names)} agents: {', '.join(names)}")
    for line in provider_plan.sync_lines(
        synced.agents, synced.before, synced.after, synced.nightly
    ):
        print(line)
    if rowless := provider_out.rowless(settings.agents_dir, synced.agents):
        print(
            f"No single row of strengths.toml fits: {', '.join(rowless)}. They wait when their "
            "provider is out; name a row with `strength` in agent.toml."
        )
    warn_recipients(args.config, settings)
    return 0


def copy_notes(config: Path, settings: SyncSettings) -> list[str]:
    try:
        allowed = recipient_list.listed(config, settings)
    except recipient_list.Damaged:
        return []
    return alert_copies.notes(config.absolute().parent / alert_copies.CONFIG, allowed)


def warn_recipients(config: Path, settings: SyncSettings) -> None:
    warn([*recipient_list.notes(config, settings), *copy_notes(config, settings)])


def warn(notes: Sequence[str]) -> None:
    for note in notes:
        print(f"slimemold sync: warning: {note}", file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    claim = args.command == "spore" and args.spore_action == "claim"
    if claim and args.retry is not None and args.attempt is None:
        parser.error("claim --retry requires --attempt")
    if args.command == "spore" and args.spore_action == "finish":
        if args.attempt is None and (args.summary is None or args.retry is not None):
            parser.error("worker finish requires --summary; --retry requires --attempt")
        if args.attempt is not None and args.summary is not None:
            parser.error("finish --attempt observes the worker's report; do not pass --summary")
    if args.command == "waiting":
        if args.as_clock and (args.config or args.state_dir):
            parser.error("--as-clock uses installed policy and fixed config/state locations")
        if not args.key.strip():
            parser.error("key must not be empty")
    if args.command == "exit":
        try:
            print(request_exit(os.environ))
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            print(f"slimemold exit: refused: {exc}", file=sys.stderr)
            return 1
    if args.command in ("tick", "nudge", "poll"):
        return clock_command(args)
    queries: dict[str, Callable[[], int]] = {
        "sync": partial(run_sync, args),
        "health": partial(run_health, args),
        "log": partial(run_query, args),
        "status": partial(run_query, args),
        "trace": partial(run_query, args),
        "selfcheck": partial(run_selfcheck, args),
        "policy": run_start_check,
        "pr": lambda: run_pr(args),
        "pulls": lambda: run_pulls(args),
        "waiting": lambda: run_waiting(args),
        "work": lambda: run_work(args),
        "pace": lambda: pace_cli.run(args, clock_state_dir(args.state_dir), time.time()),
        "dispatch": lambda: run_dispatch(args),
        "spore": lambda: run_spore(args),
        "resources": lambda: resource_cli.run(args),
        "usage": lambda: usage_cli.run(args),
        "fork": lambda: fork_start.run(args, os.environ, sys.stdin.buffer),
        "sessions": lambda: terminal.run_sessions(args),
        "attach": lambda: terminal.run_attach(args, start_for_attach, fork_for_attach),
        "cycle": lambda: run_cycle(args),
        "restart": lambda: run_restart(args),
        "provider": lambda: run_provider(args),
    }
    if args.command in queries:
        return queries[args.command]()
    return 0
