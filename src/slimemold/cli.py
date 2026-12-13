import argparse
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path

from slimemold import __version__, leftover_alerts, queries, service_policy, trace_links, triggers
from slimemold import claims as pull_claims
from slimemold._build import ARCHIVED, build_of
from slimemold.alerts import (
    BATCH,
    CLEANUP_TIMEOUT,
    SEND_TIMEOUT,
    Alert,
    Retained,
    alerts,
    load_position,
    load_room,
    save_position,
    send,
)
from slimemold.alerts import lock as alerts_lock
from slimemold.bindings import BINDINGS_FILE, binding_store
from slimemold.clock_io import ServiceError, Services, child_environment, inventory
from slimemold.digest import (
    Progress,
    Sources,
    backlog_of,
    draft,
    listing,
    load_progress,
    save_progress,
)
from slimemold.digest import load_settings as load_digest
from slimemold.digest import read as read_notes
from slimemold.events import STDOUT, Sink, render, stamp
from slimemold.github import Unreachable, fetch, token_for
from slimemold.health import DAY, JOBS, LABEL, Observations, document, launchd_state, unreadable
from slimemold.journal import BusyError, Journal, message_id, tick_lock
from slimemold.layout import valid_name
from slimemold.leftover_sessions import inspect as leftover_sessions
from slimemold.nudge import (
    NudgeSettings,
    State,
    decide,
    members_from,
    message,
    restart_near,
    trigger_id,
)
from slimemold.poll import load_settings as load_poll
from slimemold.poll import survey
from slimemold.restart_health import HOLD_LOOKBACK, read_restart_evidence
from slimemold.schedule import Job, parse_schedule
from slimemold.self_exit import caller, processes, request_exit
from slimemold.selfcheck import attempt, config_parses, jobs_loaded, store_opens
from slimemold.selfcheck import document as selfcheck_document
from slimemold.store import (
    NAME,
    STORE_ERRORS,
    Clock,
    Page,
    Run,
    connect,
    contended,
    finished_after,
    latest_seq,
    new_run_id,
    prune,
    record_observation,
    recording,
    window,
)
from slimemold.sync import load_settings, synchronize
from slimemold.tick import Dispatch, TickExpired, tick

PROBLEM_LIMIT = 20
RETENTION = 30 * DAY
PRUNE_RUNS = 200
BUILD = build_of(__version__, ARCHIVED)
CLOCK_ERRORS = (ValueError, OSError, TickExpired, ServiceError)
POLL_SECONDS = 45


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="slimemold", description="Run a fleet of coding agents.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {BUILD.version}")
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
    poll = commands.add_parser(
        "poll", help="preview what the fleet's pull requests and main branches call for"
    )
    pr = commands.add_parser("pr", help="tell the poll which agent a pull request belongs to")
    claim = pr.add_subparsers(dest="pr_command", required=True).add_parser(
        "claim", help="record the calling fleet agent as a pull request's agent"
    )
    claim.add_argument("url", help="https://github.com/<owner>/<repo>/pull/<number>")
    for command in (poll, claim):
        command.add_argument("--config", type=Path, default=config_home / "slimemold" / "poll.toml")
        command.add_argument("--state-dir", type=Path, help="clock state directory")
    policy = commands.add_parser("policy", help="inspect the installed clock policy")
    policy_commands = policy.add_subparsers(dest="policy_command", required=True)
    check = policy_commands.add_parser("start-check", help="check whether a fleet launch may start")
    check.add_argument("--json", action="store_true", help="print one JSON decision (always on)")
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
    return parser


@dataclass(frozen=True)
class ClockPaths:
    home: Path
    config_home: Path
    state_dir: Path
    env: dict[str, str]


def clock_paths(args: argparse.Namespace) -> ClockPaths:
    if args.as_clock:
        if any((args.config, getattr(args, "schedule", None), args.state_dir)):
            raise ValueError("--as-clock uses installed policy and fixed config/state locations")
        home = service_policy.service_home()
        env = {
            "HOME": str(home),
            "PATH": "/opt/bin:/opt/homebrew/bin:/usr/bin:/bin",
            "LANG": "en_US.UTF-8",
        }
    else:
        home, env = Path.home(), child_environment(os.environ)
    config_home = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    state_home = Path(env.get("XDG_STATE_HOME") or home / ".local/state")
    return ClockPaths(
        home, config_home, (args.state_dir or state_home / "slimemold/clock").absolute(), env
    )


