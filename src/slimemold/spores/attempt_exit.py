import os
import sqlite3
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.bounded_run import BudgetExpired, Deadline, remaining
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process, processes
from slimemold.spores import job_links
from slimemold.spores.attempt_members import PinnedLaunch, ProcessPin, stored
from slimemold.spores.dispatch import checked_id, table_exists, transaction

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_exits (
    finish_receipt TEXT PRIMARY KEY REFERENCES attempt_finishes(receipt)
) STRICT
"""

EXIT_TIMES = """
CREATE TABLE IF NOT EXISTS attempt_exit_times (
    finish_receipt TEXT PRIMARY KEY REFERENCES attempt_exits(finish_receipt),
    exited_at INTEGER NOT NULL
) STRICT
"""


@dataclass(frozen=True)
class ExitCheck:
    finish_receipt: str
    remaining: tuple[ProcessPin, ...]

    @property
    def exited(self) -> bool:
        return not self.remaining


def remaining_processes(launch: PinnedLaunch, *, timeout: float = 3.0) -> tuple[ProcessPin, ...]:
    return live_pins(launch, processes(timeout=timeout), os.getpid())


def live_pins(
    launch: PinnedLaunch, table: Mapping[int, Process], observer: int
) -> tuple[ProcessPin, ...]:
    if observer not in table:
        raise ValueError("incomplete process snapshot")
    return tuple(pin for pin in launch.processes if Generation(pin.pid, pin.started_at).live(table))


def verify_exit(
    directory: Path,
    finish_receipt: str,
    *,
    deadline: Deadline | None = None,
) -> ExitCheck:
    checked_id(finish_receipt, "finish receipt")
    completed = ExitCheck(finish_receipt, ())
    lookup = "SELECT 1 FROM attempt_exits WHERE finish_receipt=?"
    with transaction(directory, initialize=False, timeout=remaining(deadline, 5.0)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='attempt_finishes'"
        ).fetchone():
            raise ValueError("unknown dispatch finish receipt")
        row = db.execute(
            "SELECT attempt_id FROM attempt_finishes WHERE receipt=?", (finish_receipt,)
        ).fetchone()
        if row is None:
            raise ValueError("unknown dispatch finish receipt")
        db.execute(SCHEMA)
        if db.execute(lookup, (finish_receipt,)).fetchone():
            return completed
        launch = stored(db, row[0])
        if launch is None:
            raise ValueError("finished attempt has no pinned launch")

    remaining_pins = remaining_processes(launch, timeout=remaining(deadline, 3.0))
    with transaction(directory, initialize=False, timeout=remaining(deadline, 5.0)) as db:
        if remaining_pins:
            if db.execute(lookup, (finish_receipt,)).fetchone():
                return completed
            return ExitCheck(finish_receipt, remaining_pins)
        _record_exit(db, finish_receipt, int(time.time()))
        return completed


def _record_exit(db: sqlite3.Connection, receipt: str, exited_at: int | None) -> None:
    inserted = db.execute(
        "INSERT INTO attempt_exits VALUES (?) ON CONFLICT(finish_receipt) DO NOTHING",
        (receipt,),
    )
    if inserted.rowcount and exited_at is not None:
        db.execute(EXIT_TIMES)
        db.execute("INSERT INTO attempt_exit_times VALUES (?, ?)", (receipt, exited_at))


def has_request_time(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM pragma_table_info('attempt_shutdowns') WHERE name='requested_at'"
        ).fetchone()
        is not None
    )


def _pending_closes(
    db: sqlite3.Connection, deadline: Deadline
) -> list[tuple[str, PinnedLaunch, int | None]]:
    if not table_exists(db, "attempt_shutdowns") or not table_exists(db, "attempt_exits"):
        return []
    requested_at = "s.requested_at" if has_request_time(db) else "NULL"
    jobs = job_links.all_links(db)
    rows = db.execute(
        f"SELECT f.attempt_id, s.finish_receipt, {requested_at} "  # noqa: S608
        "FROM attempt_shutdowns s JOIN attempt_finishes f ON f.receipt=s.finish_receipt "
        "WHERE NOT EXISTS (SELECT 1 FROM attempt_exits e WHERE e.finish_receipt=s.finish_receipt)"
    )
    pending: list[tuple[str, PinnedLaunch, int | None]] = []
    for attempt_id, receipt, requested in rows:
        deadline.left(1.0)
        if attempt_id in jobs:
            continue
        try:
            checked_id(receipt, "finish receipt")
            launch = stored(db, attempt_id)
        except ValueError:
            continue
        if launch is not None:
            pending.append((receipt, launch, requested))
    return pending


def verify_pending_closes(directory: Path, deadline: Deadline) -> None:
    with transaction(directory, initialize=False, read_only=True, timeout=deadline.left(5.0)) as db:
        pending = _pending_closes(db, deadline)
    if not pending:
        return
    try:
        timeout = deadline.left(3.0)
        until = deadline.monotonic() + timeout
        table = processes(timeout=timeout)
        if deadline.monotonic() >= until:
            return
        observed_at = int(time.time())
        observer = os.getpid()
        gone = [
            (receipt, observed_at if requested is not None else None)
            for receipt, launch, requested in pending
            if not live_pins(launch, table, observer)
        ]
    except (OSError, ValueError, subprocess.SubprocessError, BudgetExpired):
        return
    if not gone:
        return
    with transaction(directory, initialize=False, timeout=deadline.left(5.0)) as db:
        for receipt, exited_at in gone:
            deadline.left(1.0)
            _record_exit(db, receipt, exited_at)
