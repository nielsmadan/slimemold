import os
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
from slimemold.spores import (
    attempt_opencode,
    failed_start,
    job_links,
    opencode_control,
    retirement_record,
)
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


@dataclass(frozen=True)
class _OpenCodeCloseTarget:
    attempt_id: str
    finish_receipt: str
    start: attempt_opencode.Start
    witness: attempt_opencode.TerminalWitness | None
    lead: str


def _record_opencode_close_exit(
    directory: Path, target: _OpenCodeCloseTarget, caller: Callable[[], str]
) -> None:
    if caller() != target.lead:
        raise ValueError("the calling lead changed before recording exit")
    with transaction(directory, initialize=False) as db:
        if (
            attempt_opencode.stored(db, target.attempt_id) != target.start
            or attempt_opencode.stored_witness(db, target.attempt_id) != target.witness
            or attempt_opencode.finish_attempt_for_receipt(db, target.finish_receipt)
            != target.attempt_id
        ):
            raise ValueError("the OpenCode close target changed before recording exit")
        db.execute(
            "UPDATE attempt_opencode_shutdowns SET exited_at=? "
            "WHERE finish_receipt=? AND exited_at IS NULL",
            (int(time.time()), target.finish_receipt),
        )


def _submit_opencode_close(  # noqa: PLR0913
    directory: Path,
    target: _OpenCodeCloseTarget,
    session: str,
    caller: Callable[[], str],
    *,
    runtime_env: Mapping[str, str],
    call: Callable[[tuple[str, ...]], JSON] | None,
    on_refusal: Callable[[str], None] | None,
) -> tuple[str, bool]:
    assert target.witness is not None  # noqa: S101
    claimed = False

    def claim() -> str | None:
        nonlocal claimed
        if caller() != target.lead:
            return "the calling lead changed before closing the worker"
        with transaction(directory, initialize=False, timeout=0.5) as db:
            if (
                attempt_opencode.stored(db, target.attempt_id) != target.start
                or attempt_opencode.stored_witness(db, target.attempt_id) != target.witness
                or attempt_opencode.finish_attempt_for_receipt(db, target.finish_receipt)
                != target.attempt_id
            ):
                return "the OpenCode close target changed; retry"
            changed = db.execute(
                "UPDATE attempt_opencode_shutdowns SET submission='submitting' "
                "WHERE finish_receipt=? AND submission='pending' AND exited_at IS NULL",
                (target.finish_receipt,),
            ).rowcount
            if changed == 1:
                claimed = True
                return None
            return "another controller is already closing this worker"

    outcome = opencode_control.request_quit(
        target.start,
        target.witness,
        runtime_env,
        time.monotonic() + opencode_control.SEND_SECONDS,
        mode="idle",
        busy=lambda: opencode_control.opencode_busy_reason(
            target.attempt_id, target.start, session, runtime_env, call=call
        ),
        claim=claim,
    )
    with transaction(directory, initialize=False) as db:
        if claimed and outcome.refused is None:
            db.execute(
                "UPDATE attempt_opencode_shutdowns SET submission='submitted' "
                "WHERE finish_receipt=? AND submission='submitting'",
                (target.finish_receipt,),
            )
            submission, sent_now = "submitted", True
        elif claimed and not outcome.exit_started:
            db.execute(
                "UPDATE attempt_opencode_shutdowns SET submission='pending' "
                "WHERE finish_receipt=? AND submission='submitting'",
                (target.finish_receipt,),
            )
            submission, sent_now = "pending", False
        elif claimed:
            submission, sent_now = "submitting", True
        else:
            row = db.execute(
                "SELECT submission FROM attempt_opencode_shutdowns WHERE finish_receipt=?",
                (target.finish_receipt,),
            ).fetchone()
            submission = str(row[0]) if row is not None else "pending"
            sent_now = False
    if outcome.refused is not None and on_refusal is not None:
        on_refusal(outcome.refused)
    return submission, sent_now


def _close_opencode(  # noqa: PLR0913
    directory: Path,
    attempt_id: str,
    finish_receipt: str,
    lead: str,
    caller: Callable[[], str],
    *,
    env: Mapping[str, str] | None,
    call: Callable[[tuple[str, ...]], JSON] | None,
    on_refusal: Callable[[str], None] | None,
) -> ShutdownState:
    with transaction(directory, initialize=False) as db:
        retirement_record.require_not_retired(db, attempt_id)
        if caller() != lead:
            raise ValueError("the calling lead changed while waiting to close this receipt")
        start = attempt_opencode.stored(db, attempt_id)
        ready = attempt_opencode.ready_row(db, attempt_id)
        witness = attempt_opencode.stored_witness(db, attempt_id)
        if start is None or ready is None:
            raise ValueError("finished OpenCode attempt has no ready launch")
        session = ready[3]
        db.execute(attempt_opencode.SHUTDOWNS_SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode_shutdowns(finish_receipt, requested_at) VALUES (?, ?) "
            "ON CONFLICT(finish_receipt) DO NOTHING",
            (finish_receipt, int(time.time())),
        )
        submission, exited_at = db.execute(
            "SELECT submission, exited_at FROM attempt_opencode_shutdowns WHERE finish_receipt=?",
            (finish_receipt,),
        ).fetchone()
    if exited_at is not None:
        return "exited"
    target = _OpenCodeCloseTarget(attempt_id, finish_receipt, start, witness, lead)
    if not opencode_control.live_generations(start):
        if witness is not None:
            opencode_control.cleanup_socket(witness)
        _record_opencode_close_exit(directory, target, caller)
        return "exited"
    if witness is None:
        if on_refusal is not None:
            on_refusal(opencode_control.NO_WITNESS)
        return "accepted" if submission in ("submitting", "submitted") else "requested"
    sent_now = False
    if submission == "pending":
        submission, sent_now = _submit_opencode_close(
            directory,
            target,
            session,
            caller,
            runtime_env=os.environ if env is None else env,
            call=call,
            on_refusal=on_refusal,
        )
    timeout = opencode_control.EXIT_SECONDS if sent_now else 0.0
    if not opencode_control.wait_for_exit(start, witness, timeout):
        _record_opencode_close_exit(directory, target, caller)
        return "exited"
    return "accepted" if submission in ("submitting", "submitted") else "requested"