def run_tick(
    args: argparse.Namespace, paths: ClockPaths, recipients: frozenset[str] | None, sink: Sink
) -> int:
    schedule: Path | None = args.schedule
    if schedule is None:
        settings = load_settings(
            args.config or paths.config_home / "slimemold/config.toml", account_home=paths.home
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
            and (paths.config_home / "bellhop/config.toml").resolve()
            != settings.bellhop_config.resolve()
        ):
            raise ValueError("bellhop_config does not match the current bellhop instance")
    dispatch = Dispatch(Journal(paths.state_dir), Services(paths.env, recipients))
    return tick(schedule, dispatch, apply=args.apply, sink=sink)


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
    launchd = launchd_state(args.launchd_label, os.getuid())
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
    home = Path.home()
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    state_home = Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state")
    config = args.config or config_home / "slimemold/config.toml"
    store = (args.state_dir or state_home / "slimemold/clock").absolute() / NAME
    checks = [
        attempt("binary_starts", lambda: f"slimemold {BUILD.version}"),
        attempt("config_parses", partial(config_parses, config, home)),
        attempt("store_opens", partial(store_opens, store)),
        attempt("jobs_loaded", partial(jobs_loaded, args.launchd_label, os.getuid())),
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
    args: argparse.Namespace, paths: ClockPaths, recipients: frozenset[str] | None, sink: Sink
) -> int:
    settings = load_settings(
        args.config or paths.config_home / "slimemold/config.toml", account_home=paths.home
    )
    if settings.nudge is None:
        sink.write(stamp({"event": "nudge", "status": "disabled"}, time.time()))
        return 0
    if recipients is not None:
        recipients = recipients & settings.clock_recipients
    services = Services(paths.env, recipients)
    for member in settings.nudge.members:
        services.check_recipient(member)
    jobs, errors = parse_schedule(
        settings.schedule_file.read_text() if settings.schedule_file else ""
    )
    if errors:
        raise ValueError(f"{settings.schedule_file}: " + "; ".join(errors))
    path = paths.state_dir / "nudge.json"
    try:
        with tick_lock(paths.state_dir) if args.apply else contextlib.nullcontext():
            event, state = nudge_once(
                settings.nudge, jobs, services, State.load(path), apply=args.apply
            )
            sink.write(event, trigger_id(event, os.urandom(4).hex()))
            if args.apply:
                state.save(path)
    except BusyError as exc:
        busy = {"event": "nudge", "status": "busy-lock", "reason": str(exc)}
        sink.write(stamp(busy, time.time()))
    return 0


def receipt(reply: Mapping[str, object]) -> str | None:
    sent = reply.get("message")
    try:
        return message_id(sent.get("id") if isinstance(sent, dict) else None)
    except ValueError:
        return None


def nudge_once(
    nudge: NudgeSettings,
    jobs: Sequence[Job],
    services: Services,
    state: State,
    *,
    apply: bool,
) -> tuple[dict[str, object], State]:
    now = time.time()
    sessions = inventory(services.call("bellhop", "sessions"), "sessions")
    decision = decide(
        nudge,
        state,
        members_from(sessions, nudge.members),
        now,
        restarting=restart_near(jobs, nudge.members, now),
    )
    event = {"event": "nudge", "status": decision.status, "target": decision.target, "apply": apply}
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


def run_clock(args: argparse.Namespace) -> int:
    paths = clock_paths(args)
    store = paths.state_dir / NAME
    recipients = None
    policy_error = None
    if args.as_clock:
        try:
            policy = service_policy.installed_policy()
        except service_policy.POLICY_ERRORS as exc:
            policy_error = exc
        else:
            decision = service_policy.pause_decision(policy.pause_marker)
            if decision.decision != "allowed":
                report_pause(args.command, store, decision, apply=args.apply)
                return 0
            recipients = policy.recipients

    command = run_tick if args.command == "tick" else run_nudge

    def execute(sink: Sink) -> int:
        if policy_error is not None:
            raise policy_error
        return command(args, paths, recipients, sink)

    if not args.apply:
        return execute(STDOUT)
    with recorded(store, f"clock-{args.command}", service=args.as_clock) as run, failing(run):
        run.exit = execute(Sink(record=run.record))
    if args.as_clock and args.command == "nudge" and not run.failure:
        prune_history(store, int(time.time()) - RETENTION)
        send_alerts(paths, store)
        if policy_error is None:
            send_digest(paths, datetime.now())
    return 1 if run.failure else run.exit


