import fcntl
import json
import os
import sqlite3
import stat
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from slimemold.runtime.bounded_run import BudgetExpired, Deadline
from slimemold.runtime.events import Sink, stamp
from slimemold.runtime.store import contended
from slimemold.spores import (
    attempt_exit,
    attempt_finish,
    attempt_origin,
    attempt_origin_acceptance,
    attempt_origin_shutdown,
    dispatch_records,
    job_links,
    retirement_record,
    spore_checkout,
)
from slimemold.spores.dispatch import NAME, checked_id, table_exists, transaction

TABLE = "attempt_checkout_cleanups"
EVENT = "spore-checkout-cleanup"
SWEEP_LOCK = "checkout-cleanup.lock"
STEP_TIMEOUT = 30.0
POST_DEADLINE_TIMEOUT = 1.0
MAX_TRANSIENT_ATTEMPTS = 3
TRANSIENT_CLONE_PREFIX = "Git could not clone the configured spore repository."
TIMEOUT_REASON = "checking the spore checkout exceeded the clock tick time limit"
ACCEPTED_OUTCOMES = frozenset({"merged", "diagnosed"})
STANDARD_HARNESSES = ("codex", "pi", "claude")

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_checkout_cleanups (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    detail TEXT NOT NULL,
    reported_at INTEGER,
    attempts INTEGER NOT NULL DEFAULT 1,
    last_tried_at INTEGER NOT NULL
) STRICT
"""

CLEANUP_ERRORS = (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError)


class CleanupFn(Protocol):
    def __call__(
        self,
        directory: Path,
        attempt: str,
        env: Mapping[str, str],
        *,
        accepted: bool = False,
        deadline: Deadline | None = None,
    ) -> dict[str, str] | None: ...


@dataclass(frozen=True)
class PendingCleanup:
    attempt_id: str
    finish_receipt: str
    origin: bool
    already_exited: bool
    last_tried_at: int = 0


@dataclass(frozen=True)
class _CleanupContext:
    directory: Path
    env: Mapping[str, str]
    sink: Sink | None
    now: Callable[[], float]
    deadline: Deadline
    cleanup: CleanupFn
    error_log: Callable[[Exception], None] | None


@contextmanager
def _sweep_lock(directory: Path) -> Iterator[bool]:
    fd = os.open(
        directory / SWEEP_LOCK,
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise ValueError("checkout cleanup lock is not private")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def _report_outcome(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    outcome = parsed.get("outcome")
    return outcome if isinstance(outcome, str) and outcome in ACCEPTED_OUTCOMES else None


def _exclusion_filters(db: sqlite3.Connection) -> str:
    clauses: list[str] = []
    if table_exists(db, TABLE):
        clauses.append(
            f"AND NOT EXISTS (SELECT 1 FROM {TABLE} x "  # noqa: S608
            "WHERE x.attempt_id = c.attempt_id AND x.reported_at IS NOT NULL) "
        )
    clauses.extend(
        f"AND NOT EXISTS (SELECT 1 FROM {table} x WHERE x.attempt_id = c.attempt_id) "  # noqa: S608
        for table in ("attempt_drops", job_links.TABLE)
        if table_exists(db, table)
    )
    return "".join(clauses)


def _last_tried_join(db: sqlite3.Connection) -> tuple[str, str]:
    if not table_exists(db, TABLE):
        return "0", ""
    return (
        "COALESCE(cl.last_tried_at, 0)",
        f"LEFT JOIN {TABLE} cl ON cl.attempt_id = c.attempt_id ",
    )


def _standard_candidates(
    db: sqlite3.Connection, filters: str, tried_col: str, tried_join: str
) -> tuple[list[PendingCleanup], list[tuple[str, str]]]:
    required = (
        spore_checkout.TABLE,
        "attempt_shutdowns",
        "attempt_finishes",
        "attempt_acceptances",
        "attempt_launches",
        "attempts",
        "requests",
    )
    if not all(table_exists(db, table) for table in required):
        return [], []
    exited_expr = (
        "EXISTS (SELECT 1 FROM attempt_exits e WHERE e.finish_receipt = f.receipt)"
        if table_exists(db, "attempt_exits")
        else "0"
    )
    placeholders = ",".join("?" for _ in STANDARD_HARNESSES)
    sql = (
        f"SELECT c.attempt_id, a.receipt, r.project, r.task, r.lead, r.profile, r.brief, "  # noqa: S608
        f"f.receipt, f.report, acc.outcome, {exited_expr}, {tried_col} "
        "FROM attempt_checkouts c "
        "JOIN attempt_finishes f USING(attempt_id) "
        "JOIN attempt_shutdowns s ON s.finish_receipt = f.receipt "
        "JOIN attempt_acceptances acc USING(attempt_id) "
        "JOIN attempt_launches l USING(attempt_id) "
        "JOIN attempts a USING(attempt_id) "
        "JOIN requests r ON r.receipt = a.receipt "
        f"{tried_join}"
        f"WHERE c.state = 'ready' AND l.harness IN ({placeholders}) "
        "AND acc.lead = r.lead AND acc.outcome IN ('merged', 'diagnosed') "
        f"{filters}"
        "ORDER BY c.attempt_id ASC"
    )
    directory = dispatch_records.directory_for_connection(db)
    found: list[PendingCleanup] = []
    rejected: list[tuple[str, str]] = []
    for (
        attempt_id,
        req_receipt,
        project,
        task_name,
        lead,
        profile,
        brief,
        receipt,
        report,
        accepted_outcome,
        exited,
        last_tried,
    ) in db.execute(sql, STANDARD_HARNESSES):
        if _report_outcome(report) != accepted_outcome:
            continue
        if retirement_record.requested(db, attempt_id):
            continue
        try:
            checked_attempt = checked_id(attempt_id, "attempt ID")
            checked_receipt = checked_id(receipt, "finish receipt")
        except ValueError:
            continue
        try:
            if directory is not None:
                dispatch_records.verify_attempt(directory, checked_attempt, req_receipt)
                dispatch_records.verify_request(
                    directory,
                    req_receipt,
                    project=project,
                    task=task_name,
                    lead=lead,
                    profile=profile,
                    brief=brief,
                )
        except ValueError as exc:
            rejected.append((checked_attempt, str(exc)))
            continue
        found.append(
            PendingCleanup(checked_attempt, checked_receipt, False, bool(exited), int(last_tried))
        )
    return found, rejected


def _origin_candidates(
    db: sqlite3.Connection, filters: str, tried_col: str, tried_join: str
) -> tuple[list[PendingCleanup], list[tuple[str, str]]]:
    required = (
        spore_checkout.TABLE,
        "attempt_origin_shutdowns",
        "attempt_origin_finish_exchanges",
        "attempt_origin_starts",
        "attempts",
        "requests",
    )
    if not all(table_exists(db, table) for table in required):
        return [], []
    sql = (
        f"SELECT c.attempt_id, a.receipt, s.receipt, e.report, s.exited_at, "  # noqa: S608
        f"r.project, r.task, r.lead, r.profile, r.brief, {tried_col} "
        "FROM attempt_checkouts c "
        "JOIN attempt_origin_shutdowns s USING(attempt_id) "
        "JOIN attempt_origin_finish_exchanges e USING(attempt_id) "
        "JOIN attempt_origin_starts o USING(attempt_id) "
        "JOIN attempts a USING(attempt_id) "
        "JOIN requests r ON r.receipt = a.receipt "
        f"{tried_join}"
        "WHERE c.state = 'ready' AND s.kind = 'close' "
        "AND e.receipt = s.receipt AND e.report IS NOT NULL "
        "AND o.agent = 'spore-' || c.attempt_id AND o.harness = 'antigravity' "
        "AND o.launch_id = c.attempt_id AND o.failure IS NULL "
        f"{filters}"
        "ORDER BY c.attempt_id ASC"
    )
    directory = dispatch_records.directory_for_connection(db)
    found: list[PendingCleanup] = []
    rejected: list[tuple[str, str]] = []
    for (
        attempt_id,
        req_receipt,
        receipt,
        report,
        exited_at,
        project,
        task_name,
        lead,
        profile,
        brief,
        last_tried,
    ) in db.execute(sql):
        outcome = _report_outcome(report)
        if outcome is None or retirement_record.requested(db, attempt_id):
            continue
        try:
            checked_attempt = checked_id(attempt_id, "attempt ID")
            checked_receipt = checked_id(receipt, "finish receipt")
        except ValueError:
            continue
        try:
            if directory is not None:
                dispatch_records.verify_attempt(directory, checked_attempt, req_receipt)
                dispatch_records.verify_request(
                    directory,
                    req_receipt,
                    project=project,
                    task=task_name,
                    lead=lead,
                    profile=profile,
                    brief=brief,
                )
        except ValueError as exc:
            rejected.append((checked_attempt, str(exc)))
            continue
        try:
            task = attempt_finish.Task(checked_attempt, project, task_name, lead)
            accepted = attempt_origin_acceptance.prior_acceptance(db, task)
        except ValueError:
            continue
        if accepted is None or accepted[0] != outcome:
            continue
        found.append(
            PendingCleanup(
                checked_attempt, checked_receipt, True, exited_at is not None, int(last_tried)
            )
        )
    return found, rejected


def _collect_candidates(
    db: sqlite3.Connection,
) -> tuple[list[PendingCleanup], list[tuple[str, str]]]:
    if not table_exists(db, spore_checkout.TABLE):
        return [], []
    filters = _exclusion_filters(db)
    tried_col, tried_join = _last_tried_join(db)
    std_found, std_rejected = _standard_candidates(db, filters, tried_col, tried_join)
    org_found, org_rejected = _origin_candidates(db, filters, tried_col, tried_join)
    by_attempt: dict[str, PendingCleanup] = {}
    for item in (*std_found, *org_found):
        by_attempt.setdefault(item.attempt_id, item)
    rejected_by_attempt: dict[str, str] = {}
    for attempt_id, detail in (*std_rejected, *org_rejected):
        rejected_by_attempt.setdefault(attempt_id, detail)
    candidates = sorted(by_attempt.values(), key=lambda item: (item.last_tried_at, item.attempt_id))
    return candidates, sorted(rejected_by_attempt.items())


def _pending_candidates(db: sqlite3.Connection) -> list[PendingCleanup]:
    return _collect_candidates(db)[0]


def _is_contention(exc: BaseException) -> bool:
    return isinstance(exc, BlockingIOError) or (isinstance(exc, sqlite3.Error) and contended(exc))


def _is_transient_clone_failure(detail: str) -> bool:
    return detail.startswith(TRANSIENT_CLONE_PREFIX)


def _verify_origin_exit(directory: Path, item: PendingCleanup, deadline: Deadline) -> bool:
    with transaction(directory, initialize=False, read_only=True, timeout=deadline.left(5.0)) as db:
        row = db.execute(
            "SELECT exited_at FROM attempt_origin_shutdowns "
            "WHERE attempt_id=? AND receipt=? AND kind='close'",
            (item.attempt_id, item.finish_receipt),
        ).fetchone()
        if row is None:
            return False
        if row[0] is not None:
            return True
        witness = attempt_origin.saved_terminal(db, item.attempt_id)
    if witness is None:
        return False
    deadline.left(1.0)
    if not attempt_origin_shutdown.observe(witness).exited:
        return False
    with transaction(directory, initialize=False, timeout=deadline.left(5.0)) as db:
        still = db.execute(
            "SELECT 1 FROM attempt_origin_shutdowns "
            "WHERE attempt_id=? AND receipt=? AND kind='close'",
            (item.attempt_id, item.finish_receipt),
        ).fetchone()
        if still is None or attempt_origin.saved_terminal(db, item.attempt_id) != witness:
            return False
        attempt_origin_shutdown.save_exit(db, "close", item.finish_receipt)
    return True


def _clear_tracking(directory: Path, attempt_id: str) -> None:
    try:
        with transaction(directory, initialize=False, timeout=1.0) as db:
            if table_exists(db, TABLE):
                db.execute(
                    f"DELETE FROM {TABLE} WHERE attempt_id=?",  # noqa: S608
                    (attempt_id,),
                )
    except CLEANUP_ERRORS:
        return


def _record_refusal(
    ctx: _CleanupContext,
    attempt_id: str,
    detail: str,
    now_int: int,
    *,
    transient: bool,
) -> bool:
    with transaction(ctx.directory, initialize=False, timeout=ctx.deadline.left(5.0)) as db:
        db.execute(SCHEMA)
        existing = db.execute(
            f"SELECT reported_at, attempts FROM {TABLE} WHERE attempt_id=?",  # noqa: S608
            (attempt_id,),
        ).fetchone()
        if existing is not None and existing[0] is not None:
            return False
        next_attempts = (int(existing[1]) + 1) if existing is not None else 1
        terminal = (not transient) or next_attempts >= MAX_TRANSIENT_ATTEMPTS
        reported_at = now_int if terminal else None
        last_tried_at = max(1, now_int)
        if existing is None:
            db.execute(
                f"INSERT INTO {TABLE} (attempt_id, detail, reported_at, attempts, last_tried_at) "  # noqa: S608
                "VALUES (?, ?, ?, ?, ?)",
                (attempt_id, detail, reported_at, next_attempts, last_tried_at),
            )
        else:
            db.execute(
                f"UPDATE {TABLE} SET detail=?, reported_at=?, attempts=?, last_tried_at=? "  # noqa: S608
                "WHERE attempt_id=?",
                (detail, reported_at, next_attempts, last_tried_at, attempt_id),
            )
        return terminal


def _checkout_path(directory: Path, attempt_id: str, deadline: Deadline) -> str | None:
    try:
        with transaction(
            directory, initialize=False, read_only=True, timeout=deadline.left(5.0)
        ) as db:
            checkout = spore_checkout.recorded(db, attempt_id)
            return str(checkout.path) if checkout is not None else None
    except (BudgetExpired, *CLEANUP_ERRORS):
        return None


def _emit(
    sink: Sink | None, event: Mapping[str, object], now: Callable[[], float]
) -> dict[str, object]:
    stamped = stamp(dict(event), now())
    if sink is not None:
        sink.write(stamped)
    return stamped


def _post_deadline(deadline: Deadline) -> Deadline:
    return Deadline(deadline.monotonic() + POST_DEADLINE_TIMEOUT, deadline.monotonic)


def _report_refusal(
    ctx: _CleanupContext,
    attempt_id: str,
    path: str | None,
    detail: str,
    *,
    transient: bool = False,
) -> dict[str, object] | None:
    timestamp = ctx.now()
    write_ctx = (
        ctx
        if (ctx.deadline.at - ctx.deadline.monotonic()) >= POST_DEADLINE_TIMEOUT
        else replace(ctx, deadline=_post_deadline(ctx.deadline))
    )
    try:
        should_report = _record_refusal(
            write_ctx,
            attempt_id,
            detail,
            int(timestamp),
            transient=transient,
        )
    except BudgetExpired:
        return None
    except CLEANUP_ERRORS as exc:
        if (
            not write_ctx.deadline.expired()
            and not _is_contention(exc)
            and ctx.error_log is not None
        ):
            ctx.error_log(exc)
        return None
    if not should_report:
        return None
    resolved_path = (
        path if path is not None else _checkout_path(ctx.directory, attempt_id, write_ctx.deadline)
    )
    event: dict[str, object] = {
        "event": EVENT,
        "target": attempt_id,
        "attempt": attempt_id,
        "status": "retained",
        "reason": detail,
    }
    if resolved_path is not None:
        event["path"] = resolved_path
    return _emit(ctx.sink, event, lambda: timestamp)


def _report_timeout(ctx: _CleanupContext, attempt_id: str) -> dict[str, object] | None:
    write_ctx = replace(ctx, deadline=_post_deadline(ctx.deadline), error_log=None)
    return _report_refusal(write_ctx, attempt_id, None, TIMEOUT_REASON, transient=True)


def _handle_result(
    ctx: _CleanupContext, attempt_id: str, result: Mapping[str, str]
) -> dict[str, object] | None:
    path = result.get("path")
    if result.get("state") == "removed":
        _clear_tracking(ctx.directory, attempt_id)
        event: dict[str, object] = {
            "event": EVENT,
            "target": attempt_id,
            "attempt": attempt_id,
            "status": "removed",
        }
        if path is not None:
            event["path"] = path
        return _emit(ctx.sink, event, ctx.now)
    detail = result.get("detail") or "spore checkout could not be inspected or removed safely"
    return _report_refusal(
        ctx, attempt_id, path, detail, transient=_is_transient_clone_failure(detail)
    )


def _cleanup_verified(ctx: _CleanupContext, item: PendingCleanup) -> dict[str, object] | None:
    try:
        result = ctx.cleanup(
            ctx.directory,
            item.attempt_id,
            ctx.env,
            accepted=True,
            deadline=ctx.deadline,
        )
    except BudgetExpired:
        raise
    except CLEANUP_ERRORS as exc:
        if ctx.deadline.expired():
            raise BudgetExpired("checkout cleanup time budget expired") from None
        if _is_contention(exc):
            return None
        return _report_refusal(
            ctx,
            item.attempt_id,
            None,
            f"checkout cleanup could not be verified ({exc})",
        )
    return _handle_result(ctx, item.attempt_id, result) if result is not None else None


def _check_exited(ctx: _CleanupContext, item: PendingCleanup) -> bool:
    if item.already_exited or not item.origin:
        return item.already_exited
    try:
        return _verify_origin_exit(ctx.directory, item, ctx.deadline)
    except BudgetExpired:
        raise
    except CLEANUP_ERRORS:
        if ctx.deadline.expired():
            raise BudgetExpired("checkout cleanup time budget expired") from None
        return False


def _run_sweep(
    ctx: _CleanupContext, candidates: list[PendingCleanup], timeout: float
) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    prior_cleanup = False
    for item in candidates:
        if ctx.deadline.expired():
            break
        started = ctx.deadline.monotonic()
        had_full_budget = not prior_cleanup and (ctx.deadline.at - started) >= timeout / 2
        try:
            if not _check_exited(ctx, item):
                continue
            prior_cleanup = True
            event = _cleanup_verified(ctx, item)
        except BudgetExpired:
            if had_full_budget and (timeout_event := _report_timeout(ctx, item.attempt_id)):
                events.append(timeout_event)
            break
        if event is not None:
            events.append(event)
    return events


def cleanup_closed_checkouts(  # noqa: PLR0913
    directory: Path,
    env: Mapping[str, str],
    *,
    sink: Sink | None = None,
    now: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    timeout: float = STEP_TIMEOUT,
    cleanup: CleanupFn | None = None,
    error_log: Callable[[Exception], None] | None = None,
) -> list[dict[str, object]]:
    if timeout <= 0 or not (directory / NAME).exists(follow_symlinks=False):
        return []
    limit = Deadline(monotonic() + timeout, monotonic)
    try:
        with _sweep_lock(directory) as acquired:
            if not acquired:
                return []
            attempt_exit.verify_pending_closes(directory, limit)
            dispatch_records.ensure_backfilled(directory)
            with transaction(
                directory, initialize=False, read_only=True, timeout=limit.left(5.0)
            ) as db:
                candidates, rejected = _collect_candidates(db)
            ctx = _CleanupContext(
                directory,
                env,
                sink,
                now,
                limit,
                cleanup or spore_checkout.cleanup,
                error_log,
            )
            events: list[dict[str, object]] = []
            for attempt_id, detail in rejected:
                if limit.expired():
                    break
                if (event := _report_refusal(ctx, attempt_id, None, detail)) is not None:
                    events.append(event)
            events.extend(_run_sweep(ctx, candidates, timeout))
            return events
    except (FileNotFoundError, BudgetExpired):
        return []
    except CLEANUP_ERRORS as exc:
        if limit.expired():
            return []
        if not _is_contention(exc) and error_log is not None:
            error_log(exc)
        return []
