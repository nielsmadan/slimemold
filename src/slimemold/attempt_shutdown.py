import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from os import getpid
from pathlib import Path
from typing import Literal

from slimemold.attempt_exit import verify_exit
from slimemold.attempt_members import PinnedLaunch, stored
from slimemold.dispatch import transaction
from slimemold.leftover_sessions import Generation
from slimemold.self_exit import processes

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_shutdowns (
    finish_receipt TEXT PRIMARY KEY REFERENCES attempt_finishes(receipt),
    accepted INTEGER NOT NULL DEFAULT 0 CHECK (accepted IN (0,1))
) STRICT
"""

type ShutdownState = Literal["requested", "accepted", "exited"]


def request_shutdown(directory: Path, finish_receipt: str) -> ShutdownState:
    if verify_exit(directory, finish_receipt).exited:
        return "exited"
    with transaction(directory, initialize=False) as db:
        if db.execute(
            "SELECT 1 FROM attempt_exits WHERE finish_receipt=?", (finish_receipt,)
        ).fetchone():
            return "exited"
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


def pending(db: sqlite3.Connection, pid: int, start: int | None = None) -> list[PendingClose]:
    if not db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='attempt_shutdowns'"
    ).fetchone():
        return []
    sql = (
        "SELECT f.attempt_id,s.finish_receipt,r.session,p.started_at FROM attempt_shutdowns s "
        "JOIN attempt_finishes f ON f.receipt=s.finish_receipt "
        "JOIN attempt_readiness r USING(attempt_id) JOIN attempt_processes p USING(attempt_id) "
        "WHERE s.accepted=0 AND p.pid=? AND p.part='owner' AND p.role IN ('pi','codex-server','claude') "
        "AND r.delivered=1 AND r.answered=1 AND r.failure IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM attempt_exits e WHERE e.finish_receipt=s.finish_receipt)"
    )
    rows = (
        db.execute(sql, (pid,))
        if start is None
        else db.execute(sql + " AND p.started_at=?", (pid, start))
    )
    return [
        PendingClose(receipt, sid, Generation(pid, start), launch)
        for attempt, receipt, sid, start in rows
        if sid and (launch := stored(db, attempt)) is not None
    ]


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


def still_pending(db: sqlite3.Connection, request: PendingClose) -> bool:
    return pending(db, request.owner.pid, request.owner.started_at) == [request]


def mark_accepted(db: sqlite3.Connection, receipt: str) -> None:
    db.execute("UPDATE attempt_shutdowns SET accepted=1 WHERE finish_receipt=?", (receipt,))


def confirm_queued_shutdown(directory: Path, request: PendingClose) -> None:
    if request.owner.pid != getpid():
        raise ValueError("a different owner queued the close")
    with transaction(directory, initialize=False, exclusive=True, timeout=0) as db:
        if still_pending(db, request):
            mark_accepted(db, request.receipt)


def accept_pinned_shutdown(
    directory: Path,
    observes: Callable[[PendingClose], bool],
    request_close: Callable[[PendingClose], None],
    *,
    owner: Generation | None = None,
) -> str | None:
    pid = getpid()
    if owner is not None and owner.pid != pid:
        return None
    try:
        with transaction(directory, initialize=False, read_only=True, timeout=0) as db:
            waiting = pending(db, pid, owner.started_at if owner is not None else None)
        if not waiting:
            return None
        if owner is None:
            table = processes()
            waiting = [p for p in waiting if p.owner.live(table)]
        if len(waiting) != 1 or not observes(request := waiting[0]):
            return None
        with transaction(directory, initialize=False, exclusive=True, timeout=0) as db:
            if not still_pending(db, request):
                return None
            request_close(request)
            mark_accepted(db, request.receipt)
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
            raise
        return None
    return request.receipt