def _resolve_close_target(
    db: sqlite3.Connection, finish_receipt: str
) -> tuple[str, str, str, bool]:
    oc_attempt = attempt_opencode.finish_attempt_for_receipt(db, finish_receipt)
    finished = (
        db.execute(
            "SELECT a.attempt_id, q.lead FROM attempt_finishes f "
            "JOIN attempts a USING(attempt_id) JOIN requests q ON q.receipt=a.receipt "
            "WHERE f.receipt=?",
            (finish_receipt,),
        ).fetchone()
        if exists(db, "attempt_finishes")
        else None
    )
    if oc_attempt is not None and finished is not None:
        raise ValueError("finish receipt identifies more than one attempt")
    if oc_attempt is not None:
        owner_row = db.execute(
            "SELECT q.lead FROM attempts a JOIN requests q ON q.receipt=a.receipt "
            "WHERE a.attempt_id=?",
            (oc_attempt,),
        ).fetchone()
        if owner_row is None:
            raise ValueError("unknown dispatch finish receipt")
        return (
            oc_attempt,
            owner_row[0],
            "opencode",
            job_links.link_for_attempt(db, oc_attempt) is not None,
        )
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
    if not is_job and launch_row is None:
        raise ValueError("unknown dispatch finish receipt")
    return attempt_id, owner, (launch_row[0] if launch_row is not None else ""), is_job


def close_spore(  # noqa: PLR0913
    directory: Path,
    finish_receipt: str,
    caller: Callable[[], str],
    *,
    env: Mapping[str, str] | None = None,
    call: Callable[[tuple[str, ...]], JSON] | None = None,
    on_refusal: Callable[[str], None] | None = None,
) -> ShutdownState:
    checked_id(finish_receipt, "finish receipt")
    lead = caller()
    with transaction(directory, initialize=False, read_only=True) as db:
        attempt_id, owner, harness, is_job = _resolve_close_target(db, finish_receipt)
    if is_job:
        raise ValueError("job attempts cannot be closed with spore close")
    if owner != lead:
        raise ValueError("only the dispatching lead can close this receipt")
    if harness == "opencode":
        return _close_opencode(
            directory,
            attempt_id,
            finish_receipt,
            lead,
            caller,
            env=env,
            call=call,
            on_refusal=on_refusal,
        )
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


SUBMITTING_GAP = (
    "a quit may already have been sent; if the worker stays open, exit it manually and retry"
)


def _opencode_gap(db: sqlite3.Connection, reference: str, env: Mapping[str, str]) -> str | None:
    attempt_from_receipt = attempt_opencode.finish_attempt_for_receipt(db, reference)
    attempt = attempt_from_receipt or (
        reference if attempt_opencode.stored(db, reference) is not None else None
    )
    start = attempt_opencode.stored(db, attempt) if attempt is not None else None
    if attempt is None or start is None:
        return None
    if attempt_opencode.stored_witness(db, attempt) is None:
        return opencode_control.NO_WITNESS
    if attempt_from_receipt is not None:
        return _opencode_finish_gap(db, attempt, reference, start, env)
    return _opencode_retire_gap(db, attempt, start, env)


def _opencode_finish_gap(
    db: sqlite3.Connection,
    attempt: str,
    receipt: str,
    start: attempt_opencode.Start,
    env: Mapping[str, str],
) -> str | None:
    ready = attempt_opencode.ready_row(db, attempt)
    sub = (
        db.execute(
            "SELECT submission FROM attempt_opencode_shutdowns WHERE finish_receipt=?",
            (receipt,),
        ).fetchone()
        if exists(db, attempt_opencode.SHUTDOWNS_TABLE)
        else None
    )
    if sub is not None and sub[0] == "submitting":
        return SUBMITTING_GAP
    return opencode_control.opencode_busy_reason(attempt, start, ready[3], env) if ready else None


def _opencode_retire_gap(
    db: sqlite3.Connection,
    attempt: str,
    start: attempt_opencode.Start,
    env: Mapping[str, str],
) -> str | None:
    row = (
        db.execute(
            "SELECT session, failed, submission FROM attempt_opencode_retirements WHERE attempt_id=?",
            (attempt,),
        ).fetchone()
        if exists(db, attempt_opencode.RETIREMENTS_TABLE)
        else None
    )
    if row is None:
        return None
    session, failed, submission = row
    if submission == "submitting":
        return SUBMITTING_GAP
    if not failed and isinstance(session, str):
        return opencode_control.opencode_busy_reason(attempt, start, session, env)
    return None


def close_gap(directory: Path, reference: str, env: Mapping[str, str]) -> str | None:
    # `reference` is an attempt ID or its finish receipt.
    try:
        with transaction(directory, initialize=False, read_only=True) as db:
            if (oc_gap := _opencode_gap(db, reference, env)) is not None:
                return oc_gap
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
