import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from slimemold.commands import common as _common
from slimemold.config import clock_install, service_policy
from slimemold.config.sync import load_settings
from slimemold.jobs import alerts, definitions, finish, items, runner, store, triggers
from slimemold.jobs.definitions import JobDefinition, JobError, LoadedJobs
from slimemold.jobs.store import JobRun, ScheduleState
from slimemold.runtime.events import printable
from slimemold.runtime.store import STORE_ERRORS
from slimemold.scheduler.clock_io import ServiceError, child_environment
from slimemold.spores import attempt_readiness, dispatch, spore_levels

RUN_ID_RE = re.compile(r"[0-9a-f]{32}")
DEFAULT_SHOW_LIMIT = 20
SCHEMA_VERSION = 1


@dataclass(frozen=True)
class _JobPaths:
    home: Path
    config_home: Path
    config_path: Path
    config_dir: Path
    state_dir: Path
    env: dict[str, str]
    alert_command: object


@dataclass(frozen=True)
class _ListStore:
    active: dict[str, JobRun]
    active_by_job: dict[str, list[JobRun]]
    latest: dict[str, JobRun]
    schedule_states: dict[str, ScheduleState]
    trigger_errors: dict[str, str]


@dataclass(frozen=True)
class _ShowStore:
    single_run: JobRun | None
    attempts: tuple[dict[str, object], ...]
    active: JobRun | None
    active_runs: tuple[JobRun, ...]
    runs: tuple[JobRun, ...]
    schedule_state: ScheduleState | None


def add_jobs(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    job = commands.add_parser("job", help="run, finish, or inspect scheduled and triggered jobs")
    actions = job.add_subparsers(dest="job_command", required=True)

    run = actions.add_parser("run", help="run one job once or resume an active watcher")
    run.add_argument("name", help="job name under jobs/")
    run.add_argument("--config", type=Path, help="sync config (interactive only)")
    run.add_argument("--state-dir", type=Path, help="clock state directory (interactive only)")
    run.add_argument("--json", action="store_true", help="print one JSON document")
    run.add_argument("--resume", metavar="RUN_ID", help="resume an active run ID as its watcher")
    run.add_argument(
        "--as-clock",
        action="store_true",
        help="use installed service config, state directory, PATH, and alert command",
    )

    finished = actions.add_parser("finish", help="file the calling job session's result")
    finished.add_argument(
        "--result",
        type=Path,
        required=True,
        metavar="FILE",
        help="UTF-8 result file written outside the git checkout",
    )
    finished.add_argument(
        "--failed",
        action="store_true",
        help="record that the job failed while still filing its result",
    )
    finished.add_argument("--state-dir", type=Path, help="clock state directory")
    finished.add_argument("--json", action="store_true", help="print one JSON document")

    listed = actions.add_parser("list", help="list configured jobs, next slots, and last runs")
    listed.add_argument("--config", type=Path, help="sync config")
    listed.add_argument("--state-dir", type=Path, help="clock state directory")
    listed.add_argument("--json", action="store_true", help="print one JSON document")

    shown = actions.add_parser("show", help="show details for one job or one run ID")
    shown.add_argument("target", help="job name or 32-character hex run ID")
    shown.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_SHOW_LIMIT,
        help=f"maximum recent runs to show for a job (default: {DEFAULT_SHOW_LIMIT})",
    )
    shown.add_argument("--config", type=Path, help="sync config")
    shown.add_argument("--state-dir", type=Path, help="clock state directory")
    shown.add_argument("--json", action="store_true", help="print one JSON document")


def _resolve_run_paths(args: argparse.Namespace) -> _JobPaths:
    if args.as_clock:
        paths = _common.service_paths(_common.clock_paths(args))
        config_path = (paths.config_home / "slimemold/config.toml").absolute()
        return _JobPaths(
            home=paths.home,
            config_home=paths.config_home,
            config_path=config_path,
            config_dir=config_path.parent,
            state_dir=paths.state_dir,
            env=paths.env,
            alert_command=paths.alert_command,
        )
    home = service_policy.account_home(os.environ)
    env = child_environment(os.environ)
    default_config_home = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    config_path = (args.config or default_config_home / "slimemold/config.toml").absolute()
    if args.config is not None and config_path.name != "config.toml":
        raise ValueError("job run --config must point to a file named config.toml")
    config_dir = config_path.parent
    config_home = config_dir.parent if config_dir.name == "slimemold" else default_config_home
    return _JobPaths(
        home=home,
        config_home=config_home.absolute(),
        config_path=config_path,
        config_dir=config_dir,
        state_dir=_common.clock_state_dir(args.state_dir),
        env=env,
        alert_command=os.environ.get(clock_install.ALERT_COMMAND),
    )


