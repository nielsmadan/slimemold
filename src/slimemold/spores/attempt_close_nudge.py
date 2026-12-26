import sqlite3
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from slimemold.scheduler.clock_io import ServiceError
from slimemold.spores import attempt_receipt, attempt_start_notice
from slimemold.spores.attempt_readiness import Call
from slimemold.spores.attempt_start_notice import PinnedRejectedError
from slimemold.spores.dispatch import NAME, checked_id, table_exists, transaction

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_close_nudges (
    finish_receipt TEXT PRIMARY KEY REFERENCES attempt_finishes(receipt),
    first_seen_at INTEGER NOT NULL,
    sent_at INTEGER,
    message_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_tried_at INTEGER
) STRICT
"""

SUPPORTED_HARNESSES = frozenset({"claude"})
WAIT_SECONDS = 600
MAX_ATTEMPTS = 3
STEP_TIMEOUT = 30.0
SENDER = "slimemold-clock"
NUDGE_BODY = "This session has finished and a close was requested. Do nothing and end this turn."

TRANSIENT_ERRORS = (
    OSError,
    LookupError,
    ValueError,
    TypeError,
    sqlite3.Error,
    subprocess.SubprocessError,
    ServiceError,
    attempt_receipt.JoinMismatch,
)


@dataclass(frozen=True)
class PendingNudge:
    attempt: str
    receipt: str
    session: str
    harness: str
    first_seen_at: int | None
    sent_at: int | None
    attempts: int


def nudge_key(finish_receipt: str, attempt_index: int = 0) -> str:
    base = f"close-{checked_id(finish_receipt, 'finish receipt')}"
    return base if attempt_index == 0 else f"{base}-{attempt_index + 1}"


def _pending_candidates(db: sqlite3.Connection) -> list[PendingNudge]:
    required = ("attempt_shutdowns", "attempt_finishes", "attempt_readiness", "attempt_launches")
    if not all(table_exists(db, table) for table in required):
        return []
    placeholders = ",".join("?" for _ in SUPPORTED_HARNESSES)
    exit_filter = (
        "AND NOT EXISTS (SELECT 1 FROM attempt_exits e WHERE e.finish_receipt=s.finish_receipt) "
        if table_exists(db, "attempt_exits")
        else ""
    )
    has_nudges = table_exists(db, "attempt_close_nudges")
    nudge_cols = "n.first_seen_at, n.sent_at, n.attempts" if has_nudges else "NULL, NULL, 0"
    nudge_join = (
        "LEFT JOIN attempt_close_nudges n ON n.finish_receipt=s.finish_receipt "
        if has_nudges
        else ""
    )
    order = (
        "ORDER BY COALESCE(n.last_tried_at, n.first_seen_at, 0) ASC, s.finish_receipt ASC"
        if has_nudges
        else "ORDER BY s.finish_receipt ASC"
    )
    sql = (
        f"SELECT f.attempt_id, s.finish_receipt, r.session, l.harness, {nudge_cols} "  # noqa: S608
        "FROM attempt_shutdowns s "
        "JOIN attempt_finishes f ON f.receipt=s.finish_receipt "
        "JOIN attempt_readiness r USING(attempt_id) "
        "JOIN attempt_launches l USING(attempt_id) "
        f"{nudge_join}"
        f"WHERE s.accepted=0 AND l.harness IN ({placeholders}) "
        "AND r.delivered=1 AND r.answered=1 AND r.failure IS NULL "
        f"{exit_filter}"
        f"{order}"
    )
    rows = db.execute(sql, tuple(sorted(SUPPORTED_HARNESSES))).fetchall()
    return [
        PendingNudge(attempt, receipt, session, harness, first_seen, sent_at, attempts)
        for attempt, receipt, session, harness, first_seen, sent_at, attempts in rows
        if isinstance(session, str) and session
    ]


def _record_first_seen(directory: Path, receipts: list[str], now: int) -> None:
    if not receipts:
        return
    with transaction(directory, initialize=False) as db:
        db.execute(SCHEMA)
        db.executemany(
            "INSERT OR IGNORE INTO attempt_close_nudges (finish_receipt, first_seen_at) VALUES (?,?)",
            [(receipt, now) for receipt in receipts],
        )


def _record_sent(directory: Path, receipt: str, now: int, message_id: str | None) -> None:
    with transaction(directory, initialize=False) as db:
        db.execute(SCHEMA)
        db.execute(
            "UPDATE attempt_close_nudges SET sent_at=?, message_id=? WHERE finish_receipt=?",
            (now, message_id, receipt),
        )


def _record_tried(directory: Path, receipt: str, now: int) -> None:
    with transaction(directory, initialize=False) as db:
        db.execute(SCHEMA)
        db.execute(
            "UPDATE attempt_close_nudges SET last_tried_at=? WHERE finish_receipt=?",
            (now, receipt),
        )


def _record_rejection(directory: Path, receipt: str, now: int) -> int:
    with transaction(directory, initialize=False) as db:
        db.execute(SCHEMA)
        db.execute(
            "UPDATE attempt_close_nudges SET attempts=attempts+1, last_tried_at=? "
            "WHERE finish_receipt=?",
            (now, receipt),
        )
        row = db.execute(
            "SELECT attempts FROM attempt_close_nudges WHERE finish_receipt=?",
            (receipt,),
        ).fetchone()
    return int(row[0]) if row is not None else MAX_ATTEMPTS


def _nudge_one(  # noqa: PLR0913
    directory: Path,
    item: PendingNudge,
    call: Call,
    *,
    now: int,
    remaining: float,
    log: Callable[[str], None] | None,
) -> None:
    try:
        sent, mid = attempt_start_notice.send_pinned_message(
            directory,
            item.attempt,
            item.session,
            call,
            key=nudge_key(item.receipt, item.attempts),
            body=NUDGE_BODY,
            phase="close nudge",
            settled=True,
            harnesses=SUPPORTED_HARNESSES,
            sender=SENDER,
            timeout=remaining,
        )
    except PinnedRejectedError as exc:
        attempts = _record_rejection(directory, item.receipt, now)
        if log is not None:
            outcome = "giving up" if attempts >= MAX_ATTEMPTS else "will retry"
            log(
                f"close nudge for {item.receipt} rejected ({attempts}/{MAX_ATTEMPTS}); {outcome}: {exc}"
            )
        return
    except TRANSIENT_ERRORS as exc:
        _record_tried(directory, item.receipt, now)
        if log is not None:
            log(f"close nudge for {item.receipt} failed: {exc}")
        return
    if sent:
        _record_sent(directory, item.receipt, now, mid)
        return
    _record_tried(directory, item.receipt, now)
    if log is not None:
        log(f"close nudge for {item.receipt} not sent; will retry")


def nudge_pending_closes(
    directory: Path,
    call: Call,
    *,
    now: int | None = None,
    timeout: float = STEP_TIMEOUT,
    log: Callable[[str], None] | None = None,
) -> None:
    if not (directory / NAME).exists():
        return
    deadline = time.monotonic() + timeout
    current = int(time.time()) if now is None else now
    with transaction(directory, initialize=False, read_only=True) as db:
        candidates = _pending_candidates(db)
    if not candidates:
        return
    _record_first_seen(
        directory,
        [item.receipt for item in candidates if item.first_seen_at is None],
        current,
    )
    for item in candidates:
        if item.sent_at is not None or item.first_seen_at is None or item.attempts >= MAX_ATTEMPTS:
            continue
        if current - item.first_seen_at < WAIT_SECONDS:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        _nudge_one(directory, item, call, now=current, remaining=remaining, log=log)
