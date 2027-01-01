import contextlib
import fcntl
import json
import math
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from slimemold.config import service_policy
from slimemold.config.sync import load_settings
from slimemold.diagnostics.alerts import Alert
from slimemold.jobs import alerts, definitions, store, triggers
from slimemold.jobs.definitions import JobDefinition, JobError, TriggerConfig
from slimemold.jobs.items import separate_items
from slimemold.jobs.store import JobRun, ScheduleState, TriggerState, WatcherRestart
from slimemold.runtime.events import Sink, render
from slimemold.runtime.launch_records import PROCESS_LIST_PREFIX, format_process_list_error
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process, startup_process_table
from slimemold.scheduler.schedule import Cron
from slimemold.spores import dispatch, spore_levels

LOCK_NAME = "jobs-tick.lock"
UNCLAIMED_GRACE_SECONDS = 15
MAX_UNCLAIMED_RESTARTS = 2
DEFAULT_TRIGGER_TICK_BUDGET_SECONDS = 60.0
JOB_ISOLATION_ERRORS = (
    OSError,
    LookupError,
    ValueError,
    TypeError,
    RuntimeError,
    sqlite3.Error,
    subprocess.SubprocessError,
)

type Spawner = Callable[[Sequence[str], Mapping[str, str]], object]
type AvailabilityFn = Callable[
    [Path, Path, JobDefinition, float, Mapping[str, str], Path | None],
    tuple[str, str] | None,
]
type LocalTimeFn = Callable[[float], datetime]


@dataclass(frozen=True)
class _TickContext:
    config_dir: Path
    config_path: Path
    base_dir: Path
    env: Mapping[str, str]
    account_home: Path | None
    as_clock: bool
    apply: bool
    alert_command: object
    spawner: Spawner
    availability: AvailabilityFn
    trigger_runner: Callable[..., list[dict[str, object]]]
    localtime: LocalTimeFn
    sink: Sink | None
    proc_table: Callable[[], Mapping[int, Process]] = startup_process_table
    own_pid: Callable[[], int] = os.getpid
    trigger_budget_seconds: float = DEFAULT_TRIGGER_TICK_BUDGET_SECONDS
    monotonic: Callable[[], float] = time.monotonic
    proc_snapshot: store.ProcSnapshot | None = None