def _resolve_query_paths(args: argparse.Namespace) -> tuple[Path, Path, Path]:
    home = service_policy.account_home(os.environ)
    env = child_environment(os.environ)
    config_home = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    config_path = (args.config or config_home / "slimemold/config.toml").absolute()
    return home, config_path, _common.clock_state_dir(args.state_dir)


def _emit_error(
    command: str,
    message: str,
    *,
    as_json: bool,
    status: str = "error",
    job: str | None = None,
) -> None:
    if as_json:
        payload: dict[str, object] = {
            "schema_version": SCHEMA_VERSION,
            "status": status,
            "error": message,
        }
        if job is not None:
            payload["job"] = job
            payload["reason"] = message
        print(json.dumps(payload))
    else:
        print(f"slimemold job {command}: {message}", file=sys.stderr)


def _run_exit_code(state: str) -> int:
    if state == "succeeded":
        return 0
    if state == "skipped":
        return _common.REFUSED
    return 1


def _run_payload(run: JobRun, *, status: str | None = None) -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run.run_id,
        "job": run.job,
        "source": run.source,
        "slot_minute": run.slot_minute,
        "state": run.state,
        "status": status or run.state,
        "finish_outcome": run.finish_outcome,
        "end_kind": run.end_kind,
        "reason": run.reason,
        "limit_minutes": run.limit_minutes,
        "created_at": run.created_at,
        "started_at": run.started_at,
        "ended_at": run.ended_at,
        "result_path": run.result_path,
        "input_path": run.input_path,
        "input_ids": list(run.input_ids) if run.input_ids is not None else None,
        "item": run.item_key or None,
        "project": run.project,
    }


def _emit_run_result(run: JobRun, *, as_json: bool, status: str | None = None) -> int:
    code = 0 if status == "already_watched" else _run_exit_code(run.state)
    if as_json:
        print(json.dumps(_run_payload(run, status=status)))
        return code
    if status == "already_watched":
        print(f"Job {run.job} run {run.run_id} is already watched ({run.state}).")
        return 0
    line = f"Job {run.job} {run.state} (run {run.run_id})"
    if run.result_path:
        line += f": result {run.result_path}"
    elif run.reason:
        line += f": {run.reason}"
    stream = sys.stdout if code == 0 else sys.stderr
    print(line, file=stream)
    return code


def _snapshot[T](state_dir: Path, read: Callable[[sqlite3.Connection | None], T]) -> T:
    if not (state_dir / dispatch.NAME).exists(follow_symlinks=False):
        return read(None)
    try:
        with dispatch.transaction(state_dir, initialize=False, read_only=True, timeout=5.0) as db:
            return read(db)
    except FileNotFoundError:
        return read(None)


def _read_run_readonly(state_dir: Path, run_id: str) -> JobRun | None:
    def _read(db: sqlite3.Connection | None) -> JobRun | None:
        if db is None:
            return None
        if db.execute("PRAGMA user_version").fetchone() != (1,):
            raise ValueError("unsupported dispatch schema")
        return store.get_run(db, run_id)

    return _snapshot(state_dir, _read)


def _load_job_definition(config_path: Path, home: Path, name: str) -> JobDefinition:
    settings = load_settings(config_path, account_home=home)
    loaded = definitions.load_jobs(settings.agents_dir)
    if name in loaded.jobs:
        return loaded.jobs[name]
    if not loaded.present:
        raise ValueError(f"no jobs directory found under {settings.agents_dir}")
    for err in loaded.errors:
        if err.name == name:
            raise ValueError(f"invalid job definition ({err.path}): {err.reason}")
    raise ValueError(f"unknown job {name!r}")


def _try_load_job_definition(config_path: Path, home: Path, name: str) -> JobDefinition | None:
    try:
        return _load_job_definition(config_path, home, name)
    except (OSError, ValueError):
        return None