def send_digest(paths: ClockPaths, now: datetime) -> None:
    try:
        with alerts_lock(paths.state_dir / "digest.lock"):
            deliver_digest(paths, now)
    except BlockingIOError:
        return
    except (*STORE_ERRORS, subprocess.SubprocessError, RuntimeError) as exc:
        to_stderr(json.dumps(error_event("digest", exc)))


def deliver_digest(paths: ClockPaths, now: datetime) -> None:
    state = paths.state_dir / "digest.json"
    settings = load_digest(paths.config_home / "slimemold/digest.toml", paths.home)
    if settings is None:
        state.unlink(missing_ok=True)
        return
    progress = load_progress(state)
    if progress is None or progress.pending is None:
        drafted = draft(
            settings,
            progress,
            Sources(
                listing(settings.watch),
                None if settings.backlog is None else backlog_of(read_notes(settings.backlog)),
                {name: read_notes(file) for name, file in settings.next},
            ),
            now,
        )
        if drafted != progress:
            save_progress(state, drafted)
        progress = drafted
    pending = progress.pending
    if pending is None:
        return
    key = f"slimemold-digest-{pending.date}"
    reported = pending.seen
    try:
        send(pending.room, Alert(key, pending.text, 0), paths.env)
    except Retained as exc:
        kept = {"event": "digest", "status": exc.status, "key": key, "error": str(exc)}
        to_stderr(render(kept, time.time()))
        reported = progress.seen if exc.status == "undeliverable" else pending.seen
    save_progress(state, Progress(f"{now:%Y-%m-%d}", reported))


def send_alerts(paths: ClockPaths, store: Path) -> None:
    try:
        with alerts_lock(paths.state_dir / "alerts.lock"):
            deliver_alerts(paths, store)
    except BlockingIOError:
        return
    except (*STORE_ERRORS, subprocess.SubprocessError, RuntimeError) as exc:
        to_stderr(json.dumps(error_event("alert", exc)))


def alert_time_left(deadline: float) -> float:
    return deadline - time.monotonic() - CLEANUP_TIMEOUT


def deliver_one_alert(paths: ClockPaths, room: str, alert: Alert, *, timeout: float) -> None:
    try:
        send(room, alert, paths.env, timeout=timeout)
    except Retained as exc:
        kept = {"event": "alert", "status": exc.status, "key": alert.key, "error": str(exc)}
        to_stderr(render(kept, time.time()))


def deliver_alerts(paths: ClockPaths, store: Path) -> None:
    deadline = time.monotonic() + BATCH * (SEND_TIMEOUT + CLEANUP_TIMEOUT)
    position = paths.state_dir / "alerts.json"
    room = load_room(paths.config_home / "slimemold/alerts.toml")
    if room is None:
        position.unlink(missing_ok=True)
        return
    after = load_position(position)
    if after is None:
        save_position(position, latest_seq(store))
        return
    page = finished_after(store, after)
    due = alerts(page, after)
    for alert in due[:BATCH]:
        timeout = alert_time_left(deadline)
        if timeout <= 0:
            return
        deliver_one_alert(paths, room, alert, timeout=timeout)
        save_position(position, alert.through)
    if alert_time_left(deadline) <= 0:
        return
    seen = [r.seq for r in page.records if r.entry.kind == "run-finish"]
    end = max([after, *seen, *(alert.through for alert in due)])
    if len(due) <= BATCH and end > after:
        save_position(position, end)
    if len(due) < BATCH:
        deliver_leftover_alerts(paths, room, BATCH - len(due), deadline)


