import json
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.events import Sink, stamp
from slimemold.runtime.store import contended
from slimemold.spores import (
    attempt_exit,
    attempt_finish,
    attempt_origin,
    attempt_origin_acceptance,
    attempt_origin_shutdown,
    job_links,
    retirement_record,
    spore_checkout,
)
from slimemold.spores.dispatch import NAME, checked_id, table_exists, transaction

TABLE = "attempt_checkout_cleanups"
EVENT = "spore-checkout-cleanup"
STEP_TIMEOUT = 30.0
MAX_TRANSIENT_ATTEMPTS = 3
TRANSIENT_CLONE_PREFIX = "Git could not clone the configured worker repository."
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

type CleanupFn = Callable[..., dict[str, str] | None]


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
    cleanup: CleanupFn
    error_log: Callable[[Exception], None] | None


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
) -> list[PendingCleanup]:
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
        return []
    exited_expr = (
        "EXISTS (SELECT 1 FROM attempt_exits e WHERE e.finish_receipt = f.receipt)"
        if table_exists(db, "attempt_exits")
        else "0"
    )
    placeholders = ",".join("?" for _ in STANDARD_HARNESSES)
    sql = (
        f"SELECT c.attempt_id, f.receipt, f.report, acc.outcome, {exited_expr}, {tried_col} "  # noqa: S608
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
    found: list[PendingCleanup] = []
    for attempt_id, receipt, report, accepted_outcome, exited, last_tried in db.execute(
        sql, STANDARD_HARNESSES
    ):
        if _report_outcome(report) != accepted_outcome:
            continue
        if retirement_record.requested(db, attempt_id):
            continue
        try:
            checked_attempt = checked_id(attempt_id, "attempt ID")
            checked_receipt = checked_id(receipt, "finish receipt")
        except ValueError:
            continue
        found.append(
            PendingCleanup(checked_attempt, checked_receipt, False, bool(exited), int(last_tried))
        )
    return found


def _origin_candidates(
    db: sqlite3.Connection, filters: str, tried_col: str, tried_join: str
) -> list[PendingCleanup]:
    required = (
        spore_checkout.TABLE,
        "attempt_origin_shutdowns",
        "attempt_origin_finish_exchanges",
        "attempt_origin_starts",
        "attempts",
        "requests",
    )
    if not all(table_exists(db, table) for table in required):
        return []
    sql = (
        f"SELECT c.attempt_id, s.receipt, e.report, s.exited_at, "  # noqa: S608
        f"r.project, r.task, r.lead, {tried_col} "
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
    found: list[PendingCleanup] = []
    for (
        attempt_id,
        receipt,
        report,
        exited_at,
        project,
        task_name,
        lead,
        last_tried,
    ) in db.execute(sql):
        outcome = _report_outcome(report)
        if outcome is None or retirement_record.requested(db, attempt_id):
            continue
        try:
            checked_attempt = checked_id(attempt_id, "attempt ID")
            checked_receipt = checked_id(receipt, "finish receipt")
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
    return found


def _pending_candidates(db: sqlite3.Connection) -> list[PendingCleanup]:
    if not table_exists(db, spore_checkout.TABLE):
        return []
    filters = _exclusion_filters(db)
    tried_col, tried_join = _last_tried_join(db)
    by_attempt: dict[str, PendingCleanup] = {}
    for item in (
        *_standard_candidates(db, filters, tried_col, tried_join),
        *_origin_candidates(db, filters, tried_col, tried_join),
    ):
        by_attempt.setdefault(item.attempt_id, item)
    return sorted(by_attempt.values(), key=lambda item: (item.last_tried_at, item.attempt_id))


def _is_contention(exc: BaseException) -> bool:
    return isinstance(exc, BlockingIOError) or (isinstance(exc, sqlite3.Error) and contended(exc))


def _is_transient_clone_failure(detail: str) -> bool:
    return detail.startswith(TRANSIENT_CLONE_PREFIX)


def _verify_origin_exit(directory: Path, item: PendingCleanup) -> bool:
    with transaction(directory, initialize=False, read_only=True) as db:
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
    if not attempt_origin_shutdown.observe(witness).exited:
        return False
    with transaction(directory, initialize=False) as db:
        still = db.execute(
            "SELECT 1 FROM attempt_origin_shutdowns "
            "WHERE attempt_id=? AND receipt=? AND kind='close'",
            (item.attempt_id, item.finish_receipt),
        ).fetchone()
        if still is None or attempt_origin.saved_terminal(db, item.attempt_id) != witness:
            return False
        attempt_origin_shutdown.save_exit(db, "close", item.finish_receipt)
    return True


def _verify_exit(directory: Path, item: PendingCleanup) -> bool:
    if item.already_exited:
        return True
    if item.origin:
        return _verify_origin_exit(directory, item)
    return attempt_exit.verify_exit(directory, item.finish_receipt).exited


def _clear_tracking(directory: Path, attempt_id: str) -> None:
    try:
        with transaction(directory, initialize=False) as db:
            if table_exists(db, TABLE):
                db.execute(
                    f"DELETE FROM {TABLE} WHERE attempt_id=?",  # noqa: S608
                    (attempt_id,),
                )
    except CLEANUP_ERRORS:
        return


def _record_refusal(
    directory: Path, attempt_id: str, detail: str, now_int: int, *, transient: bool
) -> bool:
    with transaction(directory, initialize=False) as db:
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
        if existing is None:
            db.execute(
                f"INSERT INTO {TABLE} (attempt_id, detail, reported_at, attempts, last_tried_at) "  # noqa: S608
                "VALUES (?, ?, ?, ?, ?)",
                (attempt_id, detail, reported_at, next_attempts, now_int),
            )
        else:
            db.execute(
                f"UPDATE {TABLE} SET detail=?, reported_at=?, attempts=?, last_tried_at=? "  # noqa: S608
                "WHERE attempt_id=?",
                (detail, reported_at, next_attempts, now_int, attempt_id),
            )
        return terminal


def _checkout_path(directory: Path, attempt_id: str) -> str | None:
    try:
        with transaction(directory, initialize=False, read_only=True) as db:
            checkout = spore_checkout.recorded(db, attempt_id)
            return str(checkout.path) if checkout is not None else None
    except CLEANUP_ERRORS:
        return None


def _emit(
    sink: Sink | None, event: Mapping[str, object], now: Callable[[], float]
) -> dict[str, object]:
    stamped = stamp(dict(event), now())
    if sink is not None:
        sink.write(stamped)
    return stamped


def _report_refusal(
    ctx: _CleanupContext,
    attempt_id: str,
    path: str | None,
    detail: str,
    *,
    transient: bool = False,
) -> dict[str, object] | None:
    timestamp = ctx.now()
    try:
        should_report = _record_refusal(
            ctx.directory, attempt_id, detail, int(timestamp), transient=transient
        )
    except CLEANUP_ERRORS as exc:
        if not _is_contention(exc) and ctx.error_log is not None:
            ctx.error_log(exc)
        return None
    if not should_report:
        return None
    event: dict[str, object] = {
        "event": EVENT,
        "target": attempt_id,
        "attempt": attempt_id,
        "status": "retained",
        "reason": detail,
    }
    if path is not None:
        event["path"] = path
    return _emit(ctx.sink, event, lambda: timestamp)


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
    detail = result.get("detail") or "worker checkout could not be inspected or removed safely"
    return _report_refusal(
        ctx, attempt_id, path, detail, transient=_is_transient_clone_failure(detail)
    )


def _cleanup_one(ctx: _CleanupContext, item: PendingCleanup) -> dict[str, object] | None:
    try:
        if not _verify_exit(ctx.directory, item):
            return None
    except CLEANUP_ERRORS:
        return None
    try:
        result = ctx.cleanup(ctx.directory, item.attempt_id, ctx.env, accepted=True)
    except CLEANUP_ERRORS as exc:
        if _is_contention(exc):
            return None
        return _report_refusal(
            ctx,
            item.attempt_id,
            _checkout_path(ctx.directory, item.attempt_id),
            f"checkout cleanup could not be verified ({exc})",
        )
    return _handle_result(ctx, item.attempt_id, result) if result is not None else None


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
    deadline = monotonic() + timeout
    try:
        with transaction(directory, initialize=False, read_only=True) as db:
            candidates = _pending_candidates(db)
    except FileNotFoundError:
        return []
    except CLEANUP_ERRORS as exc:
        if not _is_contention(exc) and error_log is not None:
            error_log(exc)
        return []
    ctx = _CleanupContext(directory, env, sink, now, cleanup or spore_checkout.cleanup, error_log)
    events: list[dict[str, object]] = []
    for item in candidates:
        if monotonic() >= deadline:
            break
        event = _cleanup_one(ctx, item)
        if event is not None:
            events.append(event)
    return events