def _run_resume(args: argparse.Namespace, paths: _JobPaths) -> int:
    run_id = dispatch.checked_id(args.resume, "run ID")
    existing = _read_run_readonly(paths.state_dir, run_id)
    if existing is None:
        _emit_error("run", f"unknown job run {run_id!r}", as_json=args.json, job=args.name)
        return 1
    if existing.job != args.name:
        _emit_error(
            "run",
            f"job run {run_id} belongs to {existing.job!r}, not {args.name!r}",
            as_json=args.json,
            job=args.name,
        )
        return 1
    job = _try_load_job_definition(paths.config_path, paths.home, args.name)
    on_event, on_terminal = alerts.runner_callbacks(
        paths.config_dir, paths.state_dir, paths.env, alert_command=paths.alert_command
    )
    config = runner.RunnerConfig(
        config_home=paths.config_home,
        config_dir=paths.config_dir,
        on_event=on_event,
        on_terminal=on_terminal,
    )
    outcome = runner.resume_run_with_status(
        paths.state_dir, run_id, paths.env, job=job, config=config
    )
    if outcome.run is not None:
        return _emit_run_result(outcome.run, as_json=args.json)
    error = outcome.error
    current = None if error is not None else _read_run_readonly(paths.state_dir, run_id)
    if error is not None or current is None:
        _emit_error("run", error or f"unknown job run {run_id!r}", as_json=args.json, job=args.name)
        return 1
    status = "already_watched" if current.state in store.ACTIVE_STATES else None
    return _emit_run_result(current, as_json=args.json, status=status)


def _run_new_at_once(args: argparse.Namespace, paths: _JobPaths, job: JobDefinition) -> int:
    if job.trigger is None or job.trigger.at_once is None or job.trigger.command is None:
        raise ValueError("at_once run requires a trigger job configured with at_once")
    try:
        polled = triggers.run_trigger(job.trigger.command, env=paths.env)
    except triggers.TriggerError as exc:
        _emit_error(
            "run", f"trigger command failed: {printable(exc)}", as_json=args.json, job=args.name
        )
        return 1
    on_event, on_terminal = alerts.runner_callbacks(
        paths.config_dir, paths.state_dir, paths.env, alert_command=paths.alert_command
    )
    config = runner.RunnerConfig(
        config_home=paths.config_home,
        config_dir=paths.config_dir,
        on_event=on_event,
        on_terminal=on_terminal,
    )
    now = int(time.time())
    with store.job_transaction(paths.state_dir, initialize=True) as db:
        active = store.active_runs_for_job(db, job.name, include_result_text=False)
        busy = store.busy_item_ids(db, job.name)
        handed_over = store.handed_over_items(db, job.name, [str(item["id"]) for item in polled])
        pending = [item for item in polled if str(item["id"]) not in handed_over | busy]
        accepted, rejected = items.separate_items(
            db, job=job.name, limit_minutes=job.limit_minutes, items=pending, now=now
        )
        room = len(active) < job.trigger.at_once
        offered_running = [str(item["id"]) for item in polled if str(item["id"]) in busy]
    for rejection in rejected:
        alerts.emit_item_rejection(
            paths.config_dir,
            paths.state_dir,
            job=job.name,
            item_id=rejection.item_id,
            error=rejection.error,
            run_id=rejection.run_id,
            alert_key=rejection.alert_key,
            alert_text=rejection.alert_text,
            inserted=rejection.inserted,
            env=paths.env,
            alert_command=paths.alert_command,
            now=now,
        )
    if accepted and not room:
        message = f"job {job.name!r} already has {job.trigger.at_once} active runs (at_once)"
        if args.json:
            print(
                json.dumps(
                    {
                        "schema_version": SCHEMA_VERSION,
                        "job": args.name,
                        "status": "busy",
                        "reason": message,
                    }
                )
            )
        else:
            print(f"slimemold job run: {message}", file=sys.stderr)
        return _common.REFUSED
    if not accepted:
        if offered_running:
            message = (
                f"the offered trigger items are already in active runs "
                f"({', '.join(offered_running)})"
            )
            if args.json:
                print(
                    json.dumps(
                        {
                            "schema_version": SCHEMA_VERSION,
                            "job": args.name,
                            "status": "busy",
                            "reason": message,
                        }
                    )
                )
            else:
                print(f"slimemold job run: {message}", file=sys.stderr)
            return _common.REFUSED
        with store.job_transaction(paths.state_dir, initialize=True) as db:
            skipped = store.create_run(
                db,
                job=job.name,
                source="manual",
                limit_minutes=job.limit_minutes,
                created_at=now,
                state="skipped",
                reason="no new trigger items",
                ended_at=now,
            )
        alerts.record_history_event(
            paths.state_dir,
            "job-finished",
            {
                "run_id": skipped.run_id,
                "job": skipped.job,
                "state": skipped.state,
                "reason": skipped.reason,
                "result_path": skipped.result_path,
            },
            at=now,
        )
        return _emit_run_result(skipped, as_json=args.json)
    item, _project = accepted[0]
    completed = runner.run_job(
        paths.state_dir, job, paths.env, source="manual", item=item, config=config
    )
    return _emit_run_result(completed, as_json=args.json)


