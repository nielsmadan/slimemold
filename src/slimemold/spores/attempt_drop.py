import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import uuid4

from slimemold.spores import attempt_opencode, job_links
from slimemold.spores.attempt_finish import Completion, Dropped, Task, origin_finish_receipt
from slimemold.spores.dispatch import checked_id, transaction
from slimemold.spores.retirement_record import require_not_retired

MAX_REASON_BYTES = 16 * 1024
SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_drops (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    decision TEXT NOT NULL UNIQUE,
    reason TEXT NOT NULL
) STRICT
"""


@contextmanager
def lead_writer(
    directory: Path, caller: Callable[[], str]
) -> Iterator[tuple[sqlite3.Connection, str]]:
    lead = caller()
    expires = time.monotonic() + 5.0
    with ExitStack() as stack:
        while True:
            try:
                db = stack.enter_context(
                    transaction(directory, initialize=False, timeout=0, exclusive=True)
                )
                break
            except sqlite3.OperationalError as exc:
                remaining = expires - time.monotonic()
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or remaining <= 0:
                    raise
                with transaction(directory, initialize=False, timeout=remaining, exclusive=True):
                    pass
            if caller() != lead:
                raise ValueError("the calling lead changed while waiting to record the decision")
        yield db, lead


def record_drop(directory: Path, attempt: str, reason: str, caller: Callable[[], str]) -> str:
    checked_id(attempt, "attempt ID")
    if len(reason.encode("utf-8")) > MAX_REASON_BYTES:
        raise ValueError(f"drop reason exceeds {MAX_REASON_BYTES} UTF-8 bytes")
    if not reason.strip() or "\0" in reason:
        raise ValueError("drop reason must contain text and no NUL")
    with lead_writer(directory, caller) as (db, lead):
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        row = (
            db.execute(
                "SELECT q.lead FROM attempts a JOIN requests q USING(receipt) WHERE a.attempt_id=?",
                (attempt,),
            ).fetchone()
            if "attempts" in tables
            else None
        )
        if row is None:
            raise ValueError("unknown dispatch attempt")
        if job_links.link_for_attempt(db, attempt) is not None:
            raise ValueError("job attempts cannot be dropped with spore drop")
        if lead != row[0]:
            raise ValueError("only the dispatching lead can drop this attempt")

        db.execute(SCHEMA)
        prior = db.execute(
            "SELECT decision, reason FROM attempt_drops WHERE attempt_id=?", (attempt,)
        ).fetchone()
        if prior is not None:
            if prior[1] != reason:
                raise ValueError("attempt already has a different drop decision")
            return checked_id(prior[0], "drop decision")
        if (
            origin_finish_receipt(db, attempt) is not None
            or attempt_opencode.has_finish(db, attempt)
            or (
                "attempt_finishes" in tables
                and db.execute(
                    "SELECT 1 FROM attempt_finishes WHERE attempt_id=?", (attempt,)
                ).fetchone()
            )
        ):
            raise ValueError("attempt has already finished")

        require_not_retired(db, attempt)
        decision = uuid4().hex
        db.execute(
            "INSERT INTO attempt_drops(attempt_id, decision, reason) VALUES(?,?,?)",
            (attempt, decision, reason),
        )
        return decision


def dropped(db: sqlite3.Connection, attempt: str) -> bool:
    table = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='attempt_drops'")
    return (
        table.fetchone() is not None
        and db.execute("SELECT 1 FROM attempt_drops WHERE attempt_id=?", (attempt,)).fetchone()
        is not None
    )


def observe_drop(directory: Path, task: Task) -> Completion | None:
    with transaction(directory, initialize=False, read_only=True) as db:
        return read_drop(db, task)


def read_drop(db: sqlite3.Connection, task: Task) -> Completion | None:
    if not db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='attempt_drops'"
    ).fetchone():
        return None
    row = db.execute(
        "SELECT d.decision FROM attempt_drops d JOIN attempts a USING(attempt_id) "
        "JOIN requests q USING(receipt) "
        "WHERE d.attempt_id=? AND q.project=? AND q.task=? AND q.lead=?",
        (task.attempt_id, task.project, task.task, task.lead),
    ).fetchone()
    if row is None:
        return None
    decision = checked_id(row[0], "drop decision")
    return Completion(task, Dropped(task.lead, decision))
