import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Literal

from slimemold.config import clock_service
from slimemold.config.service_policy import StartDecision
from slimemold.fleet_cycle.restart_health import RestartEvidence, diagnose
from slimemold.runtime import start_record
from slimemold.runtime._build import Build
from slimemold.runtime.launch_records import check_directory
from slimemold.runtime.store import Entry, Record
from slimemold.scheduler.supervisor_state import (
    JobFailure,
    JobSnapshot,
    StartupError,
    SupervisorState,
    job_snapshot_to_dict,
    startup_error_to_dict,
)
from slimemold.sessions.permanent_start import effective_deadline

SCHEMA = 1
DAY = 24 * 60 * 60
INTERVAL = 300
MAX_RUN = 30 * 60
JOBS = ("clock-tick", "clock-nudge")
SUPERVISOR_JOBS = {"clock-tick": "tick", "clock-nudge": "nudge"}
SUPERVISOR_MATCH_WINDOW = 5
LAST_EXIT = re.compile(r"^\s*last exit code = (-?\d+)\s*$", re.MULTILINE)
STATE = re.compile(r"^\s*state = (.+?)\s*$", re.MULTILINE)
IDLE = "not running"
RUNNING = "running"


@dataclass
class Run:
    started_at: int
    finished_at: int | None = None
    exit: int | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def message(self) -> str:
        return self.errors[0] if self.errors else f"exit {self.exit}"