def _run_new(args: argparse.Namespace, paths: _JobPaths) -> int:
    if args.as_clock:
        decision = service_policy.installed_start_decision()
        if decision.decision != "allowed":
            if args.json:
                print(
                    json.dumps(
                        {
                            "schema_version": SCHEMA_VERSION,
                            "job": args.name,
                            "status": decision.decision,
                            "reason": decision.reason,
                        }
                    )
                )
            else:
                print(f"slimemold job run: {decision.decision}: {decision.reason}", file=sys.stderr)
            return _common.REFUSED
    job = _load_job_definition(paths.config_path, paths.home, args.name)
    if job.trigger is not None and job.trigger.at_once is not None:
        return _run_new_at_once(args, paths, job)
    on_event, on_terminal = alerts.runner_callbacks(
        paths.config_dir, paths.state_dir, paths.env, alert_command=paths.alert_command
    )
    config = runner.RunnerConfig(
        config_home=paths.config_home,
        config_dir=paths.config_dir,
        on_event=on_event,
        on_terminal=on_terminal,
    )
    completed = runner.run_job(paths.state_dir, job, paths.env, source="manual", config=config)
    return _emit_run_result(completed, as_json=args.json)


def run_job_run(args: argparse.Namespace) -> int:
    try:
        paths = _resolve_run_paths(args)
        if args.resume is not None:
            return _run_resume(args, paths)
        return _run_new(args, paths)
    except KeyboardInterrupt:
        _emit_error("run", "interrupted", as_json=args.json, status="interrupted", job=args.name)
        return _common.INTERRUPTED
    except store.JobBusyError as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "schema_version": SCHEMA_VERSION,
                        "job": args.name,
                        "status": "busy",
                        "reason": printable(exc),
                    }
                )
            )
        else:
            print(f"slimemold job run: {printable(exc)}", file=sys.stderr)
        return _common.REFUSED
    except spore_levels.Deferred as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "schema_version": SCHEMA_VERSION,
                        "job": args.name,
                        "status": "deferred",
                        "reason": printable(exc),
                    }
                )
            )
        else:
            print(f"slimemold job run: {printable(exc)}", file=sys.stderr)
        return _common.UNREADABLE
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError) as exc:
        _emit_error("run", printable(exc), as_json=args.json, job=args.name)
        return 1


def run_job_finish(args: argparse.Namespace) -> int:
    directory = _common.clock_state_dir(args.state_dir)
    try:
        result = finish.finish_job(
            directory,
            args.result,
            failed=args.failed,
            call=attempt_readiness.session_command,
        )
    except (
        *STORE_ERRORS,
        ServiceError,
        subprocess.SubprocessError,
        KeyError,
        TypeError,
    ) as exc:
        _emit_error("finish", printable(exc), as_json=args.json)
        return 1
    if args.json:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "status": "ok",
                    "receipt": result.receipt,
                    "run_id": result.run_id,
                    "job": result.job,
                    "outcome": result.outcome,
                }
            )
        )
    else:
        print(
            f"Finished job {result.job} ({result.outcome}; "
            f"run {result.run_id}, receipt {result.receipt})."
        )
    return 0


def _load_definitions_for_query(
    config_path: Path, home: Path, *, explicit_config: bool
) -> LoadedJobs:
    if not explicit_config and not config_path.exists(follow_symlinks=False):
        return LoadedJobs(present=False, jobs={}, errors=())
    settings = load_settings(config_path, account_home=home)
    return definitions.load_jobs(settings.agents_dir)