def deliver_leftover_alerts(paths: ClockPaths, room: str, slots: int, deadline: float) -> None:
    if not leftover_alerts.enabled(paths.config_home / "slimemold" / leftover_alerts.CONFIG):
        return
    if service_policy.installed_start_decision().decision != "allowed":
        return
    state = paths.state_dir / leftover_alerts.STATE
    handled = leftover_alerts.load_handled(state)
    timeout = min(leftover_alerts.SCAN_TIMEOUT, alert_time_left(deadline))
    if timeout <= 0:
        return
    report = leftover_alerts.observe(
        paths.state_dir / "launches", binding_store(paths.env), paths.env, timeout
    )
    for alert in leftover_alerts.candidates(report, handled)[:slots]:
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


def prune_history(store: Path, before: int) -> None:
    try:
        with closing(connect(store)) as connection:
            prune(connection, before, JOBS, PRUNE_RUNS)
    except STORE_ERRORS as exc:
        if not contended(exc):
            to_stderr(json.dumps(error_event("prune-history", exc)))


def clock_command(args: argparse.Namespace) -> int:
    try:
        return run_clock(args)
    except CLOCK_ERRORS as exc:
        to_stderr(json.dumps(error_event(args.command, exc)))
        return 1


def claims_dir(state_dir: Path | None) -> Path:
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return (state_dir or state_home / "slimemold/clock").absolute()


def calling_agent() -> str:
    try:
        agent = caller(binding_store(os.environ), os.getpid(), processes()).agent
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise ValueError(f"no fleet agent's session is calling ({exc})") from None
    if not isinstance(agent, str) or not valid_name(agent):
        raise ValueError("the calling session's agent has no usable name")
    return agent


def run_claim(args: argparse.Namespace) -> int:
    directory = claims_dir(args.state_dir)
    try:
        slug, number = pull_claims.parse(args.url)
        settings = load_poll(args.config)
        if settings is None:
            raise ValueError(f"the poll is off: {args.config} does not exist")
        agent = calling_agent()
        with pull_claims.locked(directory):
            held = pull_claims.load(directory / pull_claims.NAME)
            after = pull_claims.claimed(settings, held, slug, number, agent)
            pull_claims.save(directory / pull_claims.NAME, after)
    except (ValueError, OSError) as exc:
        print(f"slimemold pr claim: {exc}", file=sys.stderr)
        return 1
    status = "claimed" if after != held else "already-claimed"
    claim = {"event": "claim", "status": status, "repo": slug, "number": number, "agent": agent}
    STDOUT.write(stamp(claim, time.time()))
    return 0


def run_poll(config: Path, state_dir: Path | None) -> int:
    now = time.time()
    try:
        settings = load_poll(config)
        claims = pull_claims.load(claims_dir(state_dir) / pull_claims.NAME) if settings else {}
    except (ValueError, OSError) as exc:
        to_stderr(json.dumps(error_event("poll", exc)))
        return 1
    if settings is None:
        STDOUT.write(stamp({"event": "poll", "status": "disabled"}, now))
        return 0
    deadline = time.monotonic() + POLL_SECONDS
    lines, failed = survey(
        settings,
        lambda repo: fetch(repo.slug, token_for(repo.slug, os.environ)),
        Unreachable,
        lambda: time.monotonic() >= deadline,
        claims,
    )
    for line in lines:
        STDOUT.write(stamp(line, now))
    return int(failed)


def run_start_check() -> int:
    decision = service_policy.installed_start_decision()
    print(
        json.dumps({"schema_version": 1, "decision": decision.decision, "reason": decision.reason})
    )
    return {"allowed": 0, "paused": 75, "unavailable": 69}[decision.decision]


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
    queries: dict[str, Callable[[], int]] = {
        "health": partial(run_health, args),
        "log": partial(run_query, args),
        "status": partial(run_query, args),
        "trace": partial(run_query, args),
        "selfcheck": partial(run_selfcheck, args),
        "policy": run_start_check,
        "poll": lambda: run_poll(args.config, args.state_dir),
        "pr": lambda: run_claim(args),
    }
    if args.command in queries:
        return queries[args.command]()
    if args.command == "sync":
        try:
            names = synchronize(load_settings(args.config))
        except (ValueError, OSError) as exc:
            print(f"slimemold sync: {exc}", file=sys.stderr)
            return 1
        print(f"Synced {len(names)} agents: {', '.join(names)}")
    return 0
