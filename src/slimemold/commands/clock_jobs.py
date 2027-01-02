import argparse
import json
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path
from uuid import uuid4

from slimemold.adapters.antigravity import antigravity_ends
from slimemold.commands import common as _common
from slimemold.commands import poll_rounds as _poll_rounds
from slimemold.commands import resource_cli, usage_cli
from slimemold.config import recipient_list, service_policy
from slimemold.config.sync import Settings as SyncSettings
from slimemold.config.sync import load_settings, parse_settings, rendered_wake_agents
from slimemold.diagnostics import (
    alert_copies,
    cleanup_store,
    digest_tasks,
    leftover_alerts,
    leftover_coverage,
    resource_delivery,
    resource_policy,
    usage_config,
)
from slimemold.diagnostics.alerts import (
    BATCH,
    CLEANUP_TIMEOUT,
    SEND_TIMEOUT,
    Alert,
    DamagedPosition,
    Retained,
    alerts,
    attached_idle_alerts,
    forced_alerts,
    load_position,
    load_room,
    reset_alert,
    save_position,
)
from slimemold.diagnostics.alerts import lock as alerts_lock
from slimemold.diagnostics.digest import (
    MISSING_REASON_NONE,
    MISSING_REASON_UNREADABLE,
    DigestSettings,
    JobText,
    MergedRepos,
    Pending,
    Progress,
    ReleasedRepos,
    Sources,
    TaskCounts,
    TaskSettings,
    clean_field,
    digest_since,
    draft,
    due,
    job_text_from_row,
    load_progress,
    merged_repos,
    released_repos,
    releases_since,
    save_progress,
    summarize_usage,
)
from slimemold.diagnostics.digest import load_settings as load_digest
from slimemold.diagnostics.digest_kinds import count_kinds
from slimemold.diagnostics.health import (
    JOBS,
)
from slimemold.fleet_cycle import (
    cycle_record,
    cycle_start,
)
from slimemold.jobs import alerts as jobs_alerts
from slimemold.jobs import store as job_store
from slimemold.providers import (
    pace,
    pace_config,
    provider_record,
)
from slimemold.reviews import (
    pull_list,
    releases,
)
from slimemold.reviews.poll import load_settings as load_poll
from slimemold.runtime import child_runs
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.events import ATTACHED_IDLE, CYCLE_FORCED, Sink, printable, render, stamp
from slimemold.runtime.files import replace_file
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.store import (
    STORE_ERRORS,
    connect,
    contended,
    events_after,
    finished_after,
    latest_seq,
    prune,
)
from slimemold.scheduler import dm_recovery
from slimemold.scheduler.clock_io import (
    JSON,
    ServiceError,
    Services,
)
from slimemold.scheduler.journal import Journal
from slimemold.sessions import (
    attached_records,
    launch_retention,
    recorded_sessions,
    side_records,
    terminal,
)
from slimemold.spores import (
    attempt_close_nudge,
    attempt_readiness,
)