def _read_list_store(state_dir: Path) -> _ListStore:
    def _read(db: sqlite3.Connection | None) -> _ListStore:
        if db is None:
            return _ListStore({}, {}, {}, {}, {})
        if db.execute("PRAGMA user_version").fetchone() != (1,):
            raise ValueError("unsupported dispatch schema")
        runs = store.active_runs(db, include_result_text=False)
        active_by_job: dict[str, list[JobRun]] = {}
        for run in runs:
            active_by_job.setdefault(run.job, []).append(run)
        active = {run.job: run for run in runs}
        latest = store.latest_runs_by_job(db)
        schedule_states = store.list_schedule_states(db)
        return _ListStore(
            active, active_by_job, latest, schedule_states, store.list_trigger_errors(db)
        )

    return _snapshot(state_dir, _read)


def _next_slot(job: JobDefinition, schedule_state: ScheduleState | None, now: float) -> int | None:
    if job.cron is None:
        return None
    now_minute = int(now) // 60
    state = schedule_state or ScheduleState(job.name, now_minute - 1, None, None)
    matches = definitions.cron_matches_between(job.cron, state.last_checked_minute, now_minute)
    if matches:
        return matches[-1] * 60
    if state.pending_slot_minute is not None:
        return state.pending_slot_minute * 60
    from_minute = max(now_minute, state.last_checked_minute) + 1
    minute = definitions.next_cron_minute(job.cron, from_minute)
    return minute * 60 if minute is not None else None


def _run_summary(run: JobRun) -> dict[str, object]:
    return {
        "run_id": run.run_id,
        "source": run.source,
        "slot_minute": run.slot_minute,
        "state": run.state,
        "finish_outcome": run.finish_outcome,
        "end_kind": run.end_kind,
        "reason": run.reason,
        "created_at": run.created_at,
        "started_at": run.started_at,
        "ended_at": run.ended_at,
        "result_path": run.result_path,
        "item": run.item_key or None,
        "project": run.project,
    }


def _trigger_dict(job: JobDefinition) -> dict[str, object] | None:
    if job.trigger is None:
        return None
    trigger: dict[str, object] = {
        "every_minutes": job.trigger.every_minutes,
    }
    if job.trigger.command is not None:
        trigger["command"] = list(job.trigger.command)
    if job.trigger.at_once is not None:
        trigger["at_once"] = job.trigger.at_once
    if job.trigger.after_job is not None:
        trigger["after_job"] = job.trigger.after_job
        trigger["min_items"] = job.trigger.min_items
        if job.trigger.max_wait_minutes is not None:
            trigger["max_wait_minutes"] = job.trigger.max_wait_minutes
        if job.trigger.max_items is not None:
            trigger["max_items"] = job.trigger.max_items
    return trigger


