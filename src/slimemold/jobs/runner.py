import json
import os
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Protocol

from slimemold.config import service_policy
from slimemold.jobs import alerts, definitions, force_end, items, store
from slimemold.jobs.definitions import JobDefinition
from slimemold.jobs.force_end import ForceOutcome
from slimemold.jobs.store import JobRun
from slimemold.runtime.launch_records import format_process_list_error
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process, processes, startup_process_table
from slimemold.scheduler.clock_io import ServiceError, child_environment
from slimemold.spores import (
    attempt_close_nudge,
    attempt_exit,
    attempt_members,
    attempt_observed,
    attempt_readiness,
    attempt_start,
    attempt_start_notice,
    dispatch,
    spore_checkout,
    spore_levels,
    spore_start,
)
from slimemold.spores.attempt_exit import ExitCheck
from slimemold.spores.attempt_members import PinnedLaunch
from slimemold.spores.attempt_readiness import Call
from slimemold.spores.attempt_start import LauncherSource, StartupProgress
from slimemold.spores.dispatch import Choice, table_exists, transaction

POLL_SECONDS = 1.0
GRACE_SECONDS = 60
START_TIMEOUT = 300
CLOSE_WAIT_SECONDS = 120
CLAUDE_NUDGE_AFTER = 30
NOTICE_RETRY_LIMIT = 3

TRANSIENT_ERRORS = (
    OSError,
    LookupError,
    ValueError,
    TypeError,
    sqlite3.Error,
    subprocess.SubprocessError,
    ServiceError,
)