def reported_error(body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    if isinstance(body.get("error"), str):
        return str(body["error"])
    if body.get("status") == "error" and isinstance(body.get("reason"), str):
        return str(body["reason"])
    return None


def service_runs(records: Sequence[Record], job: str) -> list[Run]:
    runs: dict[str, Run] = {}
    for entry in (r.entry for r in records):
        if entry.kind == "run-start":
            if entry.body.get("job") == job and entry.body.get("service") is True:
                runs[entry.run_id] = Run(entry.at)
        elif (run := runs.get(entry.run_id)) is not None:
            absorb(run, entry)
    return sorted(runs.values(), key=lambda run: run.started_at)


def absorb(run: Run, entry: Entry) -> None:
    error = reported_error(entry.body)
    if error is not None:
        run.errors.append(error)
    code = entry.body.get("exit")
    if entry.kind == "run-finish" and isinstance(code, int):
        run.finished_at = entry.at
        run.exit = code


@dataclass(frozen=True)
class PauseHold:
    at: int
    job: str
    decision: Literal["paused", "unavailable"]
    reason: str | None


def observed_pause(entry: Entry, now: int) -> PauseHold | None:
    name = entry.body.get("event")
    if (
        entry.kind != "event"
        or name not in ("tick", "nudge")
        or entry.body.get("status") != "paused"
        or entry.body.get("apply") is not True
        or entry.at > now
    ):
        return None
    reason = entry.body.get("reason")
    return PauseHold(
        entry.at,
        f"clock-{name}",
        "paused" if entry.body.get("decision") == "paused" else "unavailable",
        reason if isinstance(reason, str) else None,
    )


def unobserved(observed: Sequence[int], now: int, interval_secs: int = INTERVAL) -> list[int]:
    edge = now - DAY
    earlier = [edge] if any(at < edge for at in observed) else []
    recent = [at for at in observed if edge <= at <= now]
    return [
        due
        for begin, end in pairwise([*earlier, *recent, now])
        for due in range(begin + interval_secs, end - interval_secs + 1, interval_secs)
    ]


def unfinished(job: str, runs: Sequence[Run], now: int) -> list[str]:
    return [
        f"{job}: run started at {run.started_at}: no finish observed"
        for index, run in enumerate(runs)
        if run.exit is None and (index < len(runs) - 1 or now - run.started_at > MAX_RUN)
    ]


def last_success(runs: Sequence[Run]) -> int | None:
    return max(
        (run.finished_at for run in runs if run.exit == 0 and run.finished_at is not None),
        default=None,
    )


def verdict(
    runs: Sequence[Run],
    now: int,
    launchd_exit: int | None,
    interval_secs: int = INTERVAL,
) -> str | None:
    if not runs:
        return "no run recorded"
    success = last_success(runs)
    if success is None:
        return "no successful run recorded"
    if now - success > 2 * interval_secs:
        return f"no successful run for {now - success} seconds"
    if launchd_exit not in (None, 0):
        return f"launchd reports exit {launchd_exit}"
    return None


@dataclass(frozen=True)
class _SupervisorJobFailure:
    started_at: int | None
    finished_at: int
    exit_code: int | None
    status: str | None
    message: str


def _format_supervisor_failure_message(status: str | None, exit_code: int | None) -> str:
    if status == "start_failed" and exit_code is None:
        return "supervisor reports start_failed"
    if status not in (None, "failed", "ok"):
        if exit_code is not None:
            return f"supervisor reports {status} (exit {exit_code})"
        return f"supervisor reports {status}"
    return f"supervisor reports exit {exit_code}"


def _supervisor_job_failure(snapshot: JobSnapshot | None) -> _SupervisorJobFailure | None:
    if snapshot is None or snapshot.last_finished_at is None or snapshot.last_status == "cancelled":
        return None
    started_at = (
        snapshot.last_started_at
        if not snapshot.running
        and snapshot.last_started_at is not None
        and snapshot.last_started_at <= snapshot.last_finished_at
        else None
    )
    if snapshot.last_exit not in (None, 0):
        exit_code = snapshot.last_exit
        return _SupervisorJobFailure(
            started_at=started_at,
            finished_at=snapshot.last_finished_at,
            exit_code=exit_code,
            status=snapshot.last_status,
            message=_format_supervisor_failure_message(snapshot.last_status, exit_code),
        )
    if snapshot.last_status in ("timeout", "drain_killed"):
        return _SupervisorJobFailure(
            started_at=started_at,
            finished_at=snapshot.last_finished_at,
            exit_code=1,
            status=snapshot.last_status,
            message=_format_supervisor_failure_message(snapshot.last_status, 1),
        )
    if snapshot.last_status == "start_failed":
        return _SupervisorJobFailure(
            started_at=started_at,
            finished_at=snapshot.last_finished_at,
            exit_code=None,
            status=snapshot.last_status,
            message=_format_supervisor_failure_message(snapshot.last_status, None),
        )
    return None


def _from_job_failure(failure: JobFailure) -> _SupervisorJobFailure:
    return _SupervisorJobFailure(
        started_at=failure.started_at,
        finished_at=failure.finished_at,
        exit_code=failure.exit,
        status=failure.status,
        message=_format_supervisor_failure_message(failure.status, failure.exit),
    )


def _exit_matches(run: Run, failure: _SupervisorJobFailure) -> bool:
    if run.exit is None or run.exit == 0:
        return False
    if failure.exit_code is None:
        return True
    if failure.status in ("timeout", "drain_killed") or failure.exit_code < 0:
        return True
    return run.exit == failure.exit_code


def _is_supervisor_failure_recorded(failure: _SupervisorJobFailure, failed: Sequence[Run]) -> bool:
    for run in failed:
        if not _exit_matches(run, failure):
            continue
        if failure.started_at is not None:
            if abs(run.started_at - failure.started_at) <= SUPERVISOR_MATCH_WINDOW:
                return True
            if (
                run.finished_at is not None
                and abs(run.finished_at - failure.finished_at) <= SUPERVISOR_MATCH_WINDOW
                and failure.started_at - SUPERVISOR_MATCH_WINDOW
                <= run.started_at
                <= failure.finished_at + SUPERVISOR_MATCH_WINDOW
            ):
                return True
        elif (
            run.finished_at is not None
            and abs(run.finished_at - failure.finished_at) <= SUPERVISOR_MATCH_WINDOW
        ):
            return True
    return False


@dataclass(frozen=True)
class _JobContext:
    launchd_exit: int | None = None
    supervisor_snapshot: JobSnapshot | None = None
    supervisor_failures: Sequence[JobFailure] = ()
    startup_error_reason: str | None = None
    interval_secs: int = INTERVAL


def job_health(
    job: str,
    runs: Sequence[Run],
    pauses: Sequence[int],
    now: int,
    context: _JobContext = _JobContext(),
) -> dict[str, object]:
    failed = sorted(
        (run for run in runs if run.exit not in (None, 0) and run.finished_at is not None),
        key=lambda run: run.finished_at or 0,
    )
    success = last_success(runs)
    sup_failure = _supervisor_job_failure(context.supervisor_snapshot)
    recent_sup_failure = (
        sup_failure if sup_failure is not None and sup_failure.finished_at >= now - DAY else None
    )

    candidate_failures = [
        _from_job_failure(item)
        for item in context.supervisor_failures
        if item.finished_at >= now - DAY
    ]
    if recent_sup_failure is not None and not any(
        item.finished_at == recent_sup_failure.finished_at
        and (
            recent_sup_failure.started_at is None
            or item.started_at == recent_sup_failure.started_at
        )
        for item in candidate_failures
    ):
        candidate_failures.append(recent_sup_failure)

    failed_runs: list[dict[str, int]] = [
        {"started_at": run.started_at, "exit": run.exit}
        for run in failed
        if run.exit is not None and (run.finished_at or 0) >= now - DAY
    ]
    unrecorded_failures = [
        failure
        for failure in candidate_failures
        if not _is_supervisor_failure_recorded(failure, failed)
    ]
    for failure in unrecorded_failures:
        if failure.exit_code is not None and failure.started_at is not None:
            failed_runs.append({"started_at": failure.started_at, "exit": failure.exit_code})
    failed_runs.sort(key=lambda item: item["started_at"])

    last_error: dict[str, object] | None = (
        {"at": failed[-1].finished_at, "message": failed[-1].message} if failed else None
    )
    if unrecorded_failures:
        newest_unrecorded = max(unrecorded_failures, key=lambda item: item.finished_at)
        if last_error is None or newest_unrecorded.finished_at >= (failed[-1].finished_at or 0):
            last_error = {
                "at": newest_unrecorded.finished_at,
                "message": newest_unrecorded.message,
            }

    reason = context.startup_error_reason
    if reason is None:
        reason = verdict(runs, now, context.launchd_exit, interval_secs=context.interval_secs)
        if recent_sup_failure is not None and (
            (reason is None and recent_sup_failure.finished_at >= (success or 0))
            or reason in ("no run recorded", "no successful run recorded")
        ):
            reason = recent_sup_failure.message

    return {
        "name": job,
        "expected_interval_secs": context.interval_secs,
        "last_run_at": runs[-1].started_at if runs else None,
        "last_success_at": success,
        "last_error": last_error,
        "launchd_last_exit": context.launchd_exit,
        "failed_runs": failed_runs,
        "missed_slots": [],
        "unobserved_slots": unobserved(
            sorted([*(run.started_at for run in runs), *pauses]),
            now,
            interval_secs=context.interval_secs,
        ),
        "healthy": reason is None,
        "reason": reason,
    }


@dataclass(frozen=True)
class Launchd:
    exit: int | None
    state: str | None = IDLE
    warning: str | None = None
    supervised: bool = False
    unloaded: bool = False
    conflict: bool = False


def _supervised_launchd_state(label: str, result: subprocess.CompletedProcess[str]) -> Launchd:
    found = LAST_EXIT.search(result.stdout)
    state = STATE.search(result.stdout)
    state_str = state.group(1) if state else None
    exit_code = int(found.group(1)) if found is not None else None
    if state_str is None and exit_code is None:
        return Launchd(
            None,
            state=None,
            warning=f"launchd evidence unavailable: no state for {label}",
            supervised=True,
        )
    return Launchd(exit_code, state_str, supervised=True)


def _legacy_launchd_state(label: str, result: subprocess.CompletedProcess[str]) -> Launchd:
    found = LAST_EXIT.search(result.stdout)
    state = STATE.search(result.stdout)
    if found is None:
        return Launchd(None, warning=f"launchd evidence unavailable: no last exit code for {label}")
    return Launchd(int(found.group(1)), state.group(1) if state else None)


def launchd_state(label: str, uid: int, *, supervised: bool = False) -> Launchd:
    lookup = clock_service.query_launchd_label(
        label,
        uid,
        timeout_secs=clock_service.LAUNCHCTL_TIMEOUT_SECS,
        runner=lambda argv: subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=clock_service.LAUNCHCTL_TIMEOUT_SECS,
            check=False,
        ),
    )
    fallback_state = None if supervised else IDLE
    if lookup.conflict:
        return Launchd(
            None,
            state=fallback_state,
            warning=f"launchd conflict: {label} is loaded in both {lookup.conflict_domains()}",
            supervised=supervised,
            conflict=True,
        )
    if lookup.errors:
        return Launchd(
            None,
            state=fallback_state,
            warning=f"launchd evidence unavailable: {lookup.error_summary()} for {label}",
            supervised=supervised,
        )
    if not lookup.found:
        return (
            Launchd(None, state=None, supervised=True, unloaded=True)
            if supervised
            else Launchd(
                None, warning=f"launchd evidence unavailable: no last exit code for {label}"
            )
        )
    result = lookup.found[0].result
    if result is None:
        return Launchd(
            None,
            state=fallback_state,
            warning=f"launchd evidence unavailable: no state for {label}",
            supervised=supervised,
        )
    return (
        _supervised_launchd_state(label, result)
        if supervised
        else _legacy_launchd_state(label, result)
    )