def recover_direct_messages(
    paths: _common.ClockPaths, policy: service_policy.ClockPolicy, sink: Sink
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
        reason = _poll_rounds.clock_send_gate(
            config,
            agent,
            recipient_list.listed(config, sync),
            _common.scheduled(sync.schedule_file, dm_recovery.read_regular),
            as_clock=True,
            journal=Journal(paths.state_dir),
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


def deliver_resource_findings(paths: _common.ClockPaths) -> None:
    try:
        if not (paths.config_home / "slimemold" / resource_policy.CONFIG).exists():
            return
        recipients = partial(resource_cli.recipients, paths.config_home, paths.home)
        services = Services(paths.env, recipients(), paths.config_home / "slimemold")
        managed_names = rendered_wake_agents(paths.config_home / "bellhop/config.toml")
        resource_delivery.deliver(
            paths.config_home,
            paths.state_dir,
            services,
            int(time.time()),
            allowed=lambda name: name in recipients() and services.provider_hold(name) is None,
            managed=lambda name: name in managed_names,
        )
    except (OSError, ValueError, ServiceError, sqlite3.Error) as exc:
        _common.to_stderr(json.dumps(_common.error_event("resources-delivery", exc)))


def send_digest(paths: _common.ClockPaths, now: datetime) -> None:
    try:
        with alerts_lock(paths.state_dir / "digest.lock"):
            deliver_digest(paths, now)
    except BlockingIOError:
        return
    except (*STORE_ERRORS, subprocess.SubprocessError, RuntimeError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("digest", exc)))


def listed_merges(config_dir: Path, state_dir: Path, since: int, now_ts: int) -> MergedRepos | None:
    poll_path = config_dir / "poll.toml"
    try:
        poll_settings = load_poll(poll_path)
    except (OSError, ValueError):
        return MergedRepos(0, (), readable=False)
    if poll_settings is None:
        return None
    try:
        stored = pull_list.load(state_dir / pull_list.NAME, poll_settings.dev)
    except (OSError, ValueError):
        return MergedRepos(0, (), readable=False)
    if stored is None:
        return MergedRepos(0, (), readable=False)
    return merged_repos(
        stored,
        since,
        now_ts,
        configured=[repo.slug for repo in poll_settings.repos],
    )


def listed_releases(
    config_dir: Path, state_dir: Path, since: int, now_ts: int
) -> ReleasedRepos | None:
    try:
        poll_settings = load_poll(config_dir / "poll.toml")
        if poll_settings is None:
            return None
        stored = releases.load(state_dir / releases.NAME)
    except (OSError, ValueError):
        return ReleasedRepos(readable=False)
    return released_repos(stored, since, now_ts, [repo.slug for repo in poll_settings.repos])


def warn_ignored_digest(
    config_path: Path,
    settings: DigestSettings,
    old: Path,
    old_tasks: TaskSettings | None = None,
) -> None:
    if settings.ignored_keys:
        ignored_keys = {
            "event": "digest",
            "status": "old-key-ignored",
            "file": config_path.name,
            "keys": list(settings.ignored_keys),
        }
        _common.to_stderr(render(ignored_keys, time.time()))
    if settings.kinds_problem is not None:
        ignored_kinds = {
            "event": "digest",
            "status": "kinds-ignored",
            "file": config_path.name,
            "error": settings.kinds_problem,
        }
        _common.to_stderr(render(ignored_kinds, time.time()))
    if settings.tasks and old.exists(follow_symlinks=False):
        ignored = {"event": "digest", "status": "old-task-file-ignored", "file": old.name}
        _common.to_stderr(render(ignored, time.time()))
    elif old_tasks is not None and old_tasks.ignored_keys:
        ignored_old = {
            "event": "digest",
            "status": "old-key-ignored",
            "file": old.name,
            "keys": list(old_tasks.ignored_keys),
        }
        _common.to_stderr(render(ignored_old, time.time()))


def send_digest_part(
    paths: _common.ClockPaths, room: str, key: str, text: str, *, markdown: bool = False
) -> bool:
    try:
        _common.send(
            room, Alert(key, text, 0), paths.env, command=paths.alert_command, markdown=markdown
        )
    except Retained as exc:
        kept = {"event": "digest", "status": exc.status, "key": key, "error": str(exc)}
        _common.to_stderr(render(kept, time.time()))
        return exc.status != "undeliverable"
    return True


def latest_job_text(state_dir: Path, job: str, since: int, now_ts: int) -> JobText:
    try:
        row = job_store.latest_shared_run_summary(state_dir, job, since, now_ts)
    except FileNotFoundError:
        return JobText(problem=MISSING_REASON_NONE)
    except (OSError, ValueError, sqlite3.Error):
        return JobText(problem=MISSING_REASON_UNREADABLE)
    return job_text_from_row(row)


def digest_sources(  # noqa: PLR0913
    paths: _common.ClockPaths,
    config_path: Path,
    settings: DigestSettings,
    progress: Progress | None,
    now: datetime,
    *,
    reserved: str | None,
    write_tasks: bool,
    as_clock: bool = False,
) -> Sources:
    config_dir = config_path.parent
    today = f"{now:%Y-%m-%d}"
    now_ts = int(now.timestamp())
    since = digest_since(progress, now)
    merges_since = (
        progress.merges_at if progress is not None and progress.merges_at is not None else since
    )
    memory = paths.state_dir / digest_tasks.STATE
    old = config_dir / digest_tasks.CONFIG
    old_tasks: TaskSettings | None = None
    task_source: TaskSettings | None = settings.tasks
    tasks_unreadable = False
    if task_source is None:
        try:
            old_tasks = digest_tasks.settings(old)
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            tasks_unreadable = True
        else:
            task_source = old_tasks
    if tasks_unreadable:
        tasks: TaskCounts | None = TaskCounts(0, readable=False)
    elif task_source is None:
        tasks = None
    else:
        tasks = digest_tasks.prepare(
            task_source,
            memory,
            paths.env,
            today,
            initialized=reserved is not None,
            write=write_tasks,
        )
    warn_ignored_digest(config_path, settings, old, old_tasks)
    merges = listed_merges(config_dir, paths.state_dir, merges_since, now_ts)
    job_text = (
        latest_job_text(paths.state_dir, settings.text_job, since, now_ts)
        if settings.text_job is not None
        else None
    )
    usage_doc, incomplete_days = usage_cli.read_report(
        config_dir / usage_config.CONFIG,
        paths.state_dir,
        home=paths.home,
        now=now,
        as_clock=as_clock,
    )
    usage = summarize_usage(usage_doc, now=now, incomplete_days=incomplete_days)
    released = listed_releases(config_dir, paths.state_dir, releases_since(progress, now), now_ts)
    kinds = count_kinds(
        settings.kinds,
        tasks.not_asked if tasks is not None else (),
        job_text.kinds if job_text is not None else None,
    )
    return Sources(
        tasks=tasks,
        merges=merges,
        job_text=job_text,
        usage=usage,
        released=released,
        kinds=kinds,
    )


def deliver_digest(paths: _common.ClockPaths, now: datetime) -> None:
    aware_now = now if now.tzinfo is not None else now.astimezone()
    state = paths.state_dir / "digest.json"
    config_path = paths.config_home / "slimemold/digest.toml"
    settings = load_digest(config_path)
    if settings is None:
        state.unlink(missing_ok=True)
        return
    progress = load_progress(state)
    memory = paths.state_dir / digest_tasks.STATE
    fence = paths.state_dir / digest_tasks.DAY
    today = f"{aware_now:%Y-%m-%d}"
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
        if due(settings, progress or Progress(None, {}), aware_now):
            sources = digest_sources(
                paths,
                config_path,
                settings,
                progress,
                aware_now,
                reserved=reserved,
                write_tasks=True,
                as_clock=True,
            )
            drafted = draft(settings, progress, sources, aware_now)
        else:
            drafted = progress or Progress(None, {})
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
    delivered = send_digest_part(paths, pending.room, key, pending.text, markdown=pending.markdown)
    if pending.follow_up is not None:
        follow_up = Pending(
            pending.date,
            pending.room,
            pending.follow_up,
            pending.seen,
            pending.task_batch,
            key_suffix="-report",
            markdown=pending.markdown,
            drafted_at=pending.drafted_at,
            merges_at=pending.merges_at,
            releases_at=pending.releases_at,
        )
        save_progress(
            state,
            replace(progress, pending=follow_up),
        )
        key = f"slimemold-digest-{pending.date}-report"
        delivered = send_digest_part(
            paths, pending.room, key, pending.follow_up, markdown=pending.markdown
        )
    if pending.task_batch and not digest_tasks.settle(
        memory, pending.task_batch, delivered=delivered
    ):
        _common.to_stderr(
            json.dumps({"event": "digest", "status": "task-memory-unreadable", "key": key})
        )
    reported = pending.seen if delivered else progress.seen
    last_at = (
        pending.drafted_at
        if delivered and pending.drafted_at is not None
        else int(aware_now.timestamp())
        if delivered
        else progress.last_at
    )
    merges_at = pending.merges_at if delivered else progress.merges_at
    releases_at = pending.releases_at if delivered else progress.releases_at
    save_progress(
        state,
        Progress(today, reported, last_at=last_at, merges_at=merges_at, releases_at=releases_at),
    )


def preview_digest(
    paths: _common.ClockPaths,
    config_path: Path,
    now: datetime,
    *,
    as_clock: bool = False,
) -> str:
    aware_now = now if now.tzinfo is not None else now.astimezone()
    settings = load_digest(config_path)
    if settings is None:
        raise ValueError(f"the daily digest is off: {config_path} does not exist")
    progress = load_progress(paths.state_dir / "digest.json")
    if progress is not None and progress.pending is not None:
        pending = progress.pending
        if pending.follow_up is not None:
            return f"{pending.text}\n\n{pending.follow_up}"
        return pending.text
    fence = paths.state_dir / digest_tasks.DAY
    try:
        reserved = digest_tasks.reserved_day(fence)
    except (OSError, ValueError):
        raise ValueError(
            "unreadable digest task day; restore it before building a digest"
        ) from None
    sources = digest_sources(
        paths,
        config_path,
        settings,
        progress,
        aware_now,
        reserved=reserved,
        write_tasks=False,
        as_clock=as_clock,
    )
    drafted = draft(settings, progress, sources, aware_now, force=True)
    assert drafted.pending is not None  # noqa: S101
    return drafted.pending.text


def unreported_tasks(paths: _common.ClockPaths, config_path: Path) -> list[str]:
    settings = load_digest(config_path)
    if settings is None:
        raise ValueError(f"the daily digest is off: {config_path} does not exist")
    try:
        source = settings.tasks or digest_tasks.settings(config_path.parent / digest_tasks.CONFIG)
        if source is None:
            raise ValueError(f"no task list is configured in {config_path}")
        found = digest_tasks.find(
            source,
            paths.state_dir / digest_tasks.STATE,
            paths.env,
            initialized=digest_tasks.reserved_day(paths.state_dir / digest_tasks.DAY) is not None,
        )
    except TypeError as exc:
        raise ValueError(str(exc)) from None
    return [
        f"{clean_field(task.key)}\t{clean_field(task.title)}"
        for task in digest_tasks.not_asked(found)
    ]


def add_digest(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    parser = commands.add_parser(
        "digest", help="print the next daily digest without sending or storing anything"
    )
    parser.add_argument(
        "--as-clock",
        action="store_true",
        help="read the clock's config, policy and state (cannot be combined with --config or --state-dir)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="digest config; sibling poll.toml, usage.toml and digest-tasks.toml are read beside it (interactive only)",
    )
    parser.add_argument("--state-dir", type=Path, help="clock state directory (interactive only)")
    parser.add_argument(
        "--tasks",
        action="store_true",
        help="print only the finished tasks not reported yet that nobody asked for, as key, tab, title",
    )


def run_digest(args: argparse.Namespace) -> int:
    try:
        paths = _common.clock_paths(args)
        if args.as_clock:
            paths = _common.service_paths(paths)
        config = args.config or paths.config_home / "slimemold/digest.toml"
        if args.tasks:
            for line in unreported_tasks(paths, config):
                print(line)
            return 0
        print(preview_digest(paths, config, _common.datetime.now(), as_clock=args.as_clock))
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"slimemold digest: {printable(exc)}", file=sys.stderr)
        return 1
    return 0


def deliver_close_nudges(paths: _common.ClockPaths) -> None:
    if service_policy.installed_start_decision().decision != "allowed":
        return
    deadline = time.monotonic() + attempt_close_nudge.STEP_TIMEOUT

    def call(args: tuple[str, ...]) -> JSON:
        remaining = max(0.1, min(12.0, deadline - time.monotonic()))
        return attempt_readiness.session_command(args, env=paths.env, timeout=remaining)

    def log(message: str) -> None:
        _common.to_stderr(json.dumps({"event": "close-nudge", "status": "error", "error": message}))

    try:
        attempt_close_nudge.nudge_pending_closes(
            paths.state_dir,
            call,
            timeout=attempt_close_nudge.STEP_TIMEOUT,
            log=log,
        )
    except (*STORE_ERRORS, subprocess.SubprocessError, RuntimeError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("close-nudge", exc)))


