import os
from dataclasses import dataclass
from pathlib import Path

from slimemold.attempt_members import ProcessPin, stored
from slimemold.dispatch import checked_id, transaction
from slimemold.leftover_sessions import Generation
from slimemold.self_exit import processes

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_exits (
    finish_receipt TEXT PRIMARY KEY REFERENCES attempt_finishes(receipt)
) STRICT
"""


@dataclass(frozen=True)
class ExitCheck:
    finish_receipt: str
    remaining: tuple[ProcessPin, ...]

    @property
    def exited(self) -> bool:
        return not self.remaining


def verify_exit(directory: Path, finish_receipt: str) -> ExitCheck:
    checked_id(finish_receipt, "finish receipt")
    completed = ExitCheck(finish_receipt, ())
    lookup = "SELECT 1 FROM attempt_exits WHERE finish_receipt=?"
    with transaction(directory, initialize=False) as db:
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

    table = processes()
    if os.getpid() not in table:
        raise ValueError("incomplete process snapshot")
    remaining = tuple(
        pin for pin in launch.processes if Generation(pin.pid, pin.started_at).live(table)
    )
    with transaction(directory, initialize=False) as db:
        if remaining:
            if db.execute(lookup, (finish_receipt,)).fetchone():
                return completed
            return ExitCheck(finish_receipt, remaining)
        db.execute(
            "INSERT INTO attempt_exits VALUES (?) ON CONFLICT(finish_receipt) DO NOTHING",
            (finish_receipt,),
        )
        return completed