def _supervised_launchd_warning(
    launchd: Launchd, start_decision: StartDecision | None = None
) -> str | None:
    if launchd.warning is not None:
        return launchd.warning
    paused = start_decision is not None and start_decision.decision == "paused"
    if launchd.unloaded:
        return None if paused else "supervisor LaunchAgent is not loaded"
    if launchd.exit not in (None, 0):
        if launchd.state == RUNNING:
            return f"supervisor LaunchAgent last exited {launchd.exit} (state: {RUNNING})"
        return (
            f"supervisor LaunchAgent is not running "
            f"(state: {launchd.state or 'unknown'}, last exit: {launchd.exit})"
        )
    if launchd.state == RUNNING or paused:
        return None
    detail = f"state: {launchd.state or 'unknown'}"
    if launchd.exit is not None:
        detail = f"{detail}, last exit: {launchd.exit}"
    return f"supervisor LaunchAgent is not running ({detail})"


def _active_startup_error(
    supervisor: SupervisorState | None, launchd: Launchd
) -> StartupError | None:
    if supervisor is None or supervisor.startup_error is None:
        return None
    err = supervisor.startup_error
    if err.at >= supervisor.started_at or supervisor.pid == 0 or launchd.state != RUNNING:
        return err
    return None


def _supervisor_section(supervisor: SupervisorState | None, launchd: Launchd) -> dict[str, object]:
    if supervisor is None:
        return {
            "pid": None,
            "started_at": None,
            "updated_at": None,
            "launchd_state": launchd.state,
            "launchd_last_exit": launchd.exit,
            "startup_error": None,
            "config_error": None,
            "conflict_error": None,
            "held_lanes": [],
            "jobs": {},
        }
    return {
        "pid": supervisor.pid,
        "started_at": supervisor.started_at,
        "updated_at": supervisor.updated_at,
        "launchd_state": launchd.state,
        "launchd_last_exit": launchd.exit,
        "startup_error": (
            startup_error_to_dict(supervisor.startup_error)
            if supervisor.startup_error is not None
            else None
        ),
        "config_error": (
            startup_error_to_dict(supervisor.config_error)
            if supervisor.config_error is not None
            else None
        ),
        "conflict_error": (
            startup_error_to_dict(supervisor.conflict_error)
            if supervisor.conflict_error is not None
            else None
        ),
        "held_lanes": list(supervisor.held_lanes),
        "jobs": {name: job_snapshot_to_dict(snap) for name, snap in supervisor.jobs.items()},
    }