def _format_ts(ts: int | None) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _format_table(headers: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> str:
    widths = [max([len(headers[i]), *(len(row[i]) for row in rows)]) for i in range(len(headers))]
    lines = ["  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))).rstrip()]
    for row in rows:
        lines.append("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))).rstrip())
    return "\n".join(lines)


def _schedule_summary(job: JobDefinition) -> str:
    parts: list[str] = []
    if job.cron_expr is not None:
        parts.append(f"cron {job.cron_expr}")
    if job.trigger is not None:
        parts.append(f"trigger/{job.trigger.every_minutes}m")
    return ", ".join(parts)


def _format_active(active_runs: Sequence[JobRun]) -> str:
    if not active_runs:
        return "-"
    items = [run.item_key for run in active_runs if run.item_key]
    noun = "run" if len(active_runs) == 1 else "runs"
    detail = f" ({', '.join(items)})" if items else ""
    return f"{len(active_runs)} {noun}{detail}"


def _list_entry_for_job(job: JobDefinition, data: _ListStore, now: float) -> dict[str, object]:
    active = data.active.get(job.name)
    active_runs = data.active_by_job.get(job.name, [])
    last = data.latest.get(job.name)
    trigger_error = (
        data.trigger_errors.get(job.name)
        if job.trigger is not None and job.trigger.command is not None
        else None
    )
    entry: dict[str, object] = {
        "name": job.name,
        "status": "trigger-error" if trigger_error is not None else "ok",
        "level": job.level,
        "project": job.project,
        "priority": job.priority,
        "limit_minutes": job.limit_minutes,
        "cron": job.cron_expr,
        "trigger": _trigger_dict(job),
        "next_slot": _next_slot(job, data.schedule_states.get(job.name), now),
        "active_run": _run_summary(active) if active is not None else None,
        "active_runs": [_run_summary(run) for run in active_runs],
        "last_run": _run_summary(last) if last is not None else None,
    }
    if trigger_error is not None:
        entry["trigger_error"] = trigger_error
    return entry


def _list_entry_for_error(err: JobError, data: _ListStore) -> dict[str, object]:
    last = data.latest.get(err.name)
    return {
        "name": err.name,
        "status": "error",
        "error": err.reason,
        "path": str(err.path),
        "last_run": _run_summary(last) if last is not None else None,
    }


def run_job_list(args: argparse.Namespace) -> int:
    try:
        home, config_path, state_dir = _resolve_query_paths(args)
        loaded = _load_definitions_for_query(
            config_path, home, explicit_config=args.config is not None
        )
        data = _read_list_store(state_dir)
    except (*STORE_ERRORS, RecursionError) as exc:
        _emit_error("list", printable(exc), as_json=args.json)
        return 1

    now = time.time()
    entries: list[dict[str, object]] = [
        *(_list_entry_for_job(job, data, now) for job in loaded.jobs.values()),
        *(_list_entry_for_error(err, data) for err in loaded.errors),
    ]
    entries.sort(key=lambda item: (str(item["name"]), str(item["status"])))
    if args.json:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "jobs": entries}))
        return 0
    if not entries:
        print("No jobs configured.")
        return 0
    rows: list[tuple[str, ...]] = []
    for item in entries:
        last_run = item.get("last_run")
        last_desc = (
            f"{last_run['state']} ({_format_ts(last_run.get('ended_at') or last_run.get('created_at'))})"
            if isinstance(last_run, dict)
            else "-"
        )
        if item["status"] == "error":
            rows.append((str(item["name"]), "error", "-", "-", "-", last_desc, str(item["error"])))
        else:
            job_def = loaded.jobs[str(item["name"])]
            next_val = item["next_slot"]
            next_ts = next_val if isinstance(next_val, int) else None
            active_runs = data.active_by_job.get(job_def.name, [])
            rows.append(
                (
                    str(item["name"]),
                    str(item["status"]),
                    _schedule_summary(job_def),
                    _format_ts(next_ts),
                    _format_active(active_runs),
                    last_desc,
                    printable(item["trigger_error"])
                    if "trigger_error" in item
                    else f"{job_def.level} / {job_def.project}",
                )
            )
    print(_format_table(("NAME", "STATUS", "SCHEDULE", "NEXT", "ACTIVE", "LAST", "DETAIL"), rows))
    return 0


def _attempt_details(db: sqlite3.Connection, run_id: str) -> tuple[dict[str, object], ...]:
    links = store.attempts_for_run(db, run_id)
    if not links:
        return ()
    has_launches = dispatch.table_exists(db, "attempt_launches")
    has_engines = dispatch.table_exists(db, "attempt_start_engines")
    has_readiness = dispatch.table_exists(db, "attempt_readiness")
    has_choices = dispatch.table_exists(db, "request_choices")
    details: list[dict[str, object]] = []
    for link in links:
        req = db.execute("SELECT profile FROM requests WHERE receipt=?", (link.receipt,)).fetchone()
        choice = (
            db.execute(
                "SELECT level, subscription, priority FROM request_choices WHERE receipt=?",
                (link.receipt,),
            ).fetchone()
            if has_choices
            else None
        )
        launch = (
            db.execute(
                "SELECT harness FROM attempt_launches WHERE attempt_id=?", (link.attempt_id,)
            ).fetchone()
            if has_launches
            else None
        )
        engine = (
            db.execute(
                "SELECT model, effort FROM attempt_start_engines WHERE attempt_id=?",
                (link.attempt_id,),
            ).fetchone()
            if has_engines
            else None
        )
        readiness = (
            db.execute(
                "SELECT session FROM attempt_readiness WHERE attempt_id=?", (link.attempt_id,)
            ).fetchone()
            if has_readiness
            else None
        )
        details.append(
            {
                "attempt_id": link.attempt_id,
                "receipt": link.receipt,
                "try_number": link.try_number,
                "last_result_path": link.last_result_path,
                "input_path": link.input_path,
                "profile": str(req[0]) if req is not None else None,
                "level": str(choice[0]) if choice is not None else None,
                "subscription": str(choice[1]) if choice is not None else None,
                "priority": str(choice[2]) if choice is not None else None,
                "harness": str(launch[0]) if launch is not None else None,
                "model": str(engine[0]) if engine is not None else None,
                "effort": str(engine[1]) if engine is not None else None,
                "session": str(readiness[0])
                if readiness is not None and isinstance(readiness[0], str)
                else None,
            }
        )
    return tuple(details)