class AdvanceFn(Protocol):
    def __call__(  # noqa: PLR0913
        self,
        directory: Path,
        receipt: str,
        launcher: LauncherSource,
        call: Call,
        /,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress: ...


class SendNoticeFn(Protocol):
    def __call__(  # noqa: PLR0913
        self,
        directory: Path,
        attempt: str,
        session: str,
        /,
        *,
        origin: bool,
        call: Call,
        origin_call: attempt_observed.Call,
    ) -> bool: ...


class SendMessageFn(Protocol):
    def __call__(  # noqa: PLR0913
        self,
        directory: Path,
        attempt: str,
        session: str,
        call: Call,
        /,
        *,
        key: str,
        body: str,
        phase: str = "start notice",
        settled: bool = False,
        harnesses: frozenset[str] | None = None,
        sender: str | None = None,
        timeout: float = attempt_start_notice.SEND_TIMEOUT,
    ) -> tuple[bool, str | None]: ...


class CleanupFn(Protocol):
    def __call__(
        self,
        directory: Path,
        attempt: str,
        env: Mapping[str, str],
        /,
        *,
        accepted: bool = False,
        exited: Callable[[Path], bool] | None = None,
    ) -> dict[str, str] | None: ...


class ForceEndFn(Protocol):
    def __call__(
        self,
        directory: Path,
        attempt_id: str,
        env: Mapping[str, str],
        /,
        *,
        config_home: Path | None = None,
        config_dir: Path | None = None,
    ) -> ForceOutcome: ...


type ChooseFactoryFn = Callable[
    [Path, Path, JobDefinition, float, Mapping[str, str]],
    Callable[[str | None], Choice],
]


@dataclass(frozen=True)
class RunnerConfig:
    poll_seconds: float = POLL_SECONDS
    grace_seconds: int = GRACE_SECONDS
    start_timeout: int = START_TIMEOUT
    close_wait_seconds: int = CLOSE_WAIT_SECONDS
    claude_nudge_after: int = CLAUDE_NUDGE_AFTER
    notice_retry_limit: int = NOTICE_RETRY_LIMIT
    config_home: Path | None = None
    config_dir: Path | None = None
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    own_pid: Callable[[], int] = os.getpid
    processes: Callable[[], Mapping[int, Process]] = processes
    claim_processes: Callable[[], Mapping[int, Process]] = startup_process_table
    call: Call = attempt_readiness.session_command
    origin_call: attempt_observed.Call | None = None
    launcher_source: Callable[[Path, Mapping[str, str]], LauncherSource] | None = None
    advance: AdvanceFn = attempt_start.advance_startup
    send_notice: SendNoticeFn = attempt_start_notice.send_start_notice
    send_message: SendMessageFn = attempt_start_notice.send_pinned_message
    verify_exit: Callable[[Path, str], ExitCheck] = attempt_exit.verify_exit
    cleanup: CleanupFn = spore_checkout.cleanup
    force_end: ForceEndFn = force_end.force_end
    choose_factory: ChooseFactoryFn | None = None
    on_event: Callable[[str, Mapping[str, object]], None] | None = None
    on_terminal: Callable[[JobRun], None] | None = None


@dataclass(frozen=True)
class _Context:
    directory: Path
    env: Mapping[str, str]
    config_home: Path
    config_dir: Path
    config: RunnerConfig
    watcher: tuple[int, int]
    job: JobDefinition | None

    @property
    def origin_call(self) -> attempt_observed.Call:
        if self.config.origin_call is not None:
            return self.config.origin_call
        return partial(spore_start.native_command, child_environment(self.env))

    @property
    def launcher(self) -> LauncherSource:
        if self.config.launcher_source is not None:
            return self.config.launcher_source(self.directory, self.env)
        return partial(
            spore_start.launcher_for,
            self.directory,
            self.env,
            config_home=self.config_home,
            config_dir=self.config_dir,
        )


def _config_home(config_home: Path | None, env: Mapping[str, str]) -> Path:
    return config_home or Path(
        env.get("XDG_CONFIG_HOME") or service_policy.account_home(env) / ".config"
    )


def _emit(ctx: _Context, event: str, payload: Mapping[str, object]) -> None:
    if ctx.config.on_event is not None:
        ctx.config.on_event(event, {"at": int(ctx.config.clock()), **payload})


def _make_selector(  # noqa: PLR0913
    ctx_dir: Path,
    config_home: Path,
    job: JobDefinition,
    now: float,
    *,
    env: Mapping[str, str],
    config: RunnerConfig,
    project: str | None = None,
) -> Callable[[str | None], Choice]:
    config_dir = config.config_dir or (config_home / "slimemold")
    if config.choose_factory is not None:
        return config.choose_factory(config_dir, ctx_dir, job, now, env)
    policy = spore_levels.dispatch_policy(config_dir, project or job.project, env)
    select = spore_levels.selector(
        config_dir,
        ctx_dir,
        job.level,
        job.priority,
        now,
        policy=policy,
        exclude_harnesses=definitions.EXCLUDED_HARNESSES,
    )
    if select.prepare is not None:
        select.prepare()
    return select


def _watcher_identity(
    config: RunnerConfig,
) -> tuple[tuple[int, int], Mapping[int, Process]] | None:
    table = _safe_processes(config)
    if table is None:
        return None
    pid = config.own_pid()
    return (pid, int(table[pid].start.timestamp())), table


def _safe_processes(config: RunnerConfig) -> Mapping[int, Process] | None:
    try:
        table = config.processes()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return table if config.own_pid() in table else None


def _finish_row(db: sqlite3.Connection, attempt_id: str) -> tuple[str, str] | None:
    if not table_exists(db, "attempt_finishes"):
        return None
    row = db.execute(
        "SELECT receipt, report FROM attempt_finishes WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    return (str(row[0]), str(row[1])) if row is not None else None


def _session_for_attempt(db: sqlite3.Connection, attempt_id: str) -> str | None:
    if not table_exists(db, "attempt_readiness"):
        return None
    row = db.execute(
        "SELECT session FROM attempt_readiness WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    return str(row[0]) if row is not None and isinstance(row[0], str) and row[0] else None


def _harness_for_attempt(db: sqlite3.Connection, attempt_id: str) -> str | None:
    if not attempt_members.has_ownership_tables(db):
        return None
    launch = attempt_members.stored(db, attempt_id)
    return launch.key[1] if launch is not None else None


def _readiness_failure(db: sqlite3.Connection, attempt_id: str) -> str | None:
    if not table_exists(db, "attempt_readiness"):
        return None
    row = db.execute(
        "SELECT failure FROM attempt_readiness WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    return str(row[0]) if row is not None and isinstance(row[0], str) and row[0] else None


def _latest_attempt_state(
    directory: Path, run_id: str
) -> tuple[JobRun | None, str | None, PinnedLaunch | None, str | None]:
    with transaction(directory, initialize=False, read_only=True) as db:
        run = store.get_run(db, run_id)
        if run is None:
            return None, None, None, None
        attempts = store.attempts_for_run(db, run_id)
        if not attempts:
            return run, None, None, None
        attempt_id = attempts[-1].attempt_id
        launch = (
            attempt_members.stored(db, attempt_id)
            if attempt_members.has_ownership_tables(db)
            else None
        )
        session = _session_for_attempt(db, attempt_id)
        return run, attempt_id, launch, session


def _is_fenced_owner(run: JobRun | None, watcher: tuple[int, int]) -> bool:
    return run is not None and (run.watcher_pid, run.watcher_started_at) == watcher


def _safe_cleanup(
    ctx: _Context,
    attempt_id: str,
    *,
    accepted: bool,
    exited: Callable[[Path], bool] | None,
) -> dict[str, str] | None:
    with suppress(OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
        return ctx.config.cleanup(
            ctx.directory, attempt_id, ctx.env, accepted=accepted, exited=exited
        )
    return None


def _startup_exited(ctx: _Context, attempt_id: str, checkout: Path) -> bool:
    if ctx.config.processes is processes:
        return attempt_start.startup_has_exited(ctx.directory, attempt_id, checkout)
    table = _safe_processes(ctx.config)
    if table is None:
        return False
    known = attempt_start.failed_generations(ctx.directory, attempt_id)
    return not any(root.live(table) for root in known)


def _pins_exited(ctx: _Context, launch: PinnedLaunch) -> bool:
    table = _safe_processes(ctx.config)
    if table is None:
        return False
    return not any(Generation(pin.pid, pin.started_at).live(table) for pin in launch.processes)


def _materialize_result(ctx: _Context, run: JobRun) -> JobRun:
    if run.result_text is None or run.result_path is not None:
        return run
    path = store.write_result_file(ctx.directory, run.job, run.run_id, run.result_text)
    with store.job_transaction(ctx.directory, initialize=False) as db:
        store.update_run_fenced(
            db,
            run.run_id,
            watcher_pid=ctx.watcher[0],
            watcher_started_at=ctx.watcher[1],
            fields={"result_path": str(path)},
        )
        return store.get_run(db, run.run_id) or run


def _mark_terminal(  # noqa: PLR0913
    ctx: _Context,
    run_id: str,
    *,
    state: str,
    reason: str | None,
    allowed_states: frozenset[str],
    end_kind: str | None = None,
    extra_event: Mapping[str, object] | None = None,
) -> tuple[JobRun, bool]:
    ended_at = int(ctx.config.clock())
    fields: dict[str, object] = {
        "state": state,
        "end_kind": end_kind,
        "ended_at": ended_at,
        "reason": reason,
    }
    with store.job_transaction(ctx.directory, initialize=False) as db:
        updated = store.update_run_fenced(
            db,
            run_id,
            watcher_pid=ctx.watcher[0],
            watcher_started_at=ctx.watcher[1],
            fields=fields,
            allowed_states=allowed_states,
        )
        current = store.get_run(db, run_id)
        if updated and current is not None and state == "skipped" and current.source == "schedule":
            current = store.requeue_skipped_slot(db, current)
        if (
            updated
            and current is not None
            and state in ("failed", "forced")
            and current.input_ids
            and current.result_text is None
        ):
            given_up = store.record_trigger_item_failures(
                db, current.job, current.input_ids, run_id, ended_at, limit=2
            )
            if given_up:
                updated_reason = store.append_give_up_reason(reason, given_up)
                store.update_run_fenced(
                    db,
                    run_id,
                    watcher_pid=ctx.watcher[0],
                    watcher_started_at=ctx.watcher[1],
                    fields={"reason": updated_reason},
                )
                current = store.get_run(db, run_id)
    if current is None:
        raise ValueError(f"job run {run_id} disappeared")
    if updated:
        payload: dict[str, object] = {
            "run_id": current.run_id,
            "job": current.job,
            "state": current.state,
            "reason": current.reason,
            "result_path": current.result_path,
        }
        if extra_event:
            payload.update(extra_event)
        _emit(ctx, "job-finished", payload)
        if ctx.config.on_terminal is not None:
            ctx.config.on_terminal(current)
    return current, updated


def _force_end_attempt(ctx: _Context, attempt_id: str) -> ForceOutcome:
    return ctx.config.force_end(
        ctx.directory,
        attempt_id,
        ctx.env,
        config_home=ctx.config_home,
        config_dir=ctx.config_dir,
    )


def _cleanup_failed_start(ctx: _Context, attempt_id: str) -> tuple[str | None, str | None]:
    with transaction(ctx.directory, initialize=False, read_only=True) as db:
        pinned = (
            attempt_members.stored(db, attempt_id)
            if attempt_members.has_ownership_tables(db)
            else None
        )
    if pinned is not None:
        outcome = _force_end_attempt(ctx, attempt_id)
        if outcome.status not in ("ended", "already_ended"):
            return outcome.status, f"cleanup {outcome.status}: {outcome.detail}"
    else:
        table = _safe_processes(ctx.config)
        if table is None:
            return "not_observed", "cannot verify unpinned startup processes exited"
        known = attempt_start.failed_generations(ctx.directory, attempt_id)
        if any(root.live(table) for root in known):
            return "still_running", "unpinned startup processes still running"
    _safe_cleanup(
        ctx,
        attempt_id,
        accepted=False,
        exited=lambda path: _startup_exited(ctx, attempt_id, path),
    )
    return None, None


def _retry_start_notice(ctx: _Context, run_id: str, attempt_id: str, session: str) -> None:
    for _ in range(ctx.config.notice_retry_limit):
        sent = ctx.config.send_notice(
            ctx.directory,
            attempt_id,
            session,
            origin=False,
            call=ctx.config.call,
            origin_call=ctx.origin_call,
        )
        if sent:
            return
        with transaction(ctx.directory, initialize=False, read_only=True) as db:
            current = store.get_run(db, run_id)
        if not _is_fenced_owner(current, ctx.watcher) or (
            current is not None and current.state != "starting"
        ):
            return
        ctx.config.sleep(ctx.config.poll_seconds)


@dataclass(frozen=True)
class _PacingHold:
    reason: str


def _create_retry_attempt(
    ctx: _Context, run: JobRun, last_result_path: str | None, input_path: str | None
) -> store.CreatedAttempt | _PacingHold | str:
    if ctx.job is None:
        return "job definition unavailable for retry"
    now = ctx.config.clock()
    project = run.project or ctx.job.project
    try:
        choose = _make_selector(
            ctx.directory,
            ctx.config_home,
            ctx.job,
            now,
            env=ctx.env,
            config=ctx.config,
            project=project,
        )
        with store.job_transaction(ctx.directory, initialize=False) as db:
            current = store.get_run(db, run.run_id)
            if not _is_fenced_owner(current, ctx.watcher) or (
                current is not None and current.state != "starting"
            ):
                return "run no longer starting"
            created = store.insert_job_attempt(
                db,
                run_id=run.run_id,
                job=run.job,
                project=project,
                level=ctx.job.level,
                priority=ctx.job.priority,
                brief=ctx.job.brief,
                try_number=2,
                choose=choose,
                last_result_path=None if run.item_key else last_result_path,
                input_path=input_path,
                now=int(now),
            )
    except spore_levels.Deferred as exc:
        if run.source != "manual" or run.item_key:
            return _PacingHold(f"deferred by subscription pacing for project {project}: {exc}")
        return f"retry failed: {exc}"
    except (ValueError, OSError, sqlite3.Error) as exc:
        return f"retry failed: {exc}"
    return created


@dataclass(frozen=True)
class _AttemptSlot:
    receipt: str
    attempt_id: str
    try_number: int
    last_result_path: str | None
    input_path: str | None


def _ensure_initial_attempt(  # noqa: PLR0911
    ctx: _Context, run: JobRun
) -> tuple[_AttemptSlot, str | None] | JobRun:
    with transaction(ctx.directory, initialize=False, read_only=True) as db:
        attempts = store.attempts_for_run(db, run.run_id)
        first_failure = _readiness_failure(db, attempts[0].attempt_id) if attempts else None
    if attempts:
        latest = attempts[-1]
        return (
            _AttemptSlot(
                latest.receipt,
                latest.attempt_id,
                latest.try_number,
                latest.last_result_path,
                latest.input_path,
            ),
            first_failure,
        )
    if ctx.job is None:
        result, _ = _mark_terminal(
            ctx,
            run.run_id,
            state="failed",
            reason="job definition unavailable to start attempt",
            allowed_states=frozenset({"starting"}),
        )
        return result
    now = ctx.config.clock()
    project = run.project or ctx.job.project
    try:
        choose = _make_selector(
            ctx.directory,
            ctx.config_home,
            ctx.job,
            now,
            env=ctx.env,
            config=ctx.config,
            project=project,
        )
        with store.job_transaction(ctx.directory, initialize=False) as db:
            current = store.get_run(db, run.run_id)
            if not _is_fenced_owner(current, ctx.watcher) or (
                current is not None and current.state != "starting"
            ):
                return current or run
            last_result = None if run.item_key else store.latest_result_path(db, run.job)
            created = store.insert_job_attempt(
                db,
                run_id=run.run_id,
                job=run.job,
                project=project,
                level=ctx.job.level,
                priority=ctx.job.priority,
                brief=ctx.job.brief,
                try_number=1,
                choose=choose,
                last_result_path=last_result,
                input_path=run.input_path,
                now=int(now),
            )
    except spore_levels.Deferred as exc:
        if run.source != "manual" or run.item_key:
            result, _ = _mark_terminal(
                ctx,
                run.run_id,
                state="skipped",
                reason=f"deferred by subscription pacing for project {project}: {exc}",
                allowed_states=frozenset({"starting"}),
            )
            return result
        result, _ = _mark_terminal(
            ctx,
            run.run_id,
            state="failed",
            reason=f"start failed: {exc}",
            allowed_states=frozenset({"starting"}),
        )
        return result
    except (ValueError, OSError, sqlite3.Error) as exc:
        result, _ = _mark_terminal(
            ctx,
            run.run_id,
            state="failed",
            reason=f"start failed: {exc}",
            allowed_states=frozenset({"starting"}),
        )
        return result
    _emit(
        ctx,
        "job-started",
        {
            "run_id": run.run_id,
            "job": run.job,
            "source": run.source,
            "attempt_id": created.attempt_id,
            "try_number": 1,
        },
    )
    return (
        _AttemptSlot(
            created.receipt,
            created.attempt_id,
            created.try_number,
            created.last_result_path,
            created.input_path,
        ),
        None,
    )


def _advance_once(
    ctx: _Context, run: JobRun, receipt: str, deadline: int
) -> tuple[str, str, StartupProgress | None]:
    retryable_errors = (
        attempt_readiness.UnreadableReport,
        ServiceError,
        subprocess.SubprocessError,
        OSError,
        sqlite3.Error,
    )
    try:
        progress = ctx.config.advance(
            ctx.directory,
            receipt,
            ctx.launcher,
            ctx.config.call,
            deadline=deadline,
            lead=f"job-{run.job}",
            origin_call=ctx.origin_call,
        )
    except retryable_errors as exc:
        if ctx.config.clock() < deadline:
            return "retry_wait", str(exc), None
        return "failed", str(exc), None
    except ValueError as exc:
        return "failed", str(exc), None
    if isinstance(progress.status, service_policy.StartDecision):
        return "held", f"start {progress.status.decision}: {progress.status.reason}", progress
    return progress.status.state, progress.status.detail, progress


def _mark_started(ctx: _Context, run_id: str, progress: StartupProgress) -> JobRun:
    status = progress.status
    if (
        progress.notice_failed
        and not isinstance(status, service_policy.StartDecision)
        and status.session is not None
    ):
        _retry_start_notice(ctx, run_id, progress.attempt_id, status.session)
    started_at = int(ctx.config.clock())
    with store.job_transaction(ctx.directory, initialize=False) as db:
        updated = store.mark_started(
            db,
            run_id,
            watcher_pid=ctx.watcher[0],
            watcher_started_at=ctx.watcher[1],
            started_at=started_at,
        )
    if updated is None:
        raise ValueError(f"job run {run_id} disappeared")
    return updated


def _handle_try_failure(
    ctx: _Context,
    run: JobRun,
    slot: _AttemptSlot,
    detail: str,
    first_detail: str | None,
) -> tuple[_AttemptSlot, str | None] | JobRun:
    cleanup_end_kind, cleanup_error = _cleanup_failed_start(ctx, slot.attempt_id)
    if cleanup_error is not None:
        result, _ = _mark_terminal(
            ctx,
            run.run_id,
            state="failed",
            end_kind=cleanup_end_kind,
            reason=f"start failed on try {slot.try_number} ({detail}); {cleanup_error}",
            allowed_states=frozenset({"starting"}),
            extra_event={"end_kind": cleanup_end_kind} if cleanup_end_kind is not None else None,
        )
        return result
    if slot.try_number == 1:
        if ctx.config.clock() >= run.created_at + ctx.config.start_timeout:
            result, _ = _mark_terminal(
                ctx,
                run.run_id,
                state="failed",
                reason=f"start failed on try 1 ({detail}); start deadline elapsed",
                allowed_states=frozenset({"starting"}),
            )
            return result
        retry = _create_retry_attempt(ctx, run, slot.last_result_path, slot.input_path)
        if isinstance(retry, _PacingHold):
            result, _ = _mark_terminal(
                ctx,
                run.run_id,
                state="skipped",
                reason=retry.reason,
                allowed_states=frozenset({"starting"}),
            )
            return result
        if isinstance(retry, str):
            result, _ = _mark_terminal(
                ctx,
                run.run_id,
                state="failed",
                reason=f"start failed on try 1 ({detail}); {retry}",
                allowed_states=frozenset({"starting"}),
            )
            return result
        _emit(
            ctx,
            "job-start-retry",
            {
                "run_id": run.run_id,
                "job": run.job,
                "attempt_id": retry.attempt_id,
                "try_number": retry.try_number,
                "reason": detail,
            },
        )
        return (
            _AttemptSlot(
                retry.receipt,
                retry.attempt_id,
                retry.try_number,
                slot.last_result_path,
                slot.input_path,
            ),
            detail,
        )
    reason = (
        f"start failed twice: try 1: {first_detail}; try 2: {detail}"
        if first_detail is not None
        else f"start failed twice: {detail}"
    )
    result, _ = _mark_terminal(
        ctx,
        run.run_id,
        state="failed",
        reason=reason,
        allowed_states=frozenset({"starting"}),
    )
    return result


def _phase_start(ctx: _Context, run: JobRun) -> JobRun:
    initial = _ensure_initial_attempt(ctx, run)
    if isinstance(initial, JobRun):
        return initial
    slot, first_detail = initial
    deadline = run.created_at + ctx.config.start_timeout
    while True:
        with transaction(ctx.directory, initialize=False, read_only=True) as db:
            current = store.get_run(db, run.run_id)
        if not _is_fenced_owner(current, ctx.watcher) or current is None:
            return current or run
        if current.state != "starting":
            return current
        status_state, detail, progress = _advance_once(ctx, run, slot.receipt, deadline)
        if status_state in ("waiting", "retry_wait"):
            ctx.config.sleep(ctx.config.poll_seconds)
            continue
        if status_state == "held" and progress is not None:
            held_attempt = progress.attempt_id
            _safe_cleanup(
                ctx,
                held_attempt,
                accepted=False,
                exited=lambda path, aid=held_attempt: _startup_exited(ctx, aid, path),  # type: ignore[misc]
            )
            paused = (
                isinstance(progress.status, service_policy.StartDecision)
                and progress.status.decision == "paused"
            )
            result, _ = _mark_terminal(
                ctx,
                run.run_id,
                state="skipped" if paused and run.source != "manual" else "failed",
                reason=detail,
                allowed_states=frozenset({"starting"}),
            )
            return result
        if status_state == "ready" and progress is not None:
            return _mark_started(ctx, run.run_id, progress)
        outcome = _handle_try_failure(ctx, run, slot, detail, first_detail)
        if isinstance(outcome, JobRun):
            return outcome
        slot, first_detail = outcome


def _send_limit_warning(ctx: _Context, run: JobRun, attempt_id: str, session: str | None) -> bool:
    if session is None:
        return False
    body = (
        f"Job {run.job} (run {run.run_id}) has reached its {run.limit_minutes}-minute limit. "
        f"Finish now with slimemold job finish --result <file> (or --failed) within "
        f"{ctx.config.grace_seconds} seconds, or the run will be ended by force."
    )
    try:
        sent, _ = ctx.config.send_message(
            ctx.directory,
            attempt_id,
            session,
            ctx.config.call,
            key=f"job-limit-{run.run_id}",
            body=body,
            phase="job limit",
        )
        return sent
    except TRANSIENT_ERRORS:
        return False


def _cleanup_forced_limit(
    ctx: _Context,
    attempt_id: str,
    finish: tuple[str, str] | None,
    status: str,
) -> None:
    if finish is not None and status == "ended":
        with suppress(OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
            ctx.config.verify_exit(ctx.directory, finish[0])
        _safe_cleanup(
            ctx,
            attempt_id,
            accepted=False,
            exited=lambda _path, receipt=finish[0]: bool(  # type: ignore[misc]
                ctx.config.verify_exit(ctx.directory, receipt).exited
            ),
        )
        return
    _safe_cleanup(ctx, attempt_id, accepted=False, exited=lambda _path: True)


def _apply_force_outcome(
    ctx: _Context,
    current: JobRun,
    attempt_id: str,
    finish: tuple[str, str] | None,
    outcome: ForceOutcome,
) -> JobRun:
    allowed = frozenset({"finishing"}) if current.state == "finishing" else frozenset({"running"})
    if outcome.status == "refused":
        result, _ = _mark_terminal(
            ctx,
            current.run_id,
            state="failed",
            end_kind="refused",
            reason=f"exceeded {current.limit_minutes}-minute limit; force-end refused: {outcome.detail}",
            allowed_states=allowed,
            extra_event={"end_kind": "refused"},
        )
        return result
    if outcome.status in ("ended", "already_ended"):
        _cleanup_forced_limit(ctx, attempt_id, finish, outcome.status)
        end_kind = "forced"
        detail = f"exceeded {current.limit_minutes}-minute limit; {outcome.detail}"
    else:
        end_kind = outcome.status
        detail = (
            f"exceeded {current.limit_minutes}-minute limit; {outcome.status}: {outcome.detail}"
        )
    result, _ = _mark_terminal(
        ctx,
        current.run_id,
        state="forced",
        end_kind=end_kind,
        reason=detail,
        allowed_states=allowed,
        extra_event={"end_kind": end_kind},
    )
    return result


def _resolve_limit_outcome(
    ctx: _Context,
    current: JobRun,
    attempt_id: str,
    finish: tuple[str, str] | None,
    outcome: ForceOutcome,
) -> JobRun:
    if finish is not None:
        current = _materialize_result(ctx, current)
        return _finalize_finish_after_force(
            ctx,
            current,
            attempt_id,
            finish,
            outcome,
            allowed_states=frozenset({"running", "finishing"}),
        )
    if current.state == "finishing":
        current = _materialize_result(ctx, current)
    return _apply_force_outcome(ctx, current, attempt_id, finish, outcome)


def _enforce_limit(ctx: _Context, run: JobRun, attempt_id: str) -> JobRun:
    with store.job_transaction(ctx.directory, initialize=False, exclusive=True) as db:
        current = store.get_run(db, run.run_id)
        if not _is_fenced_owner(current, ctx.watcher) or current is None:
            return current or run
        if current.state != "running" or _finish_row(db, attempt_id) is not None:
            return current
    outcome = _force_end_attempt(ctx, attempt_id)
    with transaction(ctx.directory, initialize=False, read_only=True) as db:
        current = store.get_run(db, run.run_id)
        finish = _finish_row(db, attempt_id)
    if not _is_fenced_owner(current, ctx.watcher) or current is None:
        return current or run
    if current.state not in ("running", "finishing"):
        return current
    return _resolve_limit_outcome(ctx, current, attempt_id, finish, outcome)


def _handle_exited_worker(
    ctx: _Context, run: JobRun, attempt_id: str, launch: PinnedLaunch
) -> JobRun:
    with transaction(ctx.directory, initialize=False, read_only=True) as db:
        rechecked = store.get_run(db, run.run_id)
        finished = _finish_row(db, attempt_id) is not None
    if not _is_fenced_owner(rechecked, ctx.watcher) or rechecked is None:
        return rechecked or run
    if rechecked.state != "running" or finished:
        return rechecked

    def _exited(_path: Path, target: PinnedLaunch = launch) -> bool:
        return _pins_exited(ctx, target)

    _safe_cleanup(ctx, attempt_id, accepted=False, exited=_exited)
    result, _ = _mark_terminal(
        ctx,
        run.run_id,
        state="failed",
        reason="job session exited without filing a result",
        allowed_states=frozenset({"running"}),
    )
    return result


def _check_limit(ctx: _Context, run: JobRun, attempt_id: str, session: str | None) -> JobRun | None:
    started_at = run.started_at if run.started_at is not None else run.created_at
    now = ctx.config.clock()
    if now < started_at + run.limit_minutes * 60:
        return None
    if run.warned_at is not None:
        return (
            _enforce_limit(ctx, run, attempt_id)
            if now >= run.warned_at + ctx.config.grace_seconds
            else None
        )
    delivered = _send_limit_warning(ctx, run, attempt_id, session)
    warned_at = int(ctx.config.clock())
    with store.job_transaction(ctx.directory, initialize=False) as db:
        updated = store.update_run_fenced(
            db,
            run.run_id,
            watcher_pid=ctx.watcher[0],
            watcher_started_at=ctx.watcher[1],
            fields={"warned_at": warned_at},
            allowed_states={"running"},
        )
        current = store.get_run(db, run.run_id)
    if updated:
        _emit(
            ctx,
            "job-limit-warned",
            {
                "run_id": run.run_id,
                "job": run.job,
                "limit_minutes": run.limit_minutes,
                "delivered": delivered,
            },
        )
        return None
    return current


def _phase_watch(ctx: _Context, initial: JobRun) -> JobRun:
    run = initial
    while True:
        loaded, attempt_id, launch, session = _latest_attempt_state(ctx.directory, run.run_id)
        if not _is_fenced_owner(loaded, ctx.watcher) or loaded is None:
            return loaded or initial
        run = loaded
        if run.state != "running":
            return run
        run = _materialize_result(ctx, run)
        if attempt_id is None:
            result, _ = _mark_terminal(
                ctx,
                run.run_id,
                state="failed",
                reason="running job has no recorded attempt",
                allowed_states=frozenset({"running"}),
            )
            return result
        if launch is not None:
            table = _safe_processes(ctx.config)
            if table is not None and not any(
                Generation(pin.pid, pin.started_at).live(table) for pin in launch.processes
            ):
                return _handle_exited_worker(ctx, run, attempt_id, launch)
        if (next_run := _check_limit(ctx, run, attempt_id, session)) is not None:
            return next_run
        ctx.config.sleep(ctx.config.poll_seconds)


def _decode_finish_outcome(run: JobRun, report_json: str) -> str:
    if run.finish_outcome in ("succeeded", "failed"):
        return run.finish_outcome
    with suppress(ValueError, TypeError):
        data = json.loads(report_json)
        if isinstance(data, dict) and data.get("outcome") == "job_succeeded":
            return "succeeded"
    return "failed"


def _nudge_claude(ctx: _Context, attempt_id: str, finish_receipt: str, session: str) -> bool:
    try:
        sent, _ = ctx.config.send_message(
            ctx.directory,
            attempt_id,
            session,
            ctx.config.call,
            key=f"job-close-{finish_receipt}",
            body=attempt_close_nudge.NUDGE_BODY,
            phase="close nudge",
            settled=True,
            harnesses=attempt_close_nudge.SUPPORTED_HARNESSES,
            sender=attempt_close_nudge.SENDER,
        )
        return sent
    except TRANSIENT_ERRORS:
        return False


def _finalize_exited_finish(  # noqa: PLR0913
    ctx: _Context,
    current: JobRun,
    attempt_id: str,
    finish_receipt: str,
    report_json: str,
    *,
    allowed_states: frozenset[str] = frozenset({"finishing"}),
) -> JobRun:
    outcome = _decode_finish_outcome(current, report_json)
    _check_exit(ctx, finish_receipt)
    _safe_cleanup(
        ctx,
        attempt_id,
        accepted=outcome == "succeeded",
        exited=lambda _path: bool(ctx.config.verify_exit(ctx.directory, finish_receipt).exited),
    )
    reason = None if outcome == "succeeded" else "job session reported failure"
    result, _ = _mark_terminal(
        ctx,
        current.run_id,
        state=outcome,
        end_kind=None,
        reason=reason,
        allowed_states=allowed_states,
    )
    return result


def _check_exit(ctx: _Context, finish_receipt: str) -> ExitCheck | None:
    with suppress(OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
        return ctx.config.verify_exit(ctx.directory, finish_receipt)
    return None


def _finalize_forced_finish(  # noqa: PLR0913
    ctx: _Context,
    current: JobRun,
    attempt_id: str,
    finish_receipt: str,
    report_json: str,
    *,
    allowed_states: frozenset[str] = frozenset({"finishing"}),
) -> JobRun:
    outcome = _decode_finish_outcome(current, report_json)
    _check_exit(ctx, finish_receipt)
    _safe_cleanup(
        ctx,
        attempt_id,
        accepted=outcome == "succeeded",
        exited=lambda _path: bool(ctx.config.verify_exit(ctx.directory, finish_receipt).exited),
    )
    reason = (
        "result stood; processes were ended by force after failing to exit"
        if outcome == "succeeded"
        else "job session reported failure; processes were ended by force after failing to exit"
    )
    result, _ = _mark_terminal(
        ctx,
        current.run_id,
        state=outcome,
        end_kind="forced_close",
        reason=reason,
        allowed_states=allowed_states,
        extra_event={"forced_close": True, "end_kind": "forced_close"},
    )
    return result


def _finalize_leftover_finish(
    ctx: _Context,
    current: JobRun,
    report_json: str,
    force_outcome: ForceOutcome,
    *,
    allowed_states: frozenset[str],
) -> JobRun:
    outcome = _decode_finish_outcome(current, report_json)
    prefix = "result stood" if outcome == "succeeded" else "job session reported failure"
    labels = {
        "refused": "force-end refused",
        "still_running": "processes still running after forced close",
        "not_observed": "process exit not observed after forced close",
    }
    label = labels[force_outcome.status]
    result, _ = _mark_terminal(
        ctx,
        current.run_id,
        state=outcome,
        end_kind=force_outcome.status,
        reason=f"{prefix}; {label}: {force_outcome.detail}",
        allowed_states=allowed_states,
        extra_event={"end_kind": force_outcome.status},
    )
    return result


def _finalize_finish_after_force(  # noqa: PLR0913
    ctx: _Context,
    current: JobRun,
    attempt_id: str,
    finish: tuple[str, str],
    force_outcome: ForceOutcome,
    *,
    allowed_states: frozenset[str],
) -> JobRun:
    finish_receipt, report_json = finish
    if force_outcome.status == "already_ended":
        return _finalize_exited_finish(
            ctx, current, attempt_id, finish_receipt, report_json, allowed_states=allowed_states
        )
    if force_outcome.status == "ended":
        return _finalize_forced_finish(
            ctx, current, attempt_id, finish_receipt, report_json, allowed_states=allowed_states
        )
    return _finalize_leftover_finish(
        ctx, current, report_json, force_outcome, allowed_states=allowed_states
    )


def _force_close_finishing(
    ctx: _Context,
    current: JobRun,
    attempt_id: str,
    finish_receipt: str,
    report_json: str,
) -> JobRun:
    exit_check = _check_exit(ctx, finish_receipt)
    if exit_check is not None and exit_check.exited:
        return _finalize_exited_finish(ctx, current, attempt_id, finish_receipt, report_json)
    force_outcome = _force_end_attempt(ctx, attempt_id)
    return _finalize_finish_after_force(
        ctx,
        current,
        attempt_id,
        (finish_receipt, report_json),
        force_outcome,
        allowed_states=frozenset({"finishing"}),
    )


def _phase_finishing(ctx: _Context, initial: JobRun) -> JobRun:
    run = _materialize_result(ctx, initial)
    with transaction(ctx.directory, initialize=False, read_only=True) as db:
        attempts = store.attempts_for_run(db, run.run_id)
        attempt_id = attempts[-1].attempt_id if attempts else None
        finish = _finish_row(db, attempt_id) if attempt_id is not None else None
        harness = _harness_for_attempt(db, attempt_id) if attempt_id is not None else None
        session = _session_for_attempt(db, attempt_id) if attempt_id is not None else None
    if attempt_id is None or finish is None:
        result, _ = _mark_terminal(
            ctx,
            run.run_id,
            state="failed",
            reason="finishing run has no finish receipt",
            allowed_states=frozenset({"finishing"}),
        )
        return result

    finish_receipt, report_json = finish
    finishing_start = ctx.config.clock()
    limit_deadline = (
        run.started_at if run.started_at is not None else run.created_at
    ) + run.limit_minutes * 60
    limit_force_at = (
        run.warned_at + ctx.config.grace_seconds
        if run.warned_at is not None
        else max(limit_deadline, finishing_start) + ctx.config.grace_seconds
    )
    deadline = min(finishing_start + ctx.config.close_wait_seconds, limit_force_at)
    nudged = False

    while True:
        with transaction(ctx.directory, initialize=False, read_only=True) as db:
            current = store.get_run(db, run.run_id)
        if not _is_fenced_owner(current, ctx.watcher) or current is None:
            return current or run
        if current.state != "finishing":
            return current
        current = _materialize_result(ctx, current)

        exit_check = _check_exit(ctx, finish_receipt)
        if exit_check is not None and exit_check.exited:
            return _finalize_exited_finish(ctx, current, attempt_id, finish_receipt, report_json)

        now = ctx.config.clock()
        if now >= deadline:
            return _force_close_finishing(ctx, current, attempt_id, finish_receipt, report_json)

        if (
            harness == "claude"
            and not nudged
            and session is not None
            and now >= finishing_start + ctx.config.claude_nudge_after
        ):
            nudged = _nudge_claude(ctx, attempt_id, finish_receipt, session)

        ctx.config.sleep(ctx.config.poll_seconds)


def _execute(ctx: _Context, run: JobRun) -> JobRun:
    current = run
    while current.state in store.ACTIVE_STATES:
        if not _is_fenced_owner(current, ctx.watcher):
            return current
        if current.state == "starting":
            current = _phase_start(ctx, current)
        elif current.state == "running":
            current = _phase_watch(ctx, current)
        elif current.state == "finishing":
            current = _phase_finishing(ctx, current)
    return current


def _live_prior_block(
    db: sqlite3.Connection,
    config: RunnerConfig,
    job_name: str,
    snapshot: store.ProcSnapshot | None,
    *,
    item_id: str | None,
) -> str | None:
    table = snapshot.table if snapshot is not None else _safe_processes(config)
    if table is None:
        return store.UNVERIFIED_PRIOR_REASON
    live = (
        store.live_prior_attempt_for_item(db, job_name, item_id, table)
        if item_id is not None
        else store.live_prior_attempt(db, job_name, table)
    )
    if live is not None:
        return store.live_prior_reason(*live)
    return None


def _check_prior_start_block(
    db: sqlite3.Connection,
    job_name: str,
    config: RunnerConfig,
    *,
    item_key: str = "",
    snapshot: store.ProcSnapshot | None = None,
) -> str | None:
    if item_key:
        if not store.run_carries_item(db, job_name, item_key):
            return None
        return _live_prior_block(db, config, job_name, snapshot, item_id=item_key)
    if not store.has_prior_attempts(db, job_name):
        return None
    return _live_prior_block(db, config, job_name, snapshot, item_id=None)


def _busy_error(  # noqa: PLR0911
    db: sqlite3.Connection,
    job: JobDefinition,
    item_key: str,
    *,
    snapshot: store.ProcSnapshot | None = None,
) -> str | None:
    if job.trigger is not None and job.trigger.at_once is not None:
        if item_key:
            if store.item_in_active_run(db, job.name, item_key):
                return f"item {item_key!r} of job {job.name!r} already has an active run"
            if store.handed_over_items(db, job.name, [item_key]):
                return f"item {item_key!r} of job {job.name!r} has already been handed over"
            if snapshot is not None and store.prior_attempt_newer_than(
                db, job.name, item_key, snapshot.taken_at
            ):
                return (
                    f"item {item_key!r} of job {job.name!r} has a prior attempt newer than "
                    "this command's process snapshot"
                )
        if len(store.active_runs_for_job(db, job.name, include_result_text=False)) >= (
            job.trigger.at_once
        ):
            return f"job {job.name!r} already has {job.trigger.at_once} active runs (at_once)"
        return None
    if store.active_run(db, job.name, include_result_text=False) is not None:
        return f"job {job.name!r} already has an active run"
    return None


def _record_skipped_start(  # noqa: PLR0913
    db: sqlite3.Connection,
    *,
    job: JobDefinition,
    source: str,
    slot_minute: int | None,
    now: int,
    reason: str,
    run_id: str,
    item_key: str = "",
) -> JobRun:
    return store.create_run(
        db,
        job=job.name,
        source=source,
        slot_minute=slot_minute,
        state="skipped",
        reason=reason,
        limit_minutes=job.limit_minutes,
        created_at=now,
        ended_at=now,
        run_id=run_id,
        item_key=item_key,
    )


def _emit_skipped_run(ctx: _Context, skipped: JobRun) -> JobRun:
    _emit(
        ctx,
        "job-finished",
        {
            "run_id": skipped.run_id,
            "job": skipped.job,
            "state": skipped.state,
            "reason": skipped.reason,
            "result_path": skipped.result_path,
        },
    )
    return skipped


def _preflight_prior_block(  # noqa: PLR0913
    base_dir: Path,
    job: JobDefinition,
    *,
    source: str,
    slot_minute: int | None,
    now: int,
    run_id: str,
    config: RunnerConfig,
    item_key: str = "",
    snapshot: store.ProcSnapshot | None = None,
) -> tuple[JobRun | None, store.ProcSnapshot | None]:
    with transaction(base_dir, initialize=False, read_only=True) as db:
        if (busy := _busy_error(db, job, item_key, snapshot=snapshot)) is not None:
            raise store.JobBusyError(busy)
        has_prior = store.has_prior_attempts(db, job.name)
    if not has_prior:
        return None, None
    taken_at = config.clock()
    snapshot = store.ProcSnapshot(_safe_processes(config), taken_at)
    with transaction(base_dir, initialize=False, read_only=True) as db:
        if (busy := _busy_error(db, job, item_key, snapshot=snapshot)) is not None:
            raise store.JobBusyError(busy)
        skip_reason = _check_prior_start_block(
            db, job.name, config, item_key=item_key, snapshot=snapshot
        )
    if skip_reason is None:
        return None, snapshot
    with store.job_transaction(base_dir, initialize=True) as db:
        if (busy := _busy_error(db, job, item_key)) is not None:
            raise store.JobBusyError(busy)
        return (
            _record_skipped_start(
                db,
                job=job,
                source=source,
                slot_minute=slot_minute,
                now=now,
                reason=skip_reason,
                run_id=run_id,
                item_key=item_key,
            ),
            snapshot,
        )


def _create_or_skip_run(  # noqa: PLR0913
    base_dir: Path,
    job: JobDefinition,
    *,
    source: str,
    slot_minute: int | None,
    now: int,
    run_id: str,
    input_ids: Sequence[str] | None,
    input_path: str | None,
    watcher: tuple[int, int],
    choose: Callable[[str | None], Choice],
    config: RunnerConfig,
    snapshot: store.ProcSnapshot | None = None,
    item_key: str = "",
    project: str | None = None,
) -> tuple[JobRun, store.CreatedAttempt | None]:
    with store.job_transaction(base_dir, initialize=True) as db:
        if (busy := _busy_error(db, job, item_key, snapshot=snapshot)) is not None:
            raise store.JobBusyError(busy)
        if (
            skip_reason := _check_prior_start_block(
                db, job.name, config, item_key=item_key, snapshot=snapshot
            )
        ) is not None:
            return (
                _record_skipped_start(
                    db,
                    job=job,
                    source=source,
                    slot_minute=slot_minute,
                    now=now,
                    reason=skip_reason,
                    run_id=run_id,
                    item_key=item_key,
                ),
                None,
            )
        last_result = None if item_key else store.latest_result_path(db, job.name)
        run = store.create_run(
            db,
            job=job.name,
            source=source,
            limit_minutes=job.limit_minutes,
            created_at=now,
            slot_minute=slot_minute,
            input_ids=input_ids,
            input_path=input_path,
            run_id=run_id,
            item_key=item_key,
            project=project,
        )
        store.claim_watcher(db, run.run_id, watcher[0], watcher[1], expected=(None, None))
        created = store.insert_job_attempt(
            db,
            run_id=run.run_id,
            job=job.name,
            project=project or job.project,
            level=job.level,
            priority=job.priority,
            brief=job.brief,
            try_number=1,
            choose=choose,
            last_result_path=last_result,
            input_path=run.input_path,
            now=now,
        )
        claimed = store.get_run(db, run.run_id)
        if claimed is None:
            raise ValueError(f"failed to load created run {run.run_id}")
        return claimed, created


def run_job(  # noqa: PLR0913
    directory: Path,
    job: JobDefinition,
    env: Mapping[str, str],
    *,
    source: str = "manual",
    slot_minute: int | None = None,
    input_ids: Sequence[str] | None = None,
    input_items: Sequence[Mapping[str, object]] | None = None,
    item: Mapping[str, object] | None = None,
    config: RunnerConfig = RunnerConfig(),
) -> JobRun:
    base_dir = directory.absolute()
    now = config.clock()
    identity = _watcher_identity(config)
    if identity is None:
        raise ValueError("cannot observe watcher process")
    item_key = ""
    item_project: str | None = None
    if item is not None:
        if job.trigger is None or job.trigger.at_once is None:
            raise ValueError("item runs require a trigger job configured with at_once")
        item_key = str(item["id"])
        item_project, item_error = items.item_project(item)
        if item_error is not None:
            raise ValueError(item_error)
        input_ids = [item_key]
        input_items = [item]
    watcher, watcher_table = identity
    config_home = _config_home(config.config_home, env)
    config_dir = config.config_dir or (config_home / "slimemold")
    ctx = _Context(base_dir, env, config_home, config_dir, config, watcher, job)
    run_id = uuid.uuid4().hex
    db_exists = (base_dir / dispatch.NAME).exists(follow_symlinks=False)
    snapshot: store.ProcSnapshot = store.ProcSnapshot(watcher_table, now)
    if db_exists:
        skipped, preflight_snapshot = _preflight_prior_block(
            base_dir,
            job,
            source=source,
            slot_minute=slot_minute,
            now=int(now),
            run_id=run_id,
            config=config,
            item_key=item_key,
            snapshot=snapshot,
        )
        if skipped is not None:
            return _emit_skipped_run(ctx, skipped)
        if preflight_snapshot is not None:
            snapshot = preflight_snapshot
    choose = _make_selector(
        base_dir, config_home, job, now, env=env, config=config, project=item_project
    )
    initial_choice = None if db_exists else choose(None)

    def _choose(previous: str | None) -> Choice:
        return (
            initial_choice if initial_choice is not None and previous is None else choose(previous)
        )

    written_input: Path | None = None
    try:
        if input_items is not None:
            written_input = store.write_input_file(base_dir, job.name, run_id, input_items)
        claimed, created = _create_or_skip_run(
            base_dir,
            job,
            source=source,
            slot_minute=slot_minute,
            now=int(now),
            run_id=run_id,
            input_ids=input_ids,
            input_path=str(written_input) if written_input is not None else None,
            watcher=watcher,
            choose=_choose,
            config=config,
            snapshot=snapshot,
            item_key=item_key,
            project=item_project,
        )
    except BaseException:
        if written_input is not None:
            written_input.unlink(missing_ok=True)
        raise

    if created is None:
        if written_input is not None:
            written_input.unlink(missing_ok=True)
        return _emit_skipped_run(ctx, claimed)
    _emit(
        ctx,
        "job-started",
        {
            "run_id": claimed.run_id,
            "job": claimed.job,
            "source": claimed.source,
            "attempt_id": created.attempt_id,
            "try_number": 1,
        },
    )
    return _execute(ctx, claimed)


@dataclass(frozen=True)
class ResumeResult:
    run: JobRun | None
    error: str | None = None


def _read_claim_processes(config: RunnerConfig) -> tuple[Mapping[int, Process] | None, str | None]:
    try:
        table = config.claim_processes()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return None, format_process_list_error(exc)
    if config.own_pid() not in table:
        return None, "could not read the process list: incomplete process snapshot"
    return table, None


def _record_watcher_claim_error(
    base_dir: Path, run_id: str, reason: str, *, now: int, record_on_run: bool
) -> None:
    job_name: str | None = None
    with suppress(OSError, sqlite3.Error), store.job_transaction(base_dir, initialize=False) as db:
        run = store.get_run(db, run_id)
        if run is None or run.state not in store.ACTIVE_STATES:
            return
        job_name = run.job
        if record_on_run and run.watcher_pid is None and run.watcher_started_at is None:
            store.note_unclaimed_watcher_reason(db, run_id, reason)
    if job_name is not None:
        alerts.record_history_event(
            base_dir,
            "job-recover",
            {"run_id": run_id, "job": job_name, "status": "error", "reason": reason, "at": now},
            at=now,
        )


def _watcher_alive_for_claim(
    run: JobRun,
    watcher: tuple[int, int],
    table: Mapping[int, Process],
    config: RunnerConfig,
) -> tuple[bool, str | None]:
    if run.watcher_pid is None or run.watcher_started_at is None:
        return False, None
    if (run.watcher_pid, run.watcher_started_at) == watcher:
        return False, None
    if Generation(run.watcher_pid, run.watcher_started_at).live(table):
        return True, None
    fresh, err = _read_claim_processes(config)
    if fresh is None:
        return True, err
    return Generation(run.watcher_pid, run.watcher_started_at).live(fresh), None


def _claim_active_run(
    base_dir: Path,
    run: JobRun,
    table: Mapping[int, Process],
    config: RunnerConfig,
) -> tuple[tuple[JobRun, tuple[int, int]] | None, str | None]:
    own_pid = config.own_pid()
    watcher = (own_pid, int(table[own_pid].start.timestamp()))
    current_watcher = (run.watcher_pid, run.watcher_started_at)
    alive, fresh_error = _watcher_alive_for_claim(run, watcher, table, config)
    if alive:
        if fresh_error is not None:
            now_int = int(config.clock())
            alerts.record_history_event(
                base_dir,
                "job-recover",
                {
                    "run_id": run.run_id,
                    "job": run.job,
                    "status": "error",
                    "reason": fresh_error,
                    "at": now_int,
                },
                at=now_int,
            )
        return None, fresh_error
    with store.job_transaction(base_dir, initialize=False) as db:
        if not store.claim_watcher(
            db, run.run_id, watcher[0], watcher[1], expected=current_watcher
        ):
            return None, None
        claimed = store.get_run(db, run.run_id)
    return ((claimed, watcher), None) if claimed is not None else (None, None)


def _try_claim_watcher(
    base_dir: Path, run_id: str, config: RunnerConfig
) -> tuple[tuple[JobRun, tuple[int, int]] | None, str | None]:
    if not (base_dir / dispatch.NAME).exists(follow_symlinks=False):
        return None, None
    with store.job_transaction(base_dir, initialize=False, read_only=True) as db:
        run = store.get_run(db, run_id)
    if run is None or run.state not in store.ACTIVE_STATES:
        return None, None
    table, err = _read_claim_processes(config)
    if table is None:
        reason = err or "could not read the process list: incomplete process snapshot"
        _record_watcher_claim_error(
            base_dir, run_id, reason, now=int(config.clock()), record_on_run=True
        )
        return None, reason
    return _claim_active_run(base_dir, run, table, config)


def resume_run_with_status(
    directory: Path,
    run_id: str,
    env: Mapping[str, str],
    *,
    job: JobDefinition | None = None,
    config: RunnerConfig = RunnerConfig(),
) -> ResumeResult:
    base_dir = directory.absolute()
    claimed, err = _try_claim_watcher(base_dir, run_id, config)
    if claimed is None:
        return ResumeResult(None, err)
    run, watcher = claimed
    config_home = _config_home(config.config_home, env)
    config_dir = config.config_dir or (config_home / "slimemold")
    ctx = _Context(base_dir, env, config_home, config_dir, config, watcher, job)
    return ResumeResult(_execute(ctx, run))


def resume_run(
    directory: Path,
    run_id: str,
    env: Mapping[str, str],
    *,
    job: JobDefinition | None = None,
    config: RunnerConfig = RunnerConfig(),
) -> JobRun | None:
    return resume_run_with_status(directory, run_id, env, job=job, config=config).run
