from collections.abc import Callable
from os import getpid
from pathlib import Path
from typing import Literal

from slimemold.attempt_exit import verify_exit
from slimemold.attempt_members import stored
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


def accept_shutdown(
    directory: Path, current_session: Callable[[], str | None], request_close: Callable[[str], None]
) -> str | None:
    pid = getpid()
    with transaction(directory, initialize=False) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='attempt_shutdowns'"
        ).fetchone():
            return None
        rows = db.execute(
            "SELECT f.attempt_id,s.finish_receipt,r.session,p.started_at FROM attempt_shutdowns s "
            "JOIN attempt_finishes f ON f.receipt=s.finish_receipt "
            "JOIN attempt_readiness r USING(attempt_id) JOIN attempt_processes p USING(attempt_id) "
            "WHERE s.accepted=0 AND p.pid=? AND p.part='owner' AND p.role IN ('pi','codex-server','claude') "
            "AND NOT EXISTS (SELECT 1 FROM attempt_exits e WHERE e.finish_receipt=s.finish_receipt)",
            (pid,),
        ).fetchall()
        if not rows:
            return None
        table = processes()
        matches = [
            (attempt, receipt, session)
            for attempt, receipt, session, start in rows
            if Generation(pid, start).live(table)
        ]
        if len(matches) != 1:
            return None
        attempt, receipt, sid = matches[0]
        launch = stored(db, attempt)
        if (
            launch is None
            or not sid
            or current_session() != sid
            or launch.process_mismatch(processes(), phase="shutdown")
            or current_session() != sid
        ):
            return None
        request_close(receipt)
        db.execute("UPDATE attempt_shutdowns SET accepted=1 WHERE finish_receipt=?", (receipt,))
        return str(receipt)