def send_alerts(paths: _common.ClockPaths, store: Path, faults: list[Alert]) -> None:
    try:
        with alerts_lock(paths.state_dir / "alerts.lock"):
            deliver_alerts(paths, store, faults)
    except BlockingIOError:
        return
    except (*STORE_ERRORS, subprocess.SubprocessError, RuntimeError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("alert", exc)))


def alert_time_left(deadline: float) -> float:
    return deadline - time.monotonic() - CLEANUP_TIMEOUT


def deliver_one_alert(
    paths: _common.ClockPaths, room: str, alert: Alert, *, timeout: float
) -> None:
    try:
        _common.send(room, alert, paths.env, timeout=timeout, command=paths.alert_command)
    except Retained as exc:
        kept = {"event": "alert", "status": exc.status, "key": alert.key, "error": str(exc)}
        _common.to_stderr(render(kept, time.time()))


def _unique_alerts(items: Sequence[Alert], top: int, skip: set[str] | None = None) -> list[Alert]:
    seen = set() if skip is None else set(skip)
    kept: list[Alert] = []
    for alert in items:
        if alert.through <= top and alert.key not in seen:
            seen.add(alert.key)
            kept.append(alert)
    return kept


def deliver_alerts(paths: _common.ClockPaths, store: Path, faults: list[Alert]) -> None:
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
        slots = deliver_pace_alerts(paths, room, BATCH, deadline)
        _deliver_job_alerts(paths, room, slots, deadline, faults)
        return
    top = latest_seq(store)
    page = finished_after(store, after)
    forced = forced_alerts(events_after(store, after, CYCLE_FORCED))
    attached = attached_idle_alerts(events_after(store, after, ATTACHED_IDLE))
    run_alerts = alerts(page, after)
    due = sorted(
        _unique_alerts([*run_alerts, *forced, *attached], top),
        key=lambda alert: alert.through,
    )
    faults.extend(
        _unique_alerts([*run_alerts, *forced, *attached], top, skip={item.key for item in faults})
    )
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
    slots = 0
    if len(due) < BATCH:
        slots = deliver_pace_alerts(paths, room, BATCH - len(due), deadline)
        if slots:
            slots = deliver_leftover_alerts(paths, room, slots, deadline, faults)
    _deliver_job_alerts(paths, room, slots, deadline, faults)


