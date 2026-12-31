import json
import sqlite3
import subprocess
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
from slimemold.commands import resource_cli
from slimemold.config import recipient_list, service_policy
from slimemold.config.sync import Settings as SyncSettings
from slimemold.config.sync import load_settings, parse_settings, rendered_wake_agents
from slimemold.diagnostics import (
    alert_copies,
    cleanup_store,
    digest_rate_limits,
    digest_stalled,
    digest_tasks,
    leftover_alerts,
    leftover_coverage,
    resource_delivery,
    resource_policy,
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
    DigestSettings,
    Pending,
    Progress,
    Sources,
    draft,
    due,
    load_progress,
    save_progress,
)
from slimemold.diagnostics.digest import load_settings as load_digest
from slimemold.diagnostics.digest import read as read_notes
from slimemold.diagnostics.health import (
    JOBS,
)
from slimemold.fleet_cycle import (
    cycle_record,
)
from slimemold.jobs import alerts as jobs_alerts
from slimemold.providers import (
    pace,
    pace_config,
    pace_move,
    provider_plan,
    provider_record,
)
from slimemold.reviews import (
    reviewed_merges,
    stale_pulls,
    updates,
    waiting,
)
from slimemold.runtime import child_runs
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.events import ATTACHED_IDLE, CYCLE_FORCED, Sink, render, stamp
from slimemold.runtime.files import replace_file
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.store import (
    NAME,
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
    attached_idle,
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


def listed_updates(paths: _common.ClockPaths) -> dict[str, updates.Entry]:
    try:
        enabled = updates.load_settings(paths.config_home / "slimemold" / updates.NAME)
    except (OSError, ValueError):
        return {}
    return updates.load(paths.state_dir / updates.LIST, enabled) if enabled else {}


def listed_merges(
    paths: _common.ClockPaths,
) -> tuple[str | None, dict[str, reviewed_merges.Repository]]:
    try:
        label = reviewed_merges.load_label(paths.config_home / "slimemold" / reviewed_merges.CONFIG)
        return label, reviewed_merges.load(paths.state_dir / reviewed_merges.LIST) if label else {}
    except (OSError, ValueError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("reviewed-merges", exc)))
        return None, {}


def listed_standing(paths: _common.ClockPaths) -> tuple[stale_pulls.Standing, ...] | None:
    try:
        found = _poll_rounds.stale_inputs(
            paths.config_home / "slimemold/poll.toml", paths.state_dir
        )
    except (OSError, ValueError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("stale-pulls", exc)))
        return None
    if found is None:
        return ()
    return stale_pulls.standing(found.settings, found.stored, found.parked, found.quiet_days)


def listed_waiting(paths: _common.ClockPaths, now: datetime) -> dict[str, object] | None:
    config = paths.config_home / "slimemold/poll.toml"
    return waiting.current(config, paths.state_dir, int(now.timestamp()))


def outage_line(paths: _common.ClockPaths, now: datetime) -> str | None:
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
        _common.to_stderr(render(ignored_keys, time.time()))
    if settings.tasks and old.exists(follow_symlinks=False):
        ignored = {"event": "digest", "status": "old-task-file-ignored", "file": old.name}
        _common.to_stderr(render(ignored, time.time()))


def send_digest_part(paths: _common.ClockPaths, room: str, key: str, text: str) -> bool:
    try:
        _common.send(room, Alert(key, text, 0), paths.env, command=paths.alert_command)
    except Retained as exc:
        kept = {"event": "digest", "status": exc.status, "key": key, "error": str(exc)}
        _common.to_stderr(render(kept, time.time()))
        return exc.status != "undeliverable"
    return True


def _digest_history_notices(
    paths: _common.ClockPaths, progress: Progress | None, now: datetime
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    now_seconds = int(now.timestamp())
    since = now_seconds - _common.RETENTION
    seen = progress.seen.get(dm_recovery.DIGEST_SEEN, ()) if progress else ()
    recovery_notices, recovery_seen = dm_recovery.digest_notices(
        paths.state_dir / NAME, since, now_seconds, seen
    )
    att_seen = progress.seen.get(attached_idle.DIGEST_SEEN, ()) if progress else ()
    attached_notices, attached_seen = attached_idle.digest_notices(
        paths.state_dir / NAME, since, now_seconds, att_seen
    )
    return recovery_notices, recovery_seen, attached_notices, attached_seen


def deliver_digest(paths: _common.ClockPaths, now: datetime) -> None:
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
        recovery_notices, recovery_seen, attached_notices, attached_seen = (
            _digest_history_notices(paths, progress, now) if building else ((), (), (), ())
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
                attached_notices=attached_notices,
                attached_seen=attached_seen,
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
        _common.to_stderr(
            json.dumps({"event": "digest", "status": "task-memory-unreadable", "key": key})
        )
    reported = pending.seen if delivered else progress.seen
    save_progress(state, Progress(today, reported))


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


def unrung(
    paths: _common.ClockPaths,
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
            kind: services.call("bellhop", kind, timeout=_common.LOOK_SECONDS)
            for kind in ("agents", "sessions")
        }
    except _poll_rounds.SEND_ERRORS as exc:
        report({"event": alert_copies.EVENT, "status": "bellhop-unavailable", "error": str(exc)})
        return frozenset(agents)

    def running(agent: str) -> bool:
        try:
            return services.inspect(agent, observe=seen.__getitem__).live is not None
        except (*_poll_rounds.SEND_ERRORS, KeyError, TypeError):
            return False

    return restarting | {agent for agent in agents if not running(agent)}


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
