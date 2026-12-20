import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from os import getpid
from pathlib import Path
from typing import Literal

from slimemold import failed_start, retirement_record
from slimemold.attempt_exit import verify_exit
from slimemold.attempt_members import PinnedLaunch, stored
from slimemold.attempt_pulls import exists
from slimemold.dispatch import checked_id, transaction
from slimemold.leftover_sessions import Generation
from slimemold.self_exit import processes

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
        row = db.execute(
            "SELECT q.lead, l.harness FROM attempt_finishes f "
            "JOIN attempts a USING(attempt_id) JOIN requests q ON q.receipt=a.receipt "
            "JOIN attempt_launches l USING(attempt_id) WHERE f.receipt=?",
            (finish_receipt,),
        ).fetchone()
    if row is None:
        raise ValueError("unknown dispatch finish receipt")
    owner, harness = row
    if owner != lead:
        raise ValueError("only the dispatching lead can close this receipt")
    if harness not in ("codex", "pi", "claude"):
        raise ValueError("spore close requires a supported harness")

    def confirm_lead() -> None:
        if caller() != lead:
            raise ValueError("the calling lead changed while waiting to close this receipt")

    return _request_shutdown(directory, finish_receipt, confirm_lead=confirm_lead)


def request_shutdown(directory: Path, finish_receipt: str) -> ShutdownState:
    return _request_shutdown(directory, finish_receipt)


def _request_shutdown(
    directory: Path, finish_receipt: str, *, confirm_lead: Callable[[], None] | None = None
) -> ShutdownState:
    if verify_exit(directory, finish_receipt).exited:
        return "exited"
    with transaction(directory, initialize=False) as db:
        if db.execute(
            "SELECT 1 FROM attempt_exits WHERE finish_receipt=?", (finish_receipt,)
        ).fetchone():
            return "exited"
        if confirm_lead is not None:
            confirm_lead()
        db.execute(SCHEMA)
        db.execute(
            "INSERT INTO attempt_shutdowns(finish_receipt) VALUES (?) "
            "ON CONFLICT(finish_receipt) DO NOTHING",
            (finish_receipt,),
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


def accept_shutdown(
    directory: Path, current_session: Callable[[], str | None], request_close: Callable[[str], None]
) -> str | None:
    def observes(request: PendingClose) -> bool:
        return (
            current_session() == request.session
            and not request.launch.process_mismatch(processes(), phase="shutdown")
            and current_session() == request.session
        )

    return accept_pinned_shutdown(
        directory, observes, lambda request: request_close(request.receipt)
    )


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
    owner: Generation | None = None,
    include_retirements: bool = False,
) -> str | None:
    pid = getpid()
    if owner is not None and owner.pid != pid:
        return None
    try:
        with transaction(directory, initialize=False, read_only=True, timeout=0) as db:
            waiting = pending(
                db,
                pid,
                owner.started_at if owner is not None else None,
                include_retirements=include_retirements,
            )
        if not waiting:
            return None
        if owner is None:
            table = processes()
            waiting = [p for p in waiting if p.owner.live(table)]
        if len(waiting) != 1 or not observes(request := waiting[0]):
            return None
        with transaction(directory, initialize=False, exclusive=True, timeout=0) as db:
            if not still_pending(db, request, include_retirements=include_retirements):
                return None
            request_close(request)
            record_queued(db, request)
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
            raise
        return None
    return request.receipt