def deliver_pace_alerts(paths: _common.ClockPaths, room: str, slots: int, deadline: float) -> int:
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
        _common.to_stderr(json.dumps(_common.error_event("pace", exc)))
    return slots


def deliver_leftover_alerts(
    paths: _common.ClockPaths, room: str, slots: int, deadline: float, faults: list[Alert]
) -> int:
    if (
        not leftover_alerts.enabled(paths.config_home / "slimemold" / leftover_alerts.CONFIG)
        or service_policy.installed_start_decision().decision != "allowed"
    ):
        return slots
    timeout = min(leftover_alerts.SCAN_TIMEOUT, alert_time_left(deadline))
    if timeout <= 0:
        return 0
    try:
        report = leftover_alerts.observe(
            paths.state_dir / "launches", binding_store(paths.env), paths.env, timeout
        )
        candidates = leftover_alerts.complete_alerts(report)
    except (leftover_alerts.ScanUnavailable, ValueError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("alert", exc)))
        issue = (
            exc.issue if isinstance(exc, leftover_alerts.ScanUnavailable) else "observation_invalid"
        )
        report = {"status": "unavailable", "issues": [issue]}
        candidates = None
    deliver_leftover_coverage(
        paths, room, report, deadline, faults, complete=candidates is not None
    )
    if candidates is None:
        return slots
    state = paths.state_dir / leftover_alerts.STATE
    handled = leftover_alerts.load_handled(state)
    new = [candidate for candidate in candidates if candidate.key not in handled]
    faults.extend(new)
    for alert in new[:slots]:
        if len(handled) >= leftover_alerts.MAX_KEYS:
            raise ValueError("leftover alert state is full; kept existing keys")
        if service_policy.installed_start_decision().decision != "allowed":
            return slots
        timeout = alert_time_left(deadline)
        if timeout <= 0:
            return 0
        deliver_one_alert(paths, room, alert, timeout=timeout)
        handled.add(alert.key)
        leftover_alerts.save_handled(state, handled)
        slots -= 1
    return slots


