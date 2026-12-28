import contextlib
import hashlib
import json
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from slimemold.diagnostics import alerts as diag_alerts
from slimemold.diagnostics.alerts import Alert
from slimemold.jobs import store
from slimemold.jobs.store import ErrorAlert, JobRun
from slimemold.runtime import store as history_store
from slimemold.runtime.events import printable, render
from slimemold.spores import dispatch

JOB_FAULT_STATES = frozenset({"failed", "forced", "missed"})
ALERT_END_KINDS = frozenset({"still_running", "not_observed", "refused"})
RECENT_FAULT_WINDOW = 24 * 60 * 60
IMMEDIATE_LOCK_WAIT = 2.0


def record_history_event(
    state_dir: Path,
    event_name: str,
    payload: Mapping[str, object],
    *,
    at: int | None = None,
    trigger_id: str | None = None,
) -> None:
    if at is not None:
        ts = int(at)
    elif type(raw_at := payload.get("at")) is int:
        ts = raw_at
    else:
        ts = int(time.time())
    body: dict[str, object] = {**payload, "event": event_name, "at": ts}
    if event_name == "job-finished" and "status" not in body and isinstance(body.get("state"), str):
        body["status"] = body["state"]
    path = state_dir / history_store.NAME
    with contextlib.suppress(*history_store.STORE_ERRORS):
        if trigger_id is None:
            history_store.record_observation(path, ts, body)
        else:
            with contextlib.closing(history_store.connect(path)) as db:
                history_store.append(
                    db,
                    history_store.Entry(ts, history_store.new_run_id(), trigger_id, "event", body),
                )