def _read_show_store(state_dir: Path, target: str, limit: int) -> _ShowStore:
    def _read(db: sqlite3.Connection | None) -> _ShowStore:
        if db is None:
            return _ShowStore(None, (), None, (), (), None)
        if db.execute("PRAGMA user_version").fetchone() != (1,):
            raise ValueError("unsupported dispatch schema")
        if RUN_ID_RE.fullmatch(target) is not None:
            single = store.get_run(db, target)
            if single is not None:
                return _ShowStore(single, _attempt_details(db, single.run_id), None, (), (), None)
        runs = tuple(store.list_runs(db, job=target, limit=limit, include_result_text=False))
        active = store.active_run(db, target, include_result_text=False)
        active_runs = tuple(store.active_runs_for_job(db, target, include_result_text=False))
        schedule_state = store.get_schedule_state(db, target)
        return _ShowStore(None, (), active, active_runs, runs, schedule_state)

    return _snapshot(state_dir, _read)


def _single_run_payload(run: JobRun, attempts: tuple[dict[str, object], ...]) -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "run",
        "run_id": run.run_id,
        "job": run.job,
        "source": run.source,
        "slot_minute": run.slot_minute,
        "state": run.state,
        "finish_outcome": run.finish_outcome,
        "end_kind": run.end_kind,
        "reason": run.reason,
        "limit_minutes": run.limit_minutes,
        "created_at": run.created_at,
        "started_at": run.started_at,
        "ended_at": run.ended_at,
        "attempts": list(attempts),
        "input_path": run.input_path,
        "input_ids": list(run.input_ids) if run.input_ids is not None else None,
        "item": run.item_key or None,
        "project": run.project,
        "result_path": run.result_path,
        "result": run.result_text,
    }


def _print_single_run_text(run: JobRun, attempts: tuple[dict[str, object], ...]) -> None:
    print(f"Run:      {run.run_id}")
    print(f"Job:      {run.job}")
    print(f"Source:   {run.source}")
    if run.item_key:
        print(f"Item:     {run.item_key}")
    if run.project:
        print(f"Project:  {run.project}")
    if run.slot_minute is not None:
        print(f"Slot:     {_format_ts(run.slot_minute * 60)}")
    print(f"State:    {run.state}")
    if run.end_kind:
        print(f"End kind: {run.end_kind}")
    if run.reason:
        print(f"Reason:   {run.reason}")
    print(f"Limit:    {run.limit_minutes}m")
    print(f"Created:  {_format_ts(run.created_at)}")
    print(f"Started:  {_format_ts(run.started_at)}")
    print(f"Ended:    {_format_ts(run.ended_at)}")
    if run.input_path:
        print(f"Input:    {run.input_path}")
    if run.result_path:
        print(f"Result:   {run.result_path}")
    if attempts:
        print("Attempts:")
        for item in attempts:
            print(
                f"  try {item['try_number']}: {item['attempt_id']} "
                f"profile={item.get('profile') or '-'} harness={item.get('harness') or '-'}"
            )
    if run.result_text:
        print("\n" + run.result_text.rstrip())


def _format_trigger_text(trig: Mapping[str, object]) -> str:
    if (after_job := trig.get("after_job")) is not None:
        parts = [f"after_job {after_job}"]
        if isinstance(min_items := trig.get("min_items"), int):
            parts.append(f"min_items {min_items}")
        if isinstance(max_wait := trig.get("max_wait_minutes"), int):
            parts.append(f"max_wait {max_wait}m")
        if isinstance(max_items := trig.get("max_items"), int):
            parts.append(f"max_items {max_items}")
        return f"every {trig['every_minutes']}m ({', '.join(parts)})"
    at_once = trig.get("at_once")
    once = f", at_once {at_once}" if isinstance(at_once, int) else ""
    return f"every {trig['every_minutes']}m{once} ({trig['command']})"