def _deliver_job_alerts(
    paths: _common.ClockPaths,
    room: str,
    slots: int,
    deadline: float,
    faults: list[Alert],
) -> None:
    try:
        jobs_alerts.deliver_pending(
            paths.state_dir,
            room=room,
            env=paths.env,
            alert_command=paths.alert_command,
            slots=slots,
            deadline=deadline,
            faults=faults,
            now=int(time.time()),
        )
    except (*STORE_ERRORS, subprocess.SubprocessError, RuntimeError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("job-alert", exc)))


def deliver_leftover_coverage(  # noqa: PLR0913
    paths: _common.ClockPaths,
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
            _common.to_stderr(json.dumps(_common.error_event("leftover-coverage-alert", exc)))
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
        _common.to_stderr(json.dumps(_common.error_event("leftover-coverage-alert", exc)))


def restart_pending(journal: Journal, agent: str) -> bool:
    try:
        return next(journal.pending_restarts(agent), None) is not None
    except (OSError, ValueError):
        return True


def _cycle_members(directory: Path) -> frozenset[str] | None:
    try:
        recorded = cycle_start.recorded(directory)
    except (OSError, ValueError):
        return None
    if recorded.problem is not None:
        return None
    return frozenset(cycle_start.agents(recorded.cycle))


def unrung(
    paths: _common.ClockPaths,
    services: Services,
    agents: Sequence[str],
    report: Callable[[dict[str, object]], None],
) -> frozenset[str]:
    # A ring can open a second session for an agent whose restart or start is still under way.
    journal = Journal(paths.state_dir)
    restarting = frozenset(agent for agent in agents if restart_pending(journal, agent))
    if (
        not (paths.state_dir / cycle_record.NAME).exists()
        and not (paths.state_dir / cycle_start.WAITING).exists()
    ):
        return restarting

    members = _cycle_members(paths.state_dir)
    checked = [agent for agent in agents if members is None or agent in members]
    if not checked:
        return restarting

    try:
        seen = {
            kind: services.call("bellhop", kind, timeout=_common.LOOK_SECONDS)
            for kind in ("agents", "sessions")
        }
    except _poll_rounds.SEND_ERRORS as exc:
        report({"event": alert_copies.EVENT, "status": "bellhop-unavailable", "error": str(exc)})
        return restarting | frozenset(checked)

    def running(agent: str) -> bool:
        try:
            return services.inspect(agent, observe=seen.__getitem__).live is not None
        except (*_poll_rounds.SEND_ERRORS, KeyError, TypeError):
            return False

    return restarting | {agent for agent in checked if not running(agent)}


def copy_faults(
    paths: _common.ClockPaths,
    faults: Sequence[Alert],
    report: Callable[[dict[str, object]], None],
    *,
    as_clock: bool,
) -> None:
    try:
        if faults:
            deliver_copies(paths, faults, report, as_clock=as_clock)
    except Exception as exc:  # noqa: BLE001
        report(_common.error_event(alert_copies.EVENT, exc))


def deliver_copies(
    paths: _common.ClockPaths,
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
    unrung_for = (_common.RESTART_WINDOW, provider_record.HELD, provider_record.UNREADABLE)
    try:
        jobs = _common.scheduled(settings.schedule_file)
    except (OSError, ValueError) as exc:
        report({"event": alert_copies.EVENT, "status": "schedule-unreadable", "error": str(exc)})
        jobs, quiet = [], frozenset(agents)
    else:
        quiet = unrung(paths, services, [agent for agent in agents if agent in allowed], report)

    def gate(agent: str) -> alert_copies.Reach:
        current = recipient_list.listed(config, settings)
        held = _poll_rounds.clock_send_gate(
            config,
            agent,
            current,
            jobs,
            as_clock=as_clock,
            journal=Journal(paths.state_dir),
        )
        if held is not None and held not in unrung_for:
            return alert_copies.Reach("hold", held)
        return alert_copies.Reach("ring" if held is None and agent not in quiet else "store")

    def post(agent: str, text: str, ring: bool) -> tuple[str | None, str]:
        try:
            return _poll_rounds.direct_message(
                services, agent, text, *(() if ring else ("--no-ping",))
            )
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
            prune(connection, before, JOBS, _common.PRUNE_RUNS)
    except STORE_ERRORS as exc:
        if not contended(exc):
            _common.to_stderr(json.dumps(_common.error_event("prune-history", exc)))


def reconcile_antigravity_ends(paths: _common.ClockPaths, config: Path | None, now: int) -> None:
    try:
        antigravity_home, _ = antigravity_ends.configured_antigravity(
            paths.config_home, paths.home, config=config
        )
        result = antigravity_ends.reconcile(paths.state_dir / "launches", antigravity_home, now)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("antigravity-ends", exc)))
    else:
        for problem in result.errors:
            _common.to_stderr(
                json.dumps(_common.error_event("antigravity-ends", ValueError(problem)))
            )