def _default_spawn(argv: Sequence[str], env: Mapping[str, str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=dict(env),
        start_new_session=True,
        close_fds=True,
    )


@contextlib.contextmanager
def _jobs_tick_lock(state_dir: Path) -> Iterator[bool]:
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(state_dir / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _watcher_argv(
    job: str,
    run_id: str,
    state_dir: Path,
    config_path: Path | None,
    *,
    as_clock: bool,
) -> list[str]:
    argv = [sys.executable, "-I", "-m", "slimemold", "job", "run", job, "--resume", run_id]
    if as_clock:
        argv.append("--as-clock")
    else:
        argv.extend(["--state-dir", str(state_dir)])
        if config_path is not None:
            argv.extend(["--config", str(config_path)])
    return argv


def _emit_sink(sink: Sink | None, event: Mapping[str, object], *, recorded: bool) -> None:
    if sink is None:
        return
    if recorded:
        sink.emit(json.dumps(event))
    else:
        sink.write(event)


def _resolve_config_dir(config_dir: Path | None, config_path: Path | None) -> Path | None:
    if config_dir is not None:
        return config_dir
    return config_path.absolute().parent if config_path is not None else None


def _record_failed_run_events(  # noqa: PLR0913
    base_dir: Path,
    config_dir: Path | None,
    updated: JobRun,
    *,
    now_int: int,
    env: Mapping[str, str],
    alert_command: object,
) -> None:
    alerts.record_history_event(
        base_dir,
        "job-finished",
        {
            "run_id": updated.run_id,
            "job": updated.job,
            "state": updated.state,
            "status": updated.state,
            "source": updated.source,
            "slot_minute": updated.slot_minute,
            "reason": updated.reason,
        },
        at=now_int,
    )
    if config_dir is not None and (alert := alerts.run_alert(updated)) is not None:
        alerts.emit_immediate(
            config_dir,
            base_dir,
            alert,
            env=env,
            alert_command=alert_command,
            run_id=updated.run_id,
        )


def _fail_unspawned_run(  # noqa: PLR0913
    base_dir: Path,
    config_dir: Path | None,
    run: JobRun,
    reason: str,
    *,
    now_int: int,
    env: Mapping[str, str],
    alert_command: object,
    allowed_states: frozenset[str] | None = None,
    require_no_attempts: bool = False,
) -> JobRun | None:
    with store.job_transaction(base_dir, initialize=False) as db:
        updated = store.fail_unspawned_run(
            db,
            run.run_id,
            ended_at=now_int,
            reason=reason,
            expected_watcher=(run.watcher_pid, run.watcher_started_at),
            allowed_states=allowed_states,
            require_no_attempts=require_no_attempts,
        )
    if updated is None:
        return None
    _record_failed_run_events(
        base_dir, config_dir, updated, now_int=now_int, env=env, alert_command=alert_command
    )
    return updated


def _checked_proc_table(
    proc_table: Callable[[], Mapping[int, Process]],
    own_pid: Callable[[], int],
) -> Mapping[int, Process]:
    table = proc_table()
    if own_pid() not in table:
        raise ValueError("incomplete process snapshot")
    return table


@dataclass(frozen=True)
class _RecoveryDecision:
    action: Literal["wait", "restart", "end"]
    reason: str


def _exhausted_unclaimed_reason(run_reason: str | None) -> str:
    starts = MAX_UNCLAIMED_RESTARTS + 1
    prefix = f"{store.UNCLAIMED_REASON_PREFIX}after {starts} starts"
    generic = f"{store.UNCLAIMED_REASON_PREFIX}within {UNCLAIMED_GRACE_SECONDS}s"
    detail = run_reason if run_reason and run_reason != generic else None
    return f"{prefix}: {detail}" if detail else prefix


def _decide_unclaimed_recovery(
    run: JobRun,
    restarts: Sequence[WatcherRestart],
    *,
    has_attempts: bool,
    now_int: int,
) -> _RecoveryDecision:
    if now_int - run.created_at < UNCLAIMED_GRACE_SECONDS:
        return _RecoveryDecision(
            "wait", f"{store.UNCLAIMED_REASON_PREFIX}yet (within {UNCLAIMED_GRACE_SECONDS}s)"
        )
    restart_reason = (
        run.reason or f"{store.UNCLAIMED_REASON_PREFIX}within {UNCLAIMED_GRACE_SECONDS}s"
    )
    newest_open = restarts[-1] if restarts and restarts[-1].spawned_at is None else None
    if newest_open is not None:
        if now_int - newest_open.requested_at < UNCLAIMED_GRACE_SECONDS:
            return _RecoveryDecision(
                "wait",
                f"previous watcher restart at {newest_open.requested_at} "
                f"has not confirmed within {UNCLAIMED_GRACE_SECONDS}s",
            )
        return _RecoveryDecision("restart", restart_reason)
    spawned = [row for row in restarts if row.spawned_at is not None]
    last_spawned_at = spawned[-1].spawned_at if spawned else None
    if last_spawned_at is not None and now_int - last_spawned_at < UNCLAIMED_GRACE_SECONDS:
        return _RecoveryDecision(
            "wait",
            f"last watcher restart at {last_spawned_at} is within {UNCLAIMED_GRACE_SECONDS}s",
        )
    if run.state == "starting" and not has_attempts and len(spawned) >= MAX_UNCLAIMED_RESTARTS:
        return _RecoveryDecision("end", _exhausted_unclaimed_reason(run.reason))
    return _RecoveryDecision("restart", restart_reason)


def _decide_recovery(
    run: JobRun,
    table: Mapping[int, Process],
    restarts: Sequence[WatcherRestart],
    *,
    has_attempts: bool,
    now_int: int,
) -> _RecoveryDecision:
    if run.watcher_pid is None or run.watcher_started_at is None:
        return _decide_unclaimed_recovery(run, restarts, has_attempts=has_attempts, now_int=now_int)
    if Generation(run.watcher_pid, run.watcher_started_at).live(table):
        return _RecoveryDecision("wait", "watcher is live")
    return _RecoveryDecision(
        "restart", f"{store.DEAD_WATCHER_REASON_PREFIX}{run.watcher_pid} exited"
    )


def _fail_exhausted_unclaimed_run(  # noqa: PLR0913
    base_dir: Path,
    resolved_config_dir: Path | None,
    run: JobRun,
    *,
    env: Mapping[str, str],
    alert_command: object,
    now_int: int,
    sink: Sink | None,
) -> dict[str, object] | None:
    updated: JobRun | None = None
    fail_reason = ""
    with store.job_transaction(base_dir, initialize=False) as db:
        current = store.get_run(db, run.run_id)
        if (
            current is None
            or current.state != "starting"
            or current.watcher_pid is not None
            or current.watcher_started_at is not None
        ):
            return None
        restarts = store.watcher_restarts_for_run(db, current.run_id)
        has_attempts = bool(store.attempts_for_run(db, current.run_id))
        decision = _decide_unclaimed_recovery(
            current, restarts, has_attempts=has_attempts, now_int=now_int
        )
        if decision.action != "end":
            return None
        fail_reason = decision.reason
        updated = store.fail_unspawned_run(
            db,
            current.run_id,
            ended_at=now_int,
            reason=fail_reason,
            expected_watcher=(None, None),
            allowed_states=frozenset({"starting"}),
            require_no_attempts=True,
        )
    if updated is None:
        return None
    _record_failed_run_events(
        base_dir,
        resolved_config_dir,
        updated,
        now_int=now_int,
        env=env,
        alert_command=alert_command,
    )
    event: dict[str, object] = {
        "event": "job-recover",
        "status": "error",
        "job": updated.job,
        "run_id": updated.run_id,
        "reason": updated.reason or fail_reason,
        "at": now_int,
    }
    alerts.record_history_event(base_dir, "job-recover", event, at=now_int)
    _emit_sink(sink, event, recorded=True)
    return event


def _record_restart_error(  # noqa: PLR0913
    base_dir: Path,
    run: JobRun,
    reason: str,
    *,
    now_int: int,
    recorded: bool,
    sink: Sink | None,
) -> dict[str, object]:
    event: dict[str, object] = {
        "event": "job-recover",
        "status": "error",
        "job": run.job,
        "run_id": run.run_id,
        "reason": reason,
        "at": now_int,
    }
    if recorded:
        alerts.record_history_event(base_dir, "job-recover", event, at=now_int)
    _emit_sink(sink, event, recorded=recorded)
    return event


def _restart_one_run(  # noqa: PLR0913
    base_dir: Path,
    config_path: Path | None,
    resolved_config_dir: Path | None,
    run: JobRun,
    decision: _RecoveryDecision,
    *,
    unclaimed: bool,
    env: Mapping[str, str],
    as_clock: bool,
    spawner: Spawner,
    alert_command: object,
    now_int: int,
    sample_now: Callable[[], int],
    sink: Sink | None,
) -> dict[str, object] | None:
    restart_id: int | None = None
    if unclaimed:
        try:
            with store.job_transaction(base_dir, initialize=False) as db:
                restart_id = store.begin_watcher_restart(
                    db,
                    run.run_id,
                    requested_at=sample_now(),
                    expected_watcher=(None, None),
                )
        except (OSError, sqlite3.Error) as exc:
            return _record_restart_error(
                base_dir,
                run,
                f"could not record watcher restart: {exc}",
                now_int=now_int,
                recorded=False,
                sink=sink,
            )
        if restart_id is None:
            return None
    argv = _watcher_argv(run.job, run.run_id, base_dir, config_path, as_clock=as_clock)
    try:
        spawner(argv, env)
    except OSError as exc:
        spawn_reason = f"failed to restart watcher: {exc}"
        failed = _fail_unspawned_run(
            base_dir,
            resolved_config_dir,
            run,
            spawn_reason,
            now_int=now_int,
            env=env,
            alert_command=alert_command,
        )
        return _record_restart_error(
            base_dir,
            run,
            failed.reason if failed is not None and failed.reason else spawn_reason,
            now_int=now_int,
            recorded=failed is not None,
            sink=sink,
        )
    if unclaimed:
        spawned_at = sample_now()
        with (
            contextlib.suppress(OSError, sqlite3.Error),
            store.job_transaction(base_dir, initialize=False) as db,
        ):
            if restart_id is not None:
                store.complete_watcher_restart(db, restart_id, spawned_at=spawned_at)
            if run.reason is None:
                store.note_unclaimed_watcher_reason(
                    db, run.run_id, decision.reason, only_if_empty=True
                )
    event: dict[str, object] = {
        "event": "job-recover",
        "status": "restarted",
        "job": run.job,
        "run_id": run.run_id,
        "state": run.state,
        "reason": decision.reason,
        "at": now_int,
    }
    alerts.record_history_event(base_dir, "job-recover", event, at=now_int)
    _emit_sink(sink, event, recorded=True)
    return event


def _recover_one_run(  # noqa: PLR0913
    base_dir: Path,
    config_path: Path | None,
    resolved_config_dir: Path | None,
    run: JobRun,
    table: Mapping[int, Process],
    *,
    env: Mapping[str, str],
    as_clock: bool,
    apply: bool,
    spawner: Spawner,
    alert_command: object,
    now_int: int,
    sample_now: Callable[[], int],
    sink: Sink | None,
) -> dict[str, object] | None:
    unclaimed = run.watcher_pid is None or run.watcher_started_at is None
    restarts: tuple[WatcherRestart, ...] = ()
    has_attempts = False
    if unclaimed and now_int - run.created_at >= UNCLAIMED_GRACE_SECONDS:
        with store.job_transaction(base_dir, initialize=False, read_only=True) as db:
            restarts = store.watcher_restarts_for_run(db, run.run_id)
            has_attempts = bool(store.attempts_for_run(db, run.run_id))
    decision = _decide_recovery(run, table, restarts, has_attempts=has_attempts, now_int=now_int)
    if decision.action == "wait":
        return None
    if not apply:
        event: dict[str, object] = {
            "event": "job-recover",
            "status": "planned",
            "action": decision.action,
            "job": run.job,
            "run_id": run.run_id,
            "state": run.state,
            "reason": decision.reason,
            "at": now_int,
        }
        _emit_sink(sink, event, recorded=False)
        return event
    if decision.action == "end":
        return _fail_exhausted_unclaimed_run(
            base_dir,
            resolved_config_dir,
            run,
            env=env,
            alert_command=alert_command,
            now_int=now_int,
            sink=sink,
        )
    return _restart_one_run(
        base_dir,
        config_path,
        resolved_config_dir,
        run,
        decision,
        unclaimed=unclaimed,
        env=env,
        as_clock=as_clock,
        spawner=spawner,
        alert_command=alert_command,
        now_int=now_int,
        sample_now=sample_now,
        sink=sink,
    )


def recover_orphaned_watchers(  # noqa: PLR0913
    state_dir: Path,
    config_path: Path | None,
    *,
    env: Mapping[str, str],
    as_clock: bool,
    apply: bool,
    spawner: Spawner = _default_spawn,
    proc_table: Callable[[], Mapping[int, Process]] = startup_process_table,
    own_pid: Callable[[], int] = os.getpid,
    config_dir: Path | None = None,
    alert_command: object = None,
    now: int | None = None,
    clock: Callable[[], float] | None = None,
    sink: Sink | None = None,
    _locked: bool = False,
) -> list[dict[str, object]]:
    base_dir = state_dir.absolute()
    if not (base_dir / dispatch.NAME).exists(follow_symlinks=False):
        return []
    sample_clock = clock if clock is not None else time.time
    now_int = int(sample_clock()) if now is None else now
    sample_now = (
        (lambda: math.ceil(sample_clock()))
        if clock is not None or now is None
        else (lambda: now_int)
    )
    with store.job_transaction(base_dir, initialize=False, read_only=True) as db:
        runs = store.active_runs(db, include_result_text=False)
    if not runs:
        return []
    if apply and not _locked:
        with _jobs_tick_lock(base_dir) as acquired:
            if not acquired:
                return []
            return recover_orphaned_watchers(
                base_dir,
                config_path,
                env=env,
                as_clock=as_clock,
                apply=apply,
                spawner=spawner,
                proc_table=proc_table,
                own_pid=own_pid,
                config_dir=config_dir,
                alert_command=alert_command,
                now=now_int,
                clock=sample_clock if clock is not None or now is None else None,
                sink=sink,
                _locked=True,
            )
    try:
        table = _checked_proc_table(proc_table, own_pid)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        reason = (
            f"{PROCESS_LIST_PREFIX}incomplete process snapshot"
            if isinstance(exc, ValueError) and str(exc) == "incomplete process snapshot"
            else format_process_list_error(exc)
        )
        event: dict[str, object] = {
            "event": "job-recover",
            "status": "unavailable",
            "reason": reason,
            "at": now_int,
        }
        if apply:
            alerts.record_history_event(base_dir, "job-recover", event, at=now_int)
        _emit_sink(sink, event, recorded=apply)
        return [event]
    resolved_config_dir = _resolve_config_dir(config_dir, config_path)
    return [
        item
        for run in runs
        if (
            item := _recover_one_run(
                base_dir,
                config_path,
                resolved_config_dir,
                run,
                table,
                env=env,
                as_clock=as_clock,
                apply=apply,
                spawner=spawner,
                alert_command=alert_command,
                now_int=now_int,
                sample_now=sample_now,
                sink=sink,
            )
        )
        is not None
    ]


def _check_availability(  # noqa: PLR0913, PLR0917
    config_dir: Path,
    state_dir: Path,
    job: JobDefinition,
    now: float,
    env: Mapping[str, str],
    account_home: Path | None,
) -> tuple[str, str] | None:
    try:
        policy = spore_levels.dispatch_policy(config_dir, job.project, env, account_home)
        select = spore_levels.selector(
            config_dir,
            state_dir,
            job.level,
            job.priority,
            now,
            policy=policy,
            exclude_harnesses=definitions.EXCLUDED_HARNESSES,
        )
        select(None)
    except spore_levels.Deferred as exc:
        return ("deferred", str(exc))
    except (OSError, ValueError) as exc:
        return ("error", str(exc))
    return None


def _missed_reason(matches: Sequence[int]) -> str:
    earlier = len(matches) - 2
    if earlier <= 0:
        return "missed scheduled slot"
    noun = "slot" if earlier == 1 else "slots"
    return f"missed scheduled slot (and {earlier} earlier {noun})"


def _record_skipped_event(ctx: _TickContext, skipped: JobRun, now_int: int) -> dict[str, object]:
    payload: dict[str, object] = {
        "run_id": skipped.run_id,
        "job": skipped.job,
        "state": "skipped",
        "status": "skipped",
        "source": skipped.source,
        "slot_minute": skipped.slot_minute,
        "reason": skipped.reason,
        "at": now_int,
    }
    alerts.record_history_event(ctx.base_dir, "job-finished", payload, at=now_int)
    event = {"event": "job-finished", **payload}
    _emit_sink(ctx.sink, event, recorded=True)
    return event


def _record_missed_event(ctx: _TickContext, missed: JobRun, now_int: int) -> dict[str, object]:
    payload: dict[str, object] = {
        "run_id": missed.run_id,
        "job": missed.job,
        "state": "missed",
        "status": "missed",
        "source": missed.source,
        "slot_minute": missed.slot_minute,
        "reason": missed.reason,
        "at": now_int,
    }
    alerts.record_history_event(ctx.base_dir, "job-finished", payload, at=now_int)
    if (alert := alerts.run_alert(missed)) is not None:
        alerts.emit_immediate(
            ctx.config_dir,
            ctx.base_dir,
            alert,
            env=ctx.env,
            alert_command=ctx.alert_command,
            run_id=missed.run_id,
        )
    event = {"event": "job-finished", **payload}
    _emit_sink(ctx.sink, event, recorded=True)
    return event


def _handle_definition_errors(
    ctx: _TickContext,
    errors: Sequence[JobError],
    valid_jobs: Sequence[str],
    now_int: int,
) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    if not ctx.apply:
        for err in errors:
            event: dict[str, object] = {
                "event": "job-definition-error",
                "status": "error",
                "job": err.name,
                "path": str(err.path),
                "reason": err.reason,
                "at": now_int,
            }
            _emit_sink(ctx.sink, event, recorded=False)
            events.append(event)
        return events
    if (ctx.base_dir / dispatch.NAME).exists(follow_symlinks=False):
        with store.job_transaction(ctx.base_dir, initialize=False, read_only=True) as db:
            has_alerts = store.has_error_alerts(db)
        if has_alerts:
            active_keys = {alerts.definition_error_key(err.name, err.reason) for err in errors}
            error_names = {err.name for err in errors}
            live_jobs = None if "jobs" in error_names else set(valid_jobs) | error_names
            with store.job_transaction(ctx.base_dir, initialize=False) as db:
                store.prune_error_alerts(
                    db, active_definition_keys=active_keys, live_jobs=live_jobs
                )
    for err in errors:
        key = alerts.definition_error_key(err.name, err.reason)
        text = alerts.definition_error_text(err.name, err.reason)
        with store.job_transaction(ctx.base_dir, initialize=True) as db:
            inserted = store.record_error_alert(
                db,
                key=key,
                kind="definition",
                job=err.name,
                text=text,
                created_at=now_int,
            )
        if inserted:
            payload: dict[str, object] = {
                "job": err.name,
                "status": "error",
                "path": str(err.path),
                "error": err.reason,
                "at": now_int,
            }
            alerts.record_history_event(ctx.base_dir, "job-definition-error", payload, at=now_int)
            alerts.emit_immediate(
                ctx.config_dir,
                ctx.base_dir,
                Alert(key, text, 0),
                env=ctx.env,
                alert_command=ctx.alert_command,
                error_key=key,
            )
            event = {"event": "job-definition-error", **payload}
            _emit_sink(ctx.sink, event, recorded=True)
            events.append(event)
    return events


def _spawn_new_run(ctx: _TickContext, run: JobRun, now_int: int) -> dict[str, object]:
    argv = _watcher_argv(run.job, run.run_id, ctx.base_dir, ctx.config_path, as_clock=ctx.as_clock)
    event_name = "job-schedule" if run.source == "schedule" else "job-trigger"
    try:
        ctx.spawner(argv, ctx.env)
    except OSError as exc:
        reason = f"failed to spawn watcher: {exc}"
        failed = _fail_unspawned_run(
            ctx.base_dir,
            ctx.config_dir,
            run,
            reason,
            now_int=now_int,
            env=ctx.env,
            alert_command=ctx.alert_command,
        )
        event: dict[str, object] = {
            "event": event_name,
            "status": "error",
            "job": run.job,
            "run_id": run.run_id,
            "reason": failed.reason if failed is not None and failed.reason else reason,
            "at": now_int,
        }
        _emit_sink(ctx.sink, event, recorded=failed is not None)
        return event
    event = {
        "event": event_name,
        "status": "started",
        "job": run.job,
        "run_id": run.run_id,
        "source": run.source,
        "slot_minute": run.slot_minute,
        "at": now_int,
    }
    if run.item_key:
        event["item"] = run.item_key
    _emit_sink(ctx.sink, event, recorded=False)
    return event


def _candidate_plan(
    cron: Cron,
    state: ScheduleState,
    now_minute: int,
    localtime: LocalTimeFn,
) -> tuple[list[int], int | None]:
    matches = definitions.cron_matches_between(
        cron, state.last_checked_minute, now_minute, localtime
    )
    if len(matches) > 1:
        return matches, matches[-1]
    return matches, matches[0] if matches else state.pending_slot_minute


def _safe_proc_table(
    proc_table: Callable[[], Mapping[int, Process]],
    own_pid: Callable[[], int] = os.getpid,
) -> Mapping[int, Process] | None:
    try:
        table = proc_table()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return table if own_pid() in table else None


def _ctx_snapshot(ctx: _TickContext) -> store.ProcSnapshot:
    if ctx.proc_snapshot is not None:
        return ctx.proc_snapshot
    taken_at = time.time()
    return store.ProcSnapshot(_safe_proc_table(ctx.proc_table, ctx.own_pid), taken_at)


def _ctx_proc_table(ctx: _TickContext) -> Mapping[int, Process] | None:
    return _ctx_snapshot(ctx).table


def _prior_block_for_db(
    db: sqlite3.Connection,
    job_name: str,
    *,
    proc_table: Callable[[], Mapping[int, Process]],
    own_pid: Callable[[], int] = os.getpid,
    snapshot: store.ProcSnapshot | None = None,
) -> str | None:
    if not store.has_prior_attempts(db, job_name):
        return None
    table = snapshot.table if snapshot is not None else _safe_proc_table(proc_table, own_pid)
    if table is None:
        return store.UNVERIFIED_PRIOR_REASON
    live = store.live_prior_attempt(db, job_name, table)
    if live is not None:
        return store.live_prior_reason(*live)
    return None


def _ctx_prior_block(
    db: sqlite3.Connection,
    ctx: _TickContext,
    job_name: str,
    *,
    snapshot: store.ProcSnapshot | None = None,
) -> str | None:
    if not store.has_prior_attempts(db, job_name):
        return None
    table = (snapshot or _ctx_snapshot(ctx)).table
    if table is None:
        return store.UNVERIFIED_PRIOR_REASON
    live = store.live_prior_attempt(db, job_name, table)
    if live is not None:
        return store.live_prior_reason(*live)
    return None


def _read_schedule_preview(
    base_dir: Path, job: str, now_minute: int
) -> tuple[ScheduleState, JobRun | None, bool]:
    state = ScheduleState(job, now_minute - 1, None, None)
    if not (base_dir / dispatch.NAME).exists(follow_symlinks=False):
        return state, None, False
    with store.job_transaction(base_dir, initialize=False, read_only=True) as db:
        return (
            store.get_schedule_state(db, job) or state,
            store.active_run(db, job, include_result_text=False),
            store.has_prior_attempts(db, job),
        )


def _advance_schedule_dry(
    ctx: _TickContext, job: JobDefinition, cron: Cron, now_int: int
) -> list[dict[str, object]]:
    now_minute = now_int // 60
    state, active, _has_prior = _read_schedule_preview(ctx.base_dir, job.name, now_minute)
    matches, candidate = _candidate_plan(cron, state, now_minute, ctx.localtime)
    if candidate is None:
        return []
    events: list[dict[str, object]] = []
    if state.pending_slot_minute is not None and matches:
        events.append(
            {
                "event": "job-schedule",
                "status": "missed-planned",
                "job": job.name,
                "slot_minute": state.pending_slot_minute,
                "reason": "superseded by next scheduled slot",
                "at": now_int,
            }
        )
    if len(matches) > 1:
        events.append(
            {
                "event": "job-schedule",
                "status": "missed-planned",
                "job": job.name,
                "slot_minute": matches[-2],
                "reason": _missed_reason(matches),
                "at": now_int,
            }
        )
    events.append(
        {
            "event": "job-schedule",
            "status": "skip-planned" if active is not None else "planned",
            "job": job.name,
            "slot_minute": candidate,
            "at": now_int,
        }
    )
    for event in events:
        _emit_sink(ctx.sink, event, recorded=False)
    return events


@dataclass(frozen=True)
class _ScheduleOutcome:
    missed: tuple[JobRun, ...]
    skipped: JobRun | None
    started: JobRun | None
    held_candidate: int | None


def _record_missed_slots(
    db: sqlite3.Connection,
    job: JobDefinition,
    state: ScheduleState,
    matches: Sequence[int],
    now_int: int,
) -> list[JobRun]:
    missed: list[JobRun] = []
    if state.pending_slot_minute is not None and matches:
        row = store.record_slot_event(
            db,
            job=job.name,
            source="schedule",
            slot_minute=state.pending_slot_minute,
            state="missed",
            reason="superseded by next scheduled slot",
            limit_minutes=job.limit_minutes,
            now=now_int,
        )
        if row is not None:
            missed.append(row)
    if len(matches) > 1:
        row = store.record_slot_event(
            db,
            job=job.name,
            source="schedule",
            slot_minute=matches[-2],
            state="missed",
            reason=_missed_reason(matches),
            limit_minutes=job.limit_minutes,
            now=now_int,
        )
        if row is not None:
            missed.append(row)
    return missed


def _apply_schedule_tx(  # noqa: PLR0913
    ctx: _TickContext,
    job: JobDefinition,
    cron: Cron,
    now_int: int,
    blocked: tuple[str, str] | None,
    *,
    pause_active: bool = False,
    snapshot: store.ProcSnapshot | None = None,
) -> _ScheduleOutcome:
    now_minute = now_int // 60
    with store.job_transaction(ctx.base_dir, initialize=True) as db:
        store.clear_schedule_error_alerts(db, job.name)
        state = store.get_schedule_state(db, job.name) or ScheduleState(
            job.name, now_minute - 1, None, None
        )
        matches, candidate = _candidate_plan(cron, state, now_minute, ctx.localtime)
        checked = max(state.last_checked_minute, now_minute)
        missed = _record_missed_slots(db, job, state, matches, now_int)
        if candidate is None:
            store.save_schedule_state(
                db, ScheduleState(job.name, checked, None, state.last_slot_minute)
            )
            return _ScheduleOutcome(tuple(missed), None, None, None)
        if store.active_run(db, job.name, include_result_text=False) is not None:
            skipped = store.record_slot_event(
                db,
                job=job.name,
                source="schedule",
                slot_minute=candidate,
                state="skipped",
                reason="another run is already in progress",
                limit_minutes=job.limit_minutes,
                now=now_int,
            )
            store.save_schedule_state(
                db, ScheduleState(job.name, checked, None, state.last_slot_minute)
            )
            return _ScheduleOutcome(tuple(missed), skipped, None, None)
        if not pause_active:
            prior_reason = _ctx_prior_block(db, ctx, job.name, snapshot=snapshot)
            if prior_reason is not None:
                skipped = store.record_slot_event(
                    db,
                    job=job.name,
                    source="schedule",
                    slot_minute=candidate,
                    state="skipped",
                    reason=prior_reason,
                    limit_minutes=job.limit_minutes,
                    now=now_int,
                )
                store.save_schedule_state(
                    db, ScheduleState(job.name, checked, None, state.last_slot_minute)
                )
                return _ScheduleOutcome(tuple(missed), skipped, None, None)
        if blocked is not None:
            store.save_schedule_state(
                db, ScheduleState(job.name, checked, candidate, state.last_slot_minute)
            )
            return _ScheduleOutcome(tuple(missed), None, None, candidate)
        started = store.create_run(
            db,
            job=job.name,
            source="schedule",
            limit_minutes=job.limit_minutes,
            created_at=now_int,
            slot_minute=candidate,
            state="starting",
        )
        store.save_schedule_state(db, ScheduleState(job.name, checked, None, candidate))
        return _ScheduleOutcome(tuple(missed), None, started, None)


def _record_availability_error(
    ctx: _TickContext,
    event_name: str,
    payload: Mapping[str, object],
) -> dict[str, object]:
    job = str(payload["job"])
    reason = str(payload["reason"])
    project = payload.get("project")
    now_int = int(payload["at"]) if isinstance(payload["at"], int) else int(time.time())
    if not isinstance(project, str):
        project = None
    key = alerts.availability_error_key(job, reason, project)
    text = alerts.availability_error_text(job, reason, project)
    with store.job_transaction(ctx.base_dir, initialize=True) as db:
        if project is None:
            store.clear_availability_error_alerts(db, job, keep_key=key)
        else:
            store.clear_project_availability_error_alerts(
                db,
                job,
                key_prefix=alerts.availability_project_prefix(job, project),
                keep_key=key,
            )
        inserted = store.record_error_alert(
            db, key=key, kind="definition", job=job, text=text, created_at=now_int
        )
    if inserted:
        alerts.record_history_event(ctx.base_dir, event_name, payload, at=now_int)
        alerts.emit_immediate(
            ctx.config_dir,
            ctx.base_dir,
            Alert(key, text, 0),
            env=ctx.env,
            alert_command=ctx.alert_command,
            error_key=key,
        )
    event: dict[str, object] = {"event": event_name, **payload}
    _emit_sink(ctx.sink, event, recorded=True)
    return event


def _emit_blocked_event(
    ctx: _TickContext,
    event_name: str,
    payload: Mapping[str, object],
) -> dict[str, object]:
    if payload["status"] == "error":
        return _record_availability_error(ctx, event_name, payload)
    event: dict[str, object] = {"event": event_name, **payload}
    _emit_sink(ctx.sink, event, recorded=False)
    return event


def _clear_availability_error(ctx: _TickContext, job: str) -> None:
    if not (ctx.base_dir / dispatch.NAME).exists(follow_symlinks=False):
        return
    with store.job_transaction(ctx.base_dir, initialize=False) as db:
        store.clear_availability_error_alerts(db, job)


def _clear_project_availability_error(ctx: _TickContext, job: str, project: str) -> None:
    if not (ctx.base_dir / dispatch.NAME).exists(follow_symlinks=False):
        return
    with store.job_transaction(ctx.base_dir, initialize=False) as db:
        store.clear_project_availability_error_alerts(
            db, job, key_prefix=alerts.availability_project_prefix(job, project)
        )


def _advance_schedule(
    ctx: _TickContext,
    job: JobDefinition,
    cron: Cron,
    now: float,
    pause_reason: str | None,
) -> list[dict[str, object]]:
    now_int = int(now)
    now_minute = now_int // 60
    prior, active_before, has_prior = _read_schedule_preview(ctx.base_dir, job.name, now_minute)
    _, preview_candidate = _candidate_plan(cron, prior, now_minute, ctx.localtime)
    blocked: tuple[str, str] | None = None
    checked_availability = False
    snapshot: store.ProcSnapshot | None = None
    prior_blocked = False
    if pause_reason is not None:
        blocked = ("deferred", pause_reason)
    elif active_before is not None:
        blocked = ("deferred", "waiting for availability check after prior run exited")
    elif preview_candidate is not None:
        if has_prior:
            snapshot = _ctx_snapshot(ctx)
            with store.job_transaction(ctx.base_dir, initialize=False, read_only=True) as db:
                prior_blocked = _ctx_prior_block(db, ctx, job.name, snapshot=snapshot) is not None
        if not prior_blocked:
            checked_availability = True
            blocked = ctx.availability(
                ctx.config_dir, ctx.base_dir, job, now, ctx.env, ctx.account_home
            )
    if checked_availability and (blocked is None or blocked[0] != "error"):
        _clear_availability_error(ctx, job.name)
    outcome = _apply_schedule_tx(
        ctx,
        job,
        cron,
        now_int,
        blocked,
        pause_active=pause_reason is not None,
        snapshot=snapshot,
    )
    events = [_record_missed_event(ctx, missed, now_int) for missed in outcome.missed]
    if outcome.skipped is not None:
        events.append(_record_skipped_event(ctx, outcome.skipped, now_int))
    elif outcome.held_candidate is not None and blocked is not None:
        kind, reason = blocked
        payload: dict[str, object] = {
            "job": job.name,
            "status": kind,
            "slot_minute": outcome.held_candidate,
            "reason": reason,
            "at": now_int,
        }
        events.append(_emit_blocked_event(ctx, "job-schedule", payload))
    elif outcome.started is not None:
        events.append(_spawn_new_run(ctx, outcome.started, now_int))
    return events


def _record_trigger_error(
    ctx: _TickContext, job: str, error_text: str, now_int: int
) -> dict[str, object]:
    key = alerts.trigger_error_key(job, error_text)
    text = alerts.trigger_error_text(job, error_text)
    with store.job_transaction(ctx.base_dir, initialize=True) as db:
        store.save_trigger_state(db, TriggerState(job, now_int, error_text, now_int))
        inserted = store.record_error_alert(
            db, key=key, kind="trigger", job=job, text=text, created_at=now_int
        )
    if inserted:
        payload: dict[str, object] = {
            "job": job,
            "status": "error",
            "error": error_text,
            "at": now_int,
        }
        alerts.record_history_event(ctx.base_dir, "job-trigger-error", payload, at=now_int)
        alerts.emit_immediate(
            ctx.config_dir,
            ctx.base_dir,
            Alert(key, text, 0),
            env=ctx.env,
            alert_command=ctx.alert_command,
            error_key=key,
        )
    event: dict[str, object] = {
        "event": "job-trigger",
        "status": "error",
        "job": job,
        "reason": error_text,
        "at": now_int,
    }
    _emit_sink(ctx.sink, event, recorded=True)
    return event


def _create_trigger_run(
    ctx: _TickContext,
    job: JobDefinition,
    new_items: Sequence[dict[str, object]],
    now_int: int,
) -> dict[str, object]:
    run_id = uuid.uuid4().hex
    input_path = store.write_input_file(ctx.base_dir, job.name, run_id, new_items)
    new_ids = [str(item["id"]) for item in new_items]
    try:
        with store.job_transaction(ctx.base_dir, initialize=True) as db:
            if (
                store.active_run(db, job.name, include_result_text=False) is not None
                or _ctx_prior_block(db, ctx, job.name) is not None
            ):
                started: JobRun | None = None
            else:
                started = store.create_run(
                    db,
                    job=job.name,
                    source="trigger",
                    limit_minutes=job.limit_minutes,
                    created_at=now_int,
                    slot_minute=None,
                    state="starting",
                    input_ids=new_ids,
                    input_path=str(input_path),
                    run_id=run_id,
                )
    except BaseException:
        input_path.unlink(missing_ok=True)
        raise
    if started is None:
        input_path.unlink(missing_ok=True)
        return {"event": "job-trigger", "status": "skipped", "job": job.name, "at": now_int}
    return _spawn_new_run(ctx, started, now_int)


def _create_item_run(  # noqa: PLR0913, PLR0917
    ctx: _TickContext,
    job: JobDefinition,
    trigger: TriggerConfig,
    item: Mapping[str, object],
    project: str | None,
    now_int: int,
    snapshot: store.ProcSnapshot | None = None,
) -> JobRun | None:
    item_id = str(item["id"])
    run_id = uuid.uuid4().hex
    at_once = trigger.at_once
    if at_once is None:
        raise ValueError("item runs require a trigger configured with at_once")
    input_path = store.write_input_file(ctx.base_dir, job.name, run_id, [item])
    try:
        with store.job_transaction(ctx.base_dir, initialize=True) as db:
            started: JobRun | None = None
            if (
                len(store.active_runs_for_job(db, job.name, include_result_text=False)) < at_once
                and not store.item_in_active_run(db, job.name, item_id)
                and not store.handed_over_items(db, job.name, [item_id])
                and _item_prior_block(db, ctx, job.name, item_id, snapshot=snapshot) is None
            ):
                started = store.create_run(
                    db,
                    job=job.name,
                    source="trigger",
                    limit_minutes=job.limit_minutes,
                    created_at=now_int,
                    slot_minute=None,
                    state="starting",
                    input_ids=[item_id],
                    input_path=str(input_path),
                    run_id=run_id,
                    item_key=item_id,
                    project=project,
                )
    except store.JobBusyError:
        input_path.unlink(missing_ok=True)
        return None
    except BaseException:
        input_path.unlink(missing_ok=True)
        raise
    if started is None:
        input_path.unlink(missing_ok=True)
        return None
    return started


def _advance_trigger_at_once(  # noqa: PLR0913, PLR0917, PLR0912
    ctx: _TickContext,
    job: JobDefinition,
    trigger: TriggerConfig,
    items: Sequence[dict[str, object]],
    now: float,
    pause_reason: str | None,
    snapshot: store.ProcSnapshot | None,
) -> list[dict[str, object]]:
    now_int = int(now)
    at_once = trigger.at_once
    if at_once is None:
        raise ValueError("item runs require a trigger configured with at_once")
    item_ids = [str(item["id"]) for item in items]
    with store.job_transaction(ctx.base_dir, initialize=True) as db:
        store.save_trigger_state(db, TriggerState(job.name, now_int, None, None))
        store.clear_error_alerts(db, "trigger", job.name)
        handed_over = store.handed_over_items(db, job.name, item_ids)
        busy = store.busy_item_ids(db, job.name)
        pending = [item for item in items if str(item["id"]) not in handed_over | busy]
        accepted, rejected = separate_items(
            db, job=job.name, limit_minutes=job.limit_minutes, items=pending, now=now_int
        )
        room = max(
            0,
            at_once - len(store.active_runs_for_job(db, job.name, include_result_text=False)),
        )
        # Room is applied later, together with availability, so that items of a
        # blocked project never keep later items of open projects from starting.
        candidates: list[tuple[Mapping[str, object], str | None]] = []
        for item, project in accepted:
            if _item_prior_block(db, ctx, job.name, str(item["id"]), snapshot=snapshot) is not None:
                continue
            candidates.append((item, project))
    for rejection in rejected:
        alerts.emit_item_rejection(
            ctx.config_dir,
            ctx.base_dir,
            job=job.name,
            item_id=rejection.item_id,
            error=rejection.error,
            run_id=rejection.run_id,
            alert_key=rejection.alert_key,
            alert_text=rejection.alert_text,
            inserted=rejection.inserted,
            env=ctx.env,
            alert_command=ctx.alert_command,
            now=now_int,
        )
    if not candidates:
        return []
    if pause_reason is not None:
        kind, reason = "deferred", pause_reason
        payload: dict[str, object] = {
            "job": job.name,
            "status": kind,
            "reason": reason,
            "items": len(candidates),
            "at": now_int,
        }
        return [_emit_blocked_event(ctx, "job-trigger", payload)]
    blocked_projects: dict[str, tuple[str, str] | None] = {}
    startable: list[tuple[Mapping[str, object], str | None]] = []
    blocked_counts: dict[str, int] = {}
    taken = 0
    for item, item_project in candidates:
        if taken >= room:
            break
        project = item_project or job.project
        if project not in blocked_projects:
            blocked_projects[project] = ctx.availability(
                ctx.config_dir,
                ctx.base_dir,
                replace(job, project=project),
                now,
                ctx.env,
                ctx.account_home,
            )
        blocked = blocked_projects[project]
        if blocked is None and taken < room:
            startable.append((item, item_project))
            taken += 1
        elif blocked is not None:
            blocked_counts[project] = blocked_counts.get(project, 0) + 1
    for project, blocked in blocked_projects.items():
        if blocked is None or blocked[0] != "error":
            _clear_project_availability_error(ctx, job.name, project)
    events: list[dict[str, object]] = []
    for project in sorted(blocked_counts):
        blocked = blocked_projects[project]
        assert blocked is not None  # noqa: S101
        kind, reason = blocked
        payload = {
            "job": job.name,
            "status": kind,
            "reason": reason,
            "project": project,
            "items": blocked_counts[project],
            "at": now_int,
        }
        events.append(_emit_blocked_event(ctx, "job-trigger", payload))
    for item, item_project in startable:
        started = _create_item_run(ctx, job, trigger, item, item_project, now_int, snapshot)
        if started is not None:
            events.append(_spawn_new_run(ctx, started, now_int))
    return events


def _read_trigger_last_checked(base_dir: Path, job_names: Sequence[str]) -> dict[str, int]:
    if not job_names or not (base_dir / dispatch.NAME).exists(follow_symlinks=False):
        return {}
    with store.job_transaction(base_dir, initialize=False, read_only=True) as db:
        return {
            name: state.last_checked_at
            if (state := store.get_trigger_state(db, name)) is not None
            else 0
            for name in job_names
        }


def _deferred_budget_event(ctx: _TickContext, job_name: str, now_int: int) -> dict[str, object]:
    deferred: dict[str, object] = {
        "event": "job-trigger",
        "job": job_name,
        "status": "deferred-budget",
        "at": now_int,
    }
    _emit_sink(ctx.sink, deferred, recorded=False)
    return deferred


def _start_or_defer_trigger_run(
    ctx: _TickContext,
    job: JobDefinition,
    new_items: Sequence[dict[str, object]],
    now: float,
    pause_reason: str | None,
) -> list[dict[str, object]]:
    now_int = int(now)
    if pause_reason is not None:
        blocked: tuple[str, str] | None = ("deferred", pause_reason)
    else:
        blocked = ctx.availability(
            ctx.config_dir, ctx.base_dir, job, now, ctx.env, ctx.account_home
        )
        if blocked is None or blocked[0] != "error":
            _clear_availability_error(ctx, job.name)
    if blocked is not None:
        kind, reason = blocked
        payload: dict[str, object] = {
            "job": job.name,
            "status": kind,
            "reason": reason,
            "items": len(new_items),
            "at": now_int,
        }
        return [_emit_blocked_event(ctx, "job-trigger", payload)]
    return [_create_trigger_run(ctx, job, new_items, now_int)]


def _poll_trigger_items(
    ctx: _TickContext,
    job: JobDefinition,
    trigger: TriggerConfig,
    now_int: int,
    timeout_seconds: float,
) -> tuple[list[dict[str, object]] | None, list[dict[str, object]]]:
    if trigger.command is None:
        raise ValueError("command trigger requires command")
    try:
        items = ctx.trigger_runner(trigger.command, env=ctx.env, timeout_seconds=timeout_seconds)
    except triggers.TriggerTimeoutError as exc:
        if timeout_seconds < triggers.DEFAULT_TIMEOUT_SECONDS:
            return None, [_deferred_budget_event(ctx, job.name, now_int)]
        return None, [_record_trigger_error(ctx, job.name, str(exc), now_int)]
    except triggers.TriggerError as exc:
        return None, [_record_trigger_error(ctx, job.name, str(exc), now_int)]
    return items, []


def _advance_after_job_trigger(  # noqa: PLR0913, PLR0917
    ctx: _TickContext,
    job: JobDefinition,
    trigger: TriggerConfig,
    now: float,
    pause_reason: str | None,
    snapshot: store.ProcSnapshot | None,
) -> list[dict[str, object]]:
    upstream_job = trigger.after_job
    if upstream_job is None:
        raise ValueError("after_job trigger requires after_job")
    now_int = int(now)
    with store.job_transaction(ctx.base_dir, initialize=True) as db:
        if (
            store.active_run(db, job.name, include_result_text=False) is not None
            or _ctx_prior_block(db, ctx, job.name, snapshot=snapshot) is not None
        ):
            return []
        store.save_trigger_state(db, TriggerState(job.name, now_int, None, None))
        store.clear_error_alerts(db, "trigger", job.name)
        unread = store.settled_runs_for_downstream(
            db, upstream_job=upstream_job, downstream_job=job.name
        )
    if not unread:
        return []
    ready_count = len(unread) >= trigger.min_items
    ready_wait = (
        trigger.max_wait_minutes is not None
        and now_int - unread[0].ended_at >= trigger.max_wait_minutes * 60
    )
    if not (ready_count or ready_wait):
        return []
    selected = unread[: trigger.max_items] if trigger.max_items is not None else unread
    new_items: list[dict[str, object]] = [
        {
            "id": run.run_id,
            "item": run.item_key,
            "project": run.project,
            "result": run.result_path,
        }
        for run in selected
    ]
    return _start_or_defer_trigger_run(ctx, job, new_items, now, pause_reason)


def _trigger_precheck(
    ctx: _TickContext,
    job: JobDefinition,
    trigger: TriggerConfig,
    now_int: int,
) -> tuple[bool, store.ProcSnapshot | None]:
    last_checked_at = 0
    blocked = False
    has_prior = False
    if (ctx.base_dir / dispatch.NAME).exists(follow_symlinks=False):
        with store.job_transaction(ctx.base_dir, initialize=False, read_only=True) as db:
            state = store.get_trigger_state(db, job.name)
            last_checked_at = state.last_checked_at if state is not None else 0
            if now_int - last_checked_at < trigger.every_minutes * 60:
                return False, None
            if ctx.apply:
                if trigger.at_once is None:
                    blocked = store.active_run(db, job.name, include_result_text=False) is not None
                    has_prior = not blocked and store.has_prior_attempts(db, job.name)
                else:
                    active_count = len(
                        store.active_runs_for_job(db, job.name, include_result_text=False)
                    )
                    blocked = active_count >= trigger.at_once
                    has_prior = store.has_prior_attempts(db, job.name)
    if now_int - last_checked_at < trigger.every_minutes * 60 or blocked:
        return False, None
    snapshot: store.ProcSnapshot | None = None
    if ctx.apply:
        snapshot = _ctx_snapshot(ctx)
        if has_prior and trigger.at_once is None:
            with store.job_transaction(ctx.base_dir, initialize=False, read_only=True) as db:
                if _ctx_prior_block(db, ctx, job.name, snapshot=snapshot) is not None:
                    return False, None
    return True, snapshot


def _item_prior_block(
    db: sqlite3.Connection,
    ctx: _TickContext,
    job_name: str,
    item_id: str,
    *,
    snapshot: store.ProcSnapshot | None = None,
) -> str | None:
    if not store.run_carries_item(db, job_name, item_id):
        return None
    evidence = snapshot if snapshot is not None else _ctx_snapshot(ctx)
    if evidence.table is None:
        return store.UNVERIFIED_PRIOR_REASON
    if store.prior_attempt_newer_than(db, job_name, item_id, evidence.taken_at):
        return "item's prior run is newer than this tick's process snapshot"
    live = store.live_prior_attempt_for_item(db, job_name, item_id, evidence.table)
    if live is not None:
        return store.live_prior_reason(*live)
    return None


def _advance_trigger(  # noqa: PLR0913, PLR0911
    ctx: _TickContext,
    job: JobDefinition,
    trigger: TriggerConfig,
    now: float,
    pause_reason: str | None,
    *,
    timeout_seconds: float = triggers.DEFAULT_TIMEOUT_SECONDS,
) -> list[dict[str, object]]:
    now_int = int(now)
    ready, snapshot = _trigger_precheck(ctx, job, trigger, now_int)
    if not ready:
        return []
    if not ctx.apply:
        event: dict[str, object] = {
            "event": "job-trigger",
            "status": "due",
            "job": job.name,
            "at": now_int,
        }
        _emit_sink(ctx.sink, event, recorded=False)
        return [event]
    if trigger.after_job is not None:
        return _advance_after_job_trigger(ctx, job, trigger, now, pause_reason, snapshot)
    items, err_events = _poll_trigger_items(ctx, job, trigger, now_int, timeout_seconds)
    if items is None:
        return err_events
    if trigger.at_once is not None:
        return _advance_trigger_at_once(ctx, job, trigger, items, now, pause_reason, snapshot)

    item_ids = [str(item["id"]) for item in items]
    with store.job_transaction(ctx.base_dir, initialize=True) as db:
        if (
            store.active_run(db, job.name, include_result_text=False) is not None
            or _ctx_prior_block(db, ctx, job.name, snapshot=snapshot) is not None
        ):
            return []
        store.save_trigger_state(db, TriggerState(job.name, now_int, None, None))
        store.clear_error_alerts(db, "trigger", job.name)
        new_items = triggers.filter_new_items(
            items, store.handed_over_items(db, job.name, item_ids)
        )
    if not new_items:
        return []
    return _start_or_defer_trigger_run(ctx, job, new_items, now, pause_reason)


def _report_job_exception(
    ctx: _TickContext,
    job_name: str,
    phase: str,
    exc: Exception,
    now_int: int,
) -> dict[str, object]:
    detail = str(exc) or type(exc).__name__
    error_text = f"{phase} failed: {detail}"
    event_name = "job-schedule" if phase == "schedule" else "job-trigger-error"
    kind = "definition" if phase == "schedule" else "trigger"
    key = (
        alerts.schedule_error_key(job_name, error_text)
        if phase == "schedule"
        else alerts.trigger_error_key(job_name, error_text)
    )
    text = (
        alerts.schedule_error_text(job_name, error_text)
        if phase == "schedule"
        else alerts.trigger_error_text(job_name, error_text)
    )
    payload: dict[str, object] = {
        "job": job_name,
        "status": "error",
        "phase": phase,
        "error": error_text,
        "at": now_int,
    }
    if not ctx.apply:
        event: dict[str, object] = {"event": event_name, **payload}
        _emit_sink(ctx.sink, event, recorded=False)
        return event
    try:
        with store.job_transaction(ctx.base_dir, initialize=True) as db:
            if phase == "schedule":
                store.clear_schedule_error_alerts(db, job_name, keep_key=key)
            inserted = store.record_error_alert(
                db, key=key, kind=kind, job=job_name, text=text, created_at=now_int
            )
        if inserted:
            alerts.record_history_event(ctx.base_dir, event_name, payload, at=now_int)
            alerts.emit_immediate(
                ctx.config_dir,
                ctx.base_dir,
                Alert(key, text, 0),
                env=ctx.env,
                alert_command=ctx.alert_command,
                error_key=key,
            )
    except JOB_ISOLATION_ERRORS as report_exc:
        fallback: dict[str, object] = {
            "event": event_name,
            "job": job_name,
            "status": "error",
            "phase": phase,
            "error": error_text,
            "report_error": str(report_exc) or type(report_exc).__name__,
            "at": now_int,
        }
        print(render(fallback, now_int), file=sys.stderr)
        _emit_sink(ctx.sink, fallback, recorded=False)
        return fallback
    event = {"event": event_name, **payload}
    _emit_sink(ctx.sink, event, recorded=inserted)
    return event


def _run_triggers(
    ctx: _TickContext,
    trigger_jobs: Sequence[JobDefinition],
    current_now: float,
    pause_reason: str | None,
) -> list[dict[str, object]]:
    if not trigger_jobs:
        return []
    now_int = int(current_now)
    try:
        last_checked = _read_trigger_last_checked(ctx.base_dir, [job.name for job in trigger_jobs])
    except JOB_ISOLATION_ERRORS as exc:
        if not ctx.apply:
            return [
                _report_job_exception(ctx, job.name, "trigger", exc, now_int)
                for job in trigger_jobs
            ]
        last_checked = {}
    due_triggers = sorted(
        (
            (last_checked.get(job.name, 0), job.name, job, job.trigger)
            for job in trigger_jobs
            if job.trigger is not None
            and now_int - last_checked.get(job.name, 0) >= job.trigger.every_minutes * 60
        ),
        key=lambda entry: (entry[0], entry[1]),
    )
    events: list[dict[str, object]] = []
    if not ctx.apply:
        for _checked_at, _name, job, _trigger in due_triggers:
            event: dict[str, object] = {
                "event": "job-trigger",
                "status": "due",
                "job": job.name,
                "at": now_int,
            }
            _emit_sink(ctx.sink, event, recorded=False)
            events.append(event)
        return events
    budget_deadline = ctx.monotonic() + ctx.trigger_budget_seconds
    exhausted = False
    for _checked_at, _name, job, trigger in due_triggers:
        remaining = 0.0 if exhausted else budget_deadline - ctx.monotonic()
        if remaining <= 0:
            exhausted = True
            events.append(_deferred_budget_event(ctx, job.name, now_int))
            continue
        timeout_seconds = min(triggers.DEFAULT_TIMEOUT_SECONDS, remaining)
        try:
            step_events = _advance_trigger(
                ctx,
                job,
                trigger,
                current_now,
                pause_reason,
                timeout_seconds=timeout_seconds,
            )
        except JOB_ISOLATION_ERRORS as exc:
            events.append(_report_job_exception(ctx, job.name, "trigger", exc, now_int))
            continue
        events.extend(step_events)
        if any(event.get("status") == "deferred-budget" for event in step_events):
            exhausted = True
    return events


def _run_jobs_unlocked(
    ctx: _TickContext,
    loaded: definitions.LoadedJobs,
    current_now: float,
    start_decision: Callable[[], service_policy.StartDecision],
) -> list[dict[str, object]]:
    # One eager snapshot per tick: every prior-process judgement in the tick,
    # inside or outside a transaction, uses the same evidence and its stamp.
    ctx = replace(
        ctx,
        proc_snapshot=store.ProcSnapshot(
            _safe_proc_table(ctx.proc_table, ctx.own_pid), current_now
        ),
    )
    now_int = int(current_now)
    events = _handle_definition_errors(ctx, loaded.errors, tuple(loaded.jobs), now_int)
    pause_reason: str | None = None
    if ctx.apply:
        decision = start_decision()
        if decision.decision != "allowed":
            pause_reason = decision.reason
    for job in loaded.jobs.values():
        if job.cron is not None:
            try:
                if ctx.apply:
                    events.extend(_advance_schedule(ctx, job, job.cron, current_now, pause_reason))
                else:
                    events.extend(_advance_schedule_dry(ctx, job, job.cron, now_int))
            except JOB_ISOLATION_ERRORS as exc:
                events.append(_report_job_exception(ctx, job.name, "schedule", exc, now_int))
    if pause_reason is None:
        trigger_jobs = [job for job in loaded.jobs.values() if job.trigger is not None]
        events.extend(_run_triggers(ctx, trigger_jobs, current_now, pause_reason))
    return events


def tick_jobs(  # noqa: PLR0913
    config_path: Path,
    state_dir: Path,
    *,
    env: Mapping[str, str],
    account_home: Path | None,
    as_clock: bool,
    apply: bool,
    now: float | None = None,
    alert_command: object = None,
    sink: Sink | None = None,
    spawner: Spawner = _default_spawn,
    proc_table: Callable[[], Mapping[int, Process]] = startup_process_table,
    own_pid: Callable[[], int] = os.getpid,
    availability: AvailabilityFn = _check_availability,
    trigger_runner: Callable[..., list[dict[str, object]]] = triggers.run_trigger,
    start_decision: Callable[[], service_policy.StartDecision] = (
        service_policy.installed_start_decision
    ),
    localtime: LocalTimeFn = datetime.fromtimestamp,
    trigger_budget_seconds: float = DEFAULT_TRIGGER_TICK_BUDGET_SECONDS,
    monotonic: Callable[[], float] = time.monotonic,
) -> list[dict[str, object]]:
    config = config_path.absolute()
    base_dir = state_dir.absolute()
    current_now = time.time() if now is None else now
    now_int = int(current_now)
    settings = load_settings(config, account_home=account_home)
    jobs_present = (settings.agents_dir / definitions.JOBS_DIR).exists(follow_symlinks=False)
    db_exists = (base_dir / dispatch.NAME).exists(follow_symlinks=False)
    has_error_alerts = False
    if not jobs_present:
        if not db_exists:
            return []
        with store.job_transaction(base_dir, initialize=False, read_only=True) as db:
            has_active = bool(store.active_runs(db, include_result_text=False))
            has_error_alerts = store.has_error_alerts(db)
        if not has_active and not (apply and has_error_alerts):
            return []
    lock_ctx: contextlib.AbstractContextManager[bool] = (
        _jobs_tick_lock(base_dir) if apply else contextlib.nullcontext(True)
    )
    with lock_ctx as acquired:
        if not acquired:
            return []
        events = recover_orphaned_watchers(
            base_dir,
            config,
            env=env,
            as_clock=as_clock,
            apply=apply,
            spawner=spawner,
            proc_table=proc_table,
            own_pid=own_pid,
            config_dir=config.parent,
            alert_command=alert_command,
            now=now_int,
            clock=time.time if now is None else None,
            sink=sink,
            _locked=apply,
        )
        loaded = definitions.load_jobs(settings.agents_dir)
        if not loaded.present:
            if apply and db_exists and has_error_alerts:
                with store.job_transaction(base_dir, initialize=False) as db:
                    store.prune_error_alerts(db, active_definition_keys=(), live_jobs=())
            return events
        ctx = _TickContext(
            config_dir=config.parent,
            config_path=config,
            base_dir=base_dir,
            env=env,
            account_home=account_home,
            as_clock=as_clock,
            apply=apply,
            alert_command=alert_command,
            spawner=spawner,
            availability=availability,
            trigger_runner=trigger_runner,
            localtime=localtime,
            sink=sink,
            proc_table=proc_table,
            own_pid=own_pid,
            trigger_budget_seconds=trigger_budget_seconds,
            monotonic=monotonic,
        )
        events.extend(_run_jobs_unlocked(ctx, loaded, current_now, start_decision))
        return events