def correlated(
    launchd: Launchd, runs: dict[str, list[Run]], last_pause: int | None
) -> tuple[int | None, str | None]:
    if launchd.warning is not None or launchd.exit is None:
        return None, launchd.warning
    ticks = runs["clock-tick"]
    if ticks and last_pause is not None and last_pause >= ticks[-1].started_at:
        return (
            None,
            "launchd evidence withheld: a pause was observed since the latest clock-tick run",
        )
    recorded = [run for group in runs.values() for run in group]
    settled = (
        all(run.exit is not None for run in recorded if run.started_at >= ticks[-1].started_at)
        if ticks
        else False
    )
    if launchd.state != IDLE or not settled:
        return None, "launchd evidence withheld: it cannot be matched to the latest clock-tick run"
    if launchd.exit != ticks[-1].exit:
        return None, (
            f"launchd evidence withheld: exit {launchd.exit} does not match the latest"
            f" clock-tick run (exit {ticks[-1].exit})"
        )
    return launchd.exit, None


@dataclass(frozen=True)
class Observations:
    records: Sequence[Record]
    launchd: Launchd
    warnings: Sequence[str] = ()
    restarts: RestartEvidence = field(default_factory=RestartEvidence)
    start_decision: StartDecision | None = None
    supervisor: SupervisorState | None = None
    supervisor_warning: str | None = None
    discovery_failure: str | None = None
    interval_secs: int = INTERVAL