def prune_launches(directory: Path, before: int) -> None:
    try:
        launch_retention.prune(directory, before)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("prune-launches", exc)))


def prune_child_runs(state_dir: Path, before: int) -> None:
    try:
        launch_retention.prune_child_runs(
            state_dir / child_runs.DIRECTORY, state_dir / "launches", before
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("prune-child-runs", exc)))


def reconcile_attached_sessions(paths: _common.ClockPaths, now: int) -> None:
    def codex_pins() -> set[Generation]:
        members, _ = recorded_sessions.launched(paths.state_dir / "launches")
        attempts, _ = recorded_sessions.dispatched(paths.state_dir)
        return {pin for item in members if item.key[1] == "codex" for pin in item.generations} | {
            pin for item in attempts if item.harness == "codex" for pin in item.pins
        }

    try:
        reporter = partial(terminal.reporter_answer, partial(terminal.command, env=paths.env))
        errors = side_records.reconcile_attached(
            paths.state_dir, paths.env, now, reporter, recorded_codex=codex_pins
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("attached-sessions", exc)))
    else:
        for problem in errors:
            _common.to_stderr(
                json.dumps(_common.error_event("attached-sessions", ValueError(problem)))
            )


def prune_attached_sessions(directory: Path, before: int) -> None:
    try:
        attached_records.prune(directory, before)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("prune-attached-sessions", exc)))


def prune_cleanup_runs(state_dir: Path, now: int) -> None:
    try:
        cleanup_store.prune(state_dir, datetime.fromtimestamp(now).astimezone())
    except (OSError, ValueError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("prune-cleanup-runs", exc)))


def prune_records(state_dir: Path, store: Path, before: int, now: int) -> None:
    prune_history(store, before)
    prune_launches(state_dir / "launches", before)
    prune_child_runs(state_dir, before)
    prune_attached_sessions(state_dir / attached_records.DIRECTORY, before)
    prune_cleanup_runs(state_dir, now)
