import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.bounded_run import Deadline, remaining
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process, processes
from slimemold.spores.attempt_members import PinnedLaunch, ProcessPin, stored
from slimemold.spores.dispatch import checked_id, transaction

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
        exited_at = int(time.time())
        inserted = db.execute(
            "INSERT INTO attempt_exits VALUES (?) ON CONFLICT(finish_receipt) DO NOTHING",
            (finish_receipt,),
        )
        if inserted.rowcount:
            db.execute(EXIT_TIMES)
            db.execute("INSERT INTO attempt_exit_times VALUES (?, ?)", (finish_receipt, exited_at))
        return completed