def document(observed: Observations, now: int, build: Build) -> dict[str, object]:
    runs = {job: service_runs(observed.records, job) for job in JOBS}
    holds = [
        hold for row in observed.records if (hold := observed_pause(row.entry, now)) is not None
    ]
    recent_holds = [hold for hold in holds if hold.at >= now - DAY]
    last_pause = max(reversed(recent_holds), key=lambda hold: hold.at, default=None)
    supervised = observed.launchd.supervised
    interval_secs = observed.interval_secs
    if supervised:
        evidence: int | None = None
        launchd_warning = _supervised_launchd_warning(observed.launchd, observed.start_decision)
    else:
        evidence, launchd_warning = correlated(
            observed.launchd, runs, last_pause.at if last_pause else None
        )
    warnings = [*observed.warnings, *([launchd_warning] if launchd_warning else [])]
    tick_startup_reason: str | None = observed.discovery_failure or (
        launchd_warning if observed.launchd.conflict else None
    )
    if supervised:
        if observed.supervisor_warning is not None:
            warnings.append(observed.supervisor_warning)
        if observed.supervisor is not None and observed.supervisor.config_error is not None:
            warnings.append(
                f"supervisor config reload failed: {observed.supervisor.config_error.message}"
            )
        if observed.supervisor is not None and observed.supervisor.held_lanes:
            held_list = ", ".join(observed.supervisor.held_lanes)
            warnings.append(f"supervisor lanes waiting for existing lock holder: {held_list}")
        if observed.supervisor is not None and observed.supervisor.conflict_error is not None:
            conflict_message = f"supervisor conflict: {observed.supervisor.conflict_error.message}"
            warnings.append(conflict_message)
            if tick_startup_reason is None:
                tick_startup_reason = conflict_message
        startup_err = _active_startup_error(observed.supervisor, observed.launchd)
        if startup_err is not None:
            startup_message = f"supervisor startup failed: {startup_err.message}"
            warnings.append(startup_message)
            tick_success = last_success(runs["clock-tick"])
            if tick_startup_reason is None and (
                tick_success is None
                or now - tick_success > 2 * interval_secs
                or startup_err.at >= tick_success
                or observed.launchd.state != RUNNING
            ):
                tick_startup_reason = startup_message
    jobs = []
    for job in JOBS:
        warnings.extend(unfinished(job, runs[job], now))
        pauses = [hold.at for hold in recent_holds if hold.job == job]
        sup_job = SUPERVISOR_JOBS[job]
        snapshot = (
            observed.supervisor.jobs.get(sup_job)
            if supervised and observed.supervisor is not None
            else None
        )
        sup_failures = (
            tuple(item for item in observed.supervisor.recent_failures if item.job == sup_job)
            if supervised and observed.supervisor is not None
            else ()
        )
        jobs.append(
            job_health(
                job,
                runs[job],
                pauses,
                now,
                _JobContext(
                    launchd_exit=evidence if job == "clock-tick" else None,
                    supervisor_snapshot=snapshot,
                    supervisor_failures=sup_failures,
                    startup_error_reason=tick_startup_reason if job == "clock-tick" else None,
                    interval_secs=interval_secs,
                ),
            )
        )
    restart_health = diagnose(
        observed.restarts,
        [hold.at for hold in holds],
        observed.start_decision if observed.restarts.misses else None,
    )
    misses = restart_health.misses
    payload: dict[str, object] = {
        "schema_version": SCHEMA,
        "version": build.version,
        "commit": build.commit,
        "generated_at": now,
        "status": "ok",
        "warnings": [*warnings, *restart_health.warnings],
        "latest_pause": asdict(last_pause) if last_pause else None,
        "jobs": jobs,
        "restart_misses": [asdict(miss) for miss in misses] if misses is not None else None,
    }
    if supervised:
        payload["supervisor"] = _supervisor_section(observed.supervisor, observed.launchd)
    return payload