def _format_utc(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d %H:%M UTC")


def _reason_suffix(reason: str | None) -> str:
    if not reason:
        return ""
    clean = printable(reason)
    limit = diag_alerts.TEXT_LIMIT
    if len(clean) <= limit:
        return f": {clean}"
    marker = f"; {store.GIVE_UP_PREFIX}"
    idx = clean.find(marker)
    if idx != -1:
        base = clean[:idx]
        note = clean[idx + 2 :]
        ellipsis = "..."
        max_note = max(len(ellipsis), limit - 40)
        if len(note) > max_note:
            note = f"{note[: max_note - len(ellipsis)]}{ellipsis}"
        base_budget = limit - len(note) - 5
        if base_budget > 0:
            return f": {base[:base_budget]}...; {note}"
        return f": {note[:limit]}"
    return f": {clean[:limit]}"


_RUN_HEADLINES: dict[tuple[str, str | None], str] = {
    ("succeeded", "refused"): "succeeded (result stood) but forced close was refused",
    ("succeeded", "still_running"): "succeeded (result stood) but processes are still running",
    ("succeeded", "not_observed"): "succeeded (result stood) but process exit was not observed",
    ("forced", "still_running"): "hit its limit and processes are still running",
    ("forced", "not_observed"): "hit its limit and process exit was not observed",
    ("failed", "refused"): "forced end was refused",
    ("failed", "still_running"): "failed and processes are still running",
    ("failed", "not_observed"): "failed and process exit was not observed",
    ("failed", "forced_close"): "failed and processes were ended by force",
}


def run_alert(run: JobRun) -> Alert | None:
    if run.state not in JOB_FAULT_STATES and run.end_kind not in ALERT_END_KINDS:
        return None
    when = _format_utc(run.ended_at if run.ended_at is not None else run.created_at)
    suffix = _reason_suffix(run.reason)
    slot = ""
    headline_tail = _RUN_HEADLINES.get((run.state, run.end_kind))
    if headline_tail is None:
        if run.state == "forced":
            headline_tail = "was ended by force"
        elif run.state == "missed":
            headline_tail = "missed a scheduled slot"
            if run.slot_minute is not None:
                slot = f" for slot {_format_utc(run.slot_minute * 60)}"
        else:
            headline_tail = "failed"
    text = f"job {run.job} {headline_tail} (run {run.run_id}){slot} at {when}{suffix}"
    return Alert(key=f"slimemold-job-{run.run_id}", text=text, through=0)


def _error_key(tag: str, job: str, error: str, *, hidden: str = "") -> str:
    material = f"{hidden}-{error}" if hidden else error
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    return f"slimemold-job-{tag}-{job}-{digest}"


def _error_text(job: str, label: str, error: str) -> str:
    return f"job {job} {label}: {printable(error)[: diag_alerts.TEXT_LIMIT]}"


def definition_error_key(job: str, error: str) -> str:
    return _error_key("def", job, error)


def trigger_error_key(job: str, error: str) -> str:
    return _error_key("trigger", job, error)


def item_error_key(job: str, item_id: str, error: str) -> str:
    return _error_key("item", job, error, hidden=f"{job}-{item_id}")


def availability_project_prefix(job: str, project: str) -> str:
    # The leading hyphen after "avail" keeps the pair's keys apart from a plain
    # job's own availability keys: a job name can never begin with one.
    tag = hashlib.sha256(json.dumps([job, project]).encode("utf-8")).hexdigest()[:16]
    return f"slimemold-job-avail--p{tag}-"


def availability_error_key(job: str, error: str, project: str | None = None) -> str:
    if project is None:
        return _error_key("avail", job, error)
    digest = hashlib.sha256(error.encode("utf-8")).hexdigest()[:16]
    return f"{availability_project_prefix(job, project)}{digest}"


def schedule_error_key(job: str, error: str) -> str:
    return _error_key("sched", job, error)


def definition_error_text(job: str, error: str) -> str:
    return _error_text(job, "definition error", error)


def trigger_error_text(job: str, error: str) -> str:
    return _error_text(job, "trigger error", error)


def item_error_text(job: str, item_id: str, error: str) -> str:
    return _error_text(job, f"rejected trigger item {item_id}", error)


def availability_error_text(job: str, error: str, project: str | None = None) -> str:
    if project is None:
        return _error_text(job, "availability error", error)
    return _error_text(job, f"availability error for project {project}", error)


def schedule_error_text(job: str, error: str) -> str:
    return _error_text(job, "schedule error", error)


def _log_alert_error(alert: Alert, status: str, exc: Exception) -> None:
    detail = str(exc) or type(exc).__name__
    body: dict[str, object] = {
        "event": "alert",
        "status": status,
        "key": alert.key,
        "error": detail,
    }
    print(render(body, time.time()), file=sys.stderr)


def _mark_emitted(state_dir: Path, *, run_id: str | None, error_key: str | None) -> None:
    if run_id is None and error_key is None:
        return
    with (
        contextlib.suppress(sqlite3.Error, OSError, ValueError),
        store.job_transaction(state_dir, initialize=False) as db,
    ):
        if run_id is not None:
            store.mark_alert_emitted(db, run_id)
        if error_key is not None:
            store.mark_error_alert_emitted(db, error_key)


def emit_immediate(  # noqa: PLR0913
    config_dir: Path,
    state_dir: Path,
    alert: Alert,
    *,
    env: Mapping[str, str],
    alert_command: object = None,
    run_id: str | None = None,
    error_key: str | None = None,
) -> bool:
    try:
        room = diag_alerts.load_room(config_dir / "alerts.toml")
    except (OSError, ValueError) as exc:
        _log_alert_error(alert, "error", exc)
        return False
    if room is None:
        return False
    try:
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with diag_alerts.lock(state_dir / "alerts.lock", wait=IMMEDIATE_LOCK_WAIT):
            diag_alerts.send(room, alert, env, command=alert_command)
    except diag_alerts.Retained as exc:
        _log_alert_error(alert, exc.status, exc)
        _mark_emitted(state_dir, run_id=run_id, error_key=error_key)
        return False
    except (
        RuntimeError,
        OSError,
        BlockingIOError,
        diag_alerts.SenderConfigurationError,
        subprocess.SubprocessError,
    ) as exc:
        _log_alert_error(alert, "error", exc)
        return False
    _mark_emitted(state_dir, run_id=run_id, error_key=error_key)
    return True


def _recent_faults(db: sqlite3.Connection, since: int) -> list[Alert]:
    found = [
        alert for run in store.recent_fault_runs(db, since) if (alert := run_alert(run)) is not None
    ]
    found.extend(Alert(err.key, err.text, 0) for err in store.recent_error_alerts(db, since))
    return found


def _append_unique(faults: list[Alert], candidates: list[Alert]) -> None:
    seen = {alert.key for alert in faults}
    for alert in candidates:
        if alert.key not in seen:
            faults.append(alert)
            seen.add(alert.key)


def _pending_items(
    pending_runs: list[JobRun], pending_errors: list[ErrorAlert]
) -> list[tuple[Alert, str | None, str | None]]:
    items: list[tuple[Alert, str | None, str | None]] = []
    for run in pending_runs:
        if (alert := run_alert(run)) is not None:
            items.append((alert, run.run_id, None))
    for error in pending_errors:
        items.append((Alert(error.key, error.text, 0), None, error.key))
    return items


def deliver_pending(  # noqa: PLR0913
    state_dir: Path,
    *,
    room: str,
    env: Mapping[str, str],
    alert_command: object,
    slots: int,
    deadline: float,
    faults: list[Alert],
    now: int,
) -> int:
    if not (state_dir / dispatch.NAME).exists(follow_symlinks=False):
        return slots
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        pending_runs = store.pending_run_alerts(db)
        pending_errors = store.pending_error_alerts(db)
        recent = _recent_faults(db, now - RECENT_FAULT_WINDOW)
    _append_unique(faults, recent)
    pending = _pending_items(pending_runs, pending_errors)
    if slots <= 0 or not pending:
        return slots
    delivered_alerts: list[Alert] = []
    for alert, run_id, error_key in pending:
        if slots <= 0:
            break
        timeout = deadline - time.monotonic() - diag_alerts.CLEANUP_TIMEOUT
        if timeout <= 0:
            break
        try:
            diag_alerts.send(room, alert, env, timeout=timeout, command=alert_command)
        except diag_alerts.Retained as exc:
            _log_alert_error(alert, exc.status, exc)
            _mark_emitted(state_dir, run_id=run_id, error_key=error_key)
            delivered_alerts.append(alert)
            slots -= 1
            continue
        except (
            RuntimeError,
            OSError,
            diag_alerts.SenderConfigurationError,
            subprocess.SubprocessError,
        ) as exc:
            _log_alert_error(alert, "error", exc)
            break
        _mark_emitted(state_dir, run_id=run_id, error_key=error_key)
        delivered_alerts.append(alert)
        slots -= 1
    _append_unique(faults, delivered_alerts)
    return slots


def emit_item_rejection(  # noqa: PLR0913
    config_dir: Path,
    state_dir: Path,
    *,
    job: str,
    item_id: str,
    error: str,
    run_id: str,
    alert_key: str,
    alert_text: str,
    inserted: bool,
    env: Mapping[str, str],
    alert_command: object = None,
    now: int | None = None,
) -> None:
    if not inserted:
        return
    at = int(time.time()) if now is None else now
    payload: Mapping[str, object] = {
        "job": job,
        "status": "error",
        "item": item_id,
        "error": error,
        "run_id": run_id,
        "at": at,
    }
    record_history_event(state_dir, "job-item-error", payload, at=at)
    emit_immediate(
        config_dir,
        state_dir,
        Alert(alert_key, alert_text, 0),
        env=env,
        alert_command=alert_command,
        error_key=alert_key,
    )


def runner_callbacks(
    config_dir: Path,
    state_dir: Path,
    env: Mapping[str, str],
    *,
    alert_command: object = None,
) -> tuple[Callable[[str, Mapping[str, object]], None], Callable[[JobRun], None]]:
    def on_event(event_name: str, payload: Mapping[str, object]) -> None:
        record_history_event(state_dir, event_name, payload)

    def on_terminal(run: JobRun) -> None:
        alert = run_alert(run)
        if alert is not None:
            emit_immediate(
                config_dir,
                state_dir,
                alert,
                env=env,
                alert_command=alert_command,
                run_id=run.run_id,
            )

    return on_event, on_terminal
