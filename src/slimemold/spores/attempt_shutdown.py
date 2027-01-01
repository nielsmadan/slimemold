import re
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from os import getpid
from pathlib import Path
from typing import Literal

from slimemold.runtime.leftover_sessions import Generation
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import failed_start, job_links, retirement_record
from slimemold.spores.attempt_exit import has_request_time, verify_exit
from slimemold.spores.attempt_members import PinnedLaunch, stored
from slimemold.spores.attempt_pulls import exists
from slimemold.spores.attempt_readiness import local_rows, report_problems
from slimemold.spores.dispatch import checked_id, transaction
from slimemold.spores.dispatch_observation import read_report, report_environment

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_shutdowns (
    finish_receipt TEXT PRIMARY KEY REFERENCES attempt_finishes(receipt),
    accepted INTEGER NOT NULL DEFAULT 0 CHECK (accepted IN (0,1))
) STRICT
"""

type ShutdownState = Literal["requested", "accepted", "exited"]


def close_spore(directory: Path, finish_receipt: str, caller: Callable[[], str]) -> ShutdownState:
    checked_id(finish_receipt, "finish receipt")
    lead = caller()
    with transaction(directory, initialize=False, read_only=True) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='attempt_finishes'"
        ).fetchone():
            raise ValueError("unknown dispatch finish receipt")
        finished = db.execute(
            "SELECT a.attempt_id, q.lead FROM attempt_finishes f "
            "JOIN attempts a USING(attempt_id) JOIN requests q ON q.receipt=a.receipt "
            "WHERE f.receipt=?",
            (finish_receipt,),
        ).fetchone()
        if finished is None:
            raise ValueError("unknown dispatch finish receipt")
        attempt_id, owner = finished
        is_job = job_links.link_for_attempt(db, attempt_id) is not None
        launch_row = (
            db.execute(
                "SELECT harness FROM attempt_launches WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
            if not is_job and exists(db, "attempt_launches")
            else None
        )
    if is_job:
        raise ValueError("job attempts cannot be closed with spore close")
    if launch_row is None:
        raise ValueError("unknown dispatch finish receipt")
    harness = launch_row[0]
    if owner != lead:
        raise ValueError("only the dispatching lead can close this receipt")
    if harness not in ("codex", "pi", "claude"):
        raise ValueError("spore close requires a supported harness")

    if verify_exit(directory, finish_receipt).exited:
        return "exited"
    with transaction(directory, initialize=False) as db:
        if db.execute(
            "SELECT 1 FROM attempt_exits WHERE finish_receipt=?", (finish_receipt,)
        ).fetchone():
            return "exited"
        if caller() != lead:
            raise ValueError("the calling lead changed while waiting to close this receipt")
        db.execute(SCHEMA)
        if not has_request_time(db):
            db.execute("ALTER TABLE attempt_shutdowns ADD COLUMN requested_at INTEGER")
        db.execute(
            "INSERT INTO attempt_shutdowns(finish_receipt, requested_at) VALUES (?, ?) "
            "ON CONFLICT(finish_receipt) DO NOTHING",
            (finish_receipt, int(time.time())),
        )
        accepted = db.execute(
            "SELECT accepted FROM attempt_shutdowns WHERE finish_receipt=?", (finish_receipt,)
        ).fetchone()[0]
        return "accepted" if accepted else "requested"


@dataclass(frozen=True)
class PendingClose:
    receipt: str
    session: str
    owner: Generation
    launch: PinnedLaunch
    retirement: bool = False
    failed: bool = False


FINISH_PENDING = (
    "SELECT f.attempt_id,s.finish_receipt,r.session,p.started_at FROM attempt_shutdowns s "
    "JOIN attempt_finishes f ON f.receipt=s.finish_receipt "
    "JOIN attempt_readiness r USING(attempt_id) JOIN attempt_processes p USING(attempt_id) "
    "WHERE s.accepted=0 AND p.pid=? AND p.part='owner' AND p.role IN ('pi','codex-server','claude') "
    "AND r.delivered=1 AND r.answered=1 AND r.failure IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM attempt_exits e WHERE e.finish_receipt=s.finish_receipt)"
)

RETIRE_PENDING = (
    "SELECT s.attempt_id,s.receipt,s.session,p.started_at FROM {records} s "
    "JOIN attempt_readiness r USING(attempt_id) JOIN attempt_processes p USING(attempt_id) "
    "WHERE s.queued_at IS NULL AND s.exited_at IS NULL AND p.pid=? "
    "AND p.part='owner' AND ((s.harness='pi' AND p.role='pi') "
    "OR (s.harness='codex' AND p.role='codex-server') OR (s.harness='claude' AND p.role='claude')) "
    "AND r.session=s.session "
    "AND r.delivered=1 AND r.answered=1 AND r.failure IS NULL"
)


FAILED_PENDING = (
    "SELECT s.attempt_id,s.receipt,s.session,p.started_at FROM attempt_failed_start_retirements s "
    "JOIN attempt_processes p USING(attempt_id) WHERE s.queued_at IS NULL AND s.exited_at IS NULL "
    "AND p.pid=? AND p.part='owner' AND p.role=s.harness AND s.harness IN ('pi','claude')"
)


def pending(
    db: sqlite3.Connection,
    pid: int,
    start: int | None = None,
    *,
    include_retirements: bool = False,
) -> list[PendingClose]:
    sources = [(FINISH_PENDING, False, False)] if exists(db, "attempt_shutdowns") else []
    if include_retirements and (records := retirement_record.source(db)):
        sources.append((RETIRE_PENDING.format(records=records), True, False))
    if include_retirements and exists(db, failed_start.TABLE):
        sources.append((FAILED_PENDING, True, True))
    suffix, args = ("", (pid,)) if start is None else (" AND p.started_at=?", (pid, start))
    waiting = []
    for sql, retirement, failed in sources:
        for attempt, receipt, sid, stamp in db.execute(sql + suffix, args):
            launch = stored(db, attempt)
            if launch is None or not sid:
                continue
            if failed:
                pinned = db.execute(
                    "SELECT harness,launch FROM attempt_failed_start_retirements WHERE receipt=?",
                    (receipt,),
                ).fetchone()
                if pinned != (launch.key[1], failed_start.signature(launch)) or (
                    failed_start.session_for(db, attempt, launch) != sid
                ):
                    raise ValueError("the failed-start retirement target changed")
            waiting.append(
                PendingClose(
                    checked_id(receipt, "retirement receipt" if retirement else "finish receipt"),
                    sid,
                    Generation(pid, stamp),
                    launch,
                    retirement,
                    failed,
                )
            )
    return waiting


def still_pending(
    db: sqlite3.Connection, request: PendingClose, *, include_retirements: bool = False
) -> bool:
    return pending(
        db, request.owner.pid, request.owner.started_at, include_retirements=include_retirements
    ) == [request]


def mark_accepted(db: sqlite3.Connection, receipt: str) -> None:
    db.execute("UPDATE attempt_shutdowns SET accepted=1 WHERE finish_receipt=?", (receipt,))


def record_queued(db: sqlite3.Connection, request: PendingClose) -> None:
    if request.retirement:
        table = (
            failed_start.TABLE
            if request.failed
            else retirement_record.TABLES[request.launch.key[1]]
        )
        db.execute(
            f"UPDATE {table} SET queued_at=? WHERE receipt=?",  # noqa: S608
            (int(time.time()), request.receipt),
        )
    else:
        mark_accepted(db, request.receipt)


def confirm_queued_shutdown(directory: Path, request: PendingClose) -> None:
    if request.owner.pid != getpid():
        raise ValueError("a different owner queued the close")
    with transaction(directory, initialize=False, exclusive=True, timeout=0) as db:
        if still_pending(db, request, include_retirements=request.retirement):
            record_queued(db, request)


def accept_pinned_shutdown(
    directory: Path,
    observes: Callable[[PendingClose], bool],
    request_close: Callable[[PendingClose], None],
    *,
    owner: Generation,
) -> str | None:
    if owner.pid != getpid():
        return None
    try:
        with transaction(directory, initialize=False, read_only=True, timeout=0) as db:
            waiting = pending(db, owner.pid, owner.started_at, include_retirements=True)
        if len(waiting) != 1 or not observes(request := waiting[0]):
            return None
        with transaction(directory, initialize=False, exclusive=True, timeout=0) as db:
            if not still_pending(db, request, include_retirements=True):
                return None
            request_close(request)
            record_queued(db, request)
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
            raise
        return None
    return request.receipt


REPORT_SECONDS = 5.0
MAX_WAIT_IDS = 10
WAIT_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")


def _wait_count(activity: Mapping[str, object], key: str) -> int | None:
    if key not in activity:
        return 0
    value = activity[key]
    return value if type(value) is int and value >= 0 else None


def _wait_ids(activity: Mapping[str, object], key: str) -> list[str] | None:
    if key not in activity:
        return []
    raw = activity[key]
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        return None
    return [item for item in raw if WAIT_ID_PATTERN.fullmatch(item) is not None]


def _claude_wait_detail(activity: Mapping[str, object]) -> str | None:
    tasks = _wait_count(activity, "backgroundTasks")
    wakeups = _wait_count(activity, "scheduledWakeups")
    task_ids = _wait_ids(activity, "backgroundTaskIds")
    wakeup_ids = _wait_ids(activity, "scheduledWakeupIds")
    if tasks is None or wakeups is None or task_ids is None or wakeup_ids is None:
        return None
    if tasks == 0 and wakeups == 0:
        return None
    parts = []
    names: list[str] = []
    if tasks > 0:
        parts.append(f"{tasks} background {'task' if tasks == 1 else 'tasks'}")
        names.extend(task_ids[:tasks])
    if wakeups > 0:
        parts.append(f"{wakeups} scheduled {'wakeup' if wakeups == 1 else 'wakeups'}")
        names.extend(wakeup_ids[:wakeups])
    unique_names = list(dict.fromkeys(names))[:MAX_WAIT_IDS]
    label = " and ".join(parts)
    return f"waits for {label}: {', '.join(unique_names)}" if unique_names else f"waits for {label}"


def session_gap(row: JSON, harness: str) -> str | None:
    if harness not in ("claude", "pi"):
        return None
    phase = row.get("phase")
    if phase == "working":
        return "HooklineSinker reports the worker's turn is still running"
    activity = row.get("activity")
    if (
        phase != "idle"
        or not isinstance(activity, dict)
        or type(subagents := activity.get("subagents")) is not int
        or subagents < 0
    ):
        return None
    if subagents > 0:
        return "HooklineSinker reports the worker has subagents running"
    if harness == "claude":
        detail = _claude_wait_detail(activity)
        return (
            f"HooklineSinker reports the worker is idle; its host {detail}"
            if detail is not None
            else (
                "HooklineSinker reports the worker is idle; its host closes it after Claude's idle "
                "notice, about 60 seconds after the last turn ended, and not while background tasks "
                "or scheduled wakeups are left"
            )
        )
    return (
        "HooklineSinker reports the worker is idle and its adapter has not taken the request yet; "
        "retry the same command"
    )


def report_gap(report: JSON, session: str, harness: str = "codex") -> str | None:
    if report_problems(report):
        return (
            None
            if harness == "pi"
            else "HooklineSinker's session report has problems, "
            "and the worker's host cannot close until it is clean"
        )
    matches = [row for row in local_rows(report, harness) if row["session"]["id"] == session]
    if not matches:
        return (
            None
            if harness == "pi"
            else "HooklineSinker has no record of the worker's session, "
            "and the worker's host cannot close without one"
        )
    return session_gap(matches[0], harness)


def close_gap(directory: Path, reference: str, env: Mapping[str, str]) -> str | None:
    # `reference` is an attempt ID or its finish receipt.
    try:
        with transaction(directory, initialize=False, read_only=True) as db:
            row = db.execute(
                "SELECT r.session, l.harness "
                "FROM attempt_readiness r JOIN attempt_launches l USING(attempt_id) "
                "LEFT JOIN attempt_finishes f USING(attempt_id) "
                "WHERE l.harness IN ('codex', 'claude', 'pi') AND ? IN (r.attempt_id, f.receipt)",
                (reference,),
            ).fetchone()
    except (OSError, sqlite3.Error, ValueError):
        return None
    if row is None or not isinstance(row[0], str) or not isinstance(row[1], str):
        return None
    session, harness = row
    deadline = time.monotonic() + REPORT_SECONDS
    try:
        report = read_report(
            ("hooklinesinker", "sessions", "--json"),
            report_environment(env),
            lambda: max(0.0, deadline - time.monotonic()),
        )
        return report_gap(report, session, harness)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RecursionError):
        return (
            None
            if harness == "pi"
            else "HooklineSinker's session report cannot be read, "
            "and the worker's host cannot close without it"
        )