def _start_event_warnings(
    records: Sequence[Record],
    state_dir: Path,
    now: int,
    seen_unreadable: set[str],
    live_at: Mapping[str, int],
) -> list[str]:
    latest: dict[str, tuple[int, str, str, str]] = {}
    for item in records:
        body = item.entry.body
        if (
            item.entry.kind != "event"
            or body.get("event") != "managed-start"
            or item.entry.at < now - DAY
        ):
            continue
        agent = body.get("agent")
        if not isinstance(agent, str):
            continue
        status = body.get("status")
        reason = body.get("reason")
        if status in ("started", "already_running", "settled"):
            latest.pop(agent, None)
            continue
        if reason in ("terminal_stop_unverified", "binding_unclear", "record_unreadable"):
            path = body.get("path")
            shown_path = (
                path
                if isinstance(path, str)
                else str(start_record.starts_dir(state_dir) / f"{agent}.json")
            )
            detail = body.get("message")
            message = detail if isinstance(detail, str) and detail else reason
            latest[agent] = (item.entry.at, str(reason), shown_path, message)
    notes: list[str] = []
    for agent, (at, reason, path, message) in sorted(latest.items()):
        if (started_at := live_at.get(agent)) is not None and started_at > at:
            continue
        if reason == "record_unreadable":
            if agent not in seen_unreadable:
                notes.append(
                    f"managed start record unreadable ({path}): {message} (last seen in history); "
                    "inspect it and move it aside only after confirming no agent session is running"
                )
        elif reason == "terminal_stop_unverified":
            notes.append(
                f"managed start terminal_stop_unverified ({path}): {message} "
                "(last seen in history); verify whether the tmux server owns a live session "
                f"before stopping it or retrying `slimemold start {agent}`"
            )
        else:
            notes.append(
                f"managed start binding_unclear ({path}): {message} (last seen in history); "
                "check the Bellhop binding as docs/user/agents.md describes before retrying "
                f"`slimemold start {agent}`"
            )
    return notes