def _print_job_text(
    payload: Mapping[str, object],
    runs: tuple[JobRun, ...],
    active_runs: Sequence[JobRun] = (),
) -> None:
    print(f"Job:      {payload['name']}")
    print(f"Status:   {payload['status']}")
    if payload["status"] == "error":
        print(f"Path:     {payload['path']}")
        print(f"Error:    {payload['error']}")
    elif payload["status"] == "ok":
        print(f"Level:    {payload['level']} ({payload['priority']})")
        print(f"Project:  {payload['project']}")
        print(f"Limit:    {payload['limit_minutes']}m")
        if payload.get("cron"):
            print(f"Cron:     {payload['cron']}")
        if isinstance(trig := payload.get("trigger"), dict):
            print(f"Trigger:  {_format_trigger_text(trig)}")
        next_val = payload.get("next_slot")
        print(f"Next:     {_format_ts(next_val if isinstance(next_val, int) else None)}")
        if active_runs:
            print(f"Active:   {_format_active(active_runs)}")
    if not runs:
        print("Runs:     none")
        return
    print("Runs:")
    rows = [
        (
            run.run_id,
            run.source,
            run.state,
            run.item_key or "-",
            _format_ts(run.started_at or run.created_at),
            _format_ts(run.ended_at),
            run.result_path or run.reason or "-",
        )
        for run in runs
    ]
    print(_format_table(("RUN_ID", "SOURCE", "STATE", "ITEM", "STARTED", "ENDED", "DETAIL"), rows))


def _resolve_show_target(
    target: str, loaded: LoadedJobs, has_runs: bool
) -> tuple[JobDefinition | None, JobError | None, str | None]:
    errors_by_name = {err.name: err for err in loaded.errors}
    job = loaded.jobs.get(target)
    err = errors_by_name.get(target)
    if job is not None or err is not None:
        return job, err, None
    global_err = errors_by_name.get("jobs")
    if global_err is not None:
        if has_runs:
            return None, JobError(target, global_err.path, global_err.reason), None
        return None, None, f"invalid jobs configuration ({global_err.path}): {global_err.reason}"
    if not has_runs:
        return None, None, f"unknown job or run {target!r}"
    return None, None, None


def run_job_show(args: argparse.Namespace) -> int:
    if args.limit < 1:
        _emit_error("show", "--limit must be at least 1", as_json=args.json)
        return 1
    try:
        home, config_path, state_dir = _resolve_query_paths(args)
        loaded = _load_definitions_for_query(
            config_path, home, explicit_config=args.config is not None
        )
        data = _read_show_store(state_dir, args.target, args.limit)
    except (*STORE_ERRORS, RecursionError) as exc:
        _emit_error("show", printable(exc), as_json=args.json)
        return 1

    if data.single_run is not None:
        payload = _single_run_payload(data.single_run, data.attempts)
        if args.json:
            print(json.dumps(payload))
        else:
            _print_single_run_text(data.single_run, data.attempts)
        return 0

    job, err, error_message = _resolve_show_target(args.target, loaded, bool(data.runs))
    if error_message is not None:
        _emit_error("show", error_message, as_json=args.json)
        return 1

    now = time.time()
    if job is not None:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "kind": "job",
            "name": job.name,
            "status": "ok",
            "level": job.level,
            "project": job.project,
            "priority": job.priority,
            "limit_minutes": job.limit_minutes,
            "cron": job.cron_expr,
            "trigger": _trigger_dict(job),
            "next_slot": _next_slot(job, data.schedule_state, now),
            "active_run": _run_summary(data.active) if data.active is not None else None,
            "active_runs": [_run_summary(run) for run in data.active_runs],
            "runs": [_run_summary(run) for run in data.runs],
        }
    elif err is not None:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "kind": "job",
            "name": err.name,
            "status": "error",
            "error": err.reason,
            "path": str(err.path),
            "next_slot": None,
            "active_run": _run_summary(data.active) if data.active is not None else None,
            "active_runs": [_run_summary(run) for run in data.active_runs],
            "runs": [_run_summary(run) for run in data.runs],
        }
    else:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "kind": "job",
            "name": args.target,
            "status": "unconfigured",
            "next_slot": None,
            "active_run": _run_summary(data.active) if data.active is not None else None,
            "active_runs": [_run_summary(run) for run in data.active_runs],
            "runs": [_run_summary(run) for run in data.runs],
        }
    if args.json:
        print(json.dumps(payload))
    else:
        _print_job_text(payload, data.runs, data.active_runs)
    return 0


def run_job_command(args: argparse.Namespace) -> int:
    commands = {
        "run": run_job_run,
        "finish": run_job_finish,
        "list": run_job_list,
        "show": run_job_show,
    }
    return commands[args.job_command](args)