def start_record_warnings(
    state_dir: Path,
    records: Sequence[Record],
    now: int,
    *,
    interval_secs: int = INTERVAL,
) -> list[str]:
    directory = start_record.starts_dir(state_dir)
    warnings: list[str] = []
    seen_unreadable: set[str] = set()
    live_at: dict[str, int] = {}
    if directory.is_symlink():
        warnings.append(
            f"managed start directory is a symlink ({directory}): "
            "replace it with a private directory before enabling managed_start"
        )
    elif directory.exists():
        try:
            check_directory(directory)
        except (OSError, ValueError) as exc:
            warnings.append(
                f"managed start directory is unusable ({directory}): {exc}; "
                "replace it with a private directory before enabling managed_start"
            )
        else:
            for entry in sorted(directory.glob("*.json")):
                name = entry.stem
                try:
                    record = start_record.load(state_dir, name)
                except (OSError, ValueError, RecursionError) as exc:
                    seen_unreadable.add(name)
                    warnings.append(
                        f"managed start record unreadable ({entry}): {exc}; "
                        "inspect it and move it aside only after confirming no agent session is running"
                    )
                    continue
                if record is not None and record.state == "live":
                    live_at[record.agent] = record.updated_at
                if (
                    record is not None
                    and start_record.is_active(record)
                    and now >= effective_deadline(record, interval_secs, now)
                ):
                    details = []
                    if record.socket:
                        details.append(f"socket={record.socket}")
                    if record.tmux_server is not None:
                        details.append(
                            f"tmux_server={record.tmux_server.pid}:{record.tmux_server.started_at}"
                        )
                    extra = f", {', '.join(details)}" if details else ""
                    warnings.append(
                        f"managed start stuck past deadline ({entry}, state={record.state}, "
                        f"attempt={record.attempt_id}{extra}): run `slimemold start {record.agent}` "
                        f"or verify the session and socket before moving {entry} aside"
                    )
    warnings.extend(_start_request_warnings(state_dir, now, interval_secs=interval_secs))
    warnings.extend(_start_event_warnings(records, state_dir, now, seen_unreadable, live_at))
    return warnings


def _start_request_warnings(state_dir: Path, now: int, *, interval_secs: int) -> list[str]:
    root = start_record.starts_dir(state_dir)
    folder = start_record.requests_dir(state_dir)
    if root.is_symlink():
        return []
    if folder.is_symlink():
        return [
            (
                f"managed start requests directory is a symlink ({folder}): "
                "replace it with a private directory before enabling managed_start"
            )
        ]
    if not folder.exists():
        return []
    try:
        check_directory(folder)
    except (OSError, ValueError) as exc:
        return [
            (
                f"managed start requests directory is unusable ({folder}): {exc}; "
                "replace it with a private directory before enabling managed_start"
            )
        ]
    warnings: list[str] = []
    for entry in sorted(folder.glob("*.json")):
        name = entry.stem
        try:
            record = start_record.load_request(state_dir, name)
        except (OSError, ValueError, RecursionError) as exc:
            warnings.append(
                f"managed start request unreadable ({entry}): {exc}; "
                "check permissions or inspect before removing it"
            )
            continue
        if record is not None and now >= effective_deadline(record, interval_secs, now):
            warnings.append(
                f"managed start request stuck past deadline ({entry}, "
                f"attempt={record.attempt_id}): verify the clock tick is running"
            )
    return warnings


def unreadable(now: int, build: Build, message: str) -> dict[str, object]:
    return {
        "schema_version": SCHEMA,
        "version": build.version,
        "commit": build.commit,
        "generated_at": now,
        "status": "error",
        "warnings": [],
        "error": {"code": "store_unreadable", "message": message},
    }
