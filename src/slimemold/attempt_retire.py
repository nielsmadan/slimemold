import sqlite3
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from slimemold import attempt_accept, attempt_drop, attempt_finish, attempt_pulls, retirement_record
from slimemold.attempt_exit import remaining_processes
from slimemold.attempt_members import PinnedLaunch, has_ownership_tables, stored
from slimemold.dispatch import checked_id, transaction

type RetirementState = Literal["requested", "accepted", "exited"]


@dataclass(frozen=True)
class Retirement:
    attempt: str
    receipt: str
    queued_at: int | None
    exited_at: int | None

    @property
    def state(self) -> RetirementState:
        if self.exited_at is not None:
            return "exited"
        return "accepted" if self.queued_at is not None else "requested"


class ExitUnverified(ValueError):
    def __init__(self, retirement: Retirement, problem: Exception) -> None:
        super().__init__(f"request saved; exit check failed: {problem}. Retry the same attempt ID")
        self.retirement = retirement


def ready_target(db: sqlite3.Connection, attempt: str, lead: str) -> tuple[str, PinnedLaunch]:
    _, session = attempt_accept.ready_task_session(db, attempt, lead, action="retire")
    launch = stored(db, attempt) if has_ownership_tables(db) else None
    if launch is None or launch.key[1] not in retirement_record.TABLES:
        raise ValueError("spore retire requires a pinned Codex, Pi or Claude launch")
    return session, launch


def load(db: sqlite3.Connection, attempt: str, session: str, harness: str) -> Retirement | None:
    records = retirement_record.source(db)
    if records is None:
        return None
    rows = db.execute(
        f"SELECT receipt,session,queued_at,exited_at,harness FROM {records} WHERE attempt_id=?",  # noqa: S608
        (attempt,),
    ).fetchall()
    if not rows:
        return None
    if len(rows) != 1 or rows[0][4] != harness:
        raise ValueError("the retired attempt does not match one pinned launch")
    row = rows[0]
    if row[1] != session:
        raise ValueError("the retired attempt's pinned session changed")
    return Retirement(attempt, checked_id(row[0], "retirement receipt"), row[2], row[3])


def guard_retired_attempt(db: sqlite3.Connection, harness: str) -> None:
    records = retirement_record.TABLES[harness]
    db.execute(retirement_record.SCHEMA.format(table=records))
    # Older tools may still write to this store.
    prefix = "retired" if harness == "codex" else f"{harness}_retired"
    for table, schema in (
        ("attempt_finishes", attempt_finish.SCHEMA),
        ("attempt_drops", attempt_drop.SCHEMA),
        ("attempt_pulls", attempt_pulls.SCHEMA),
        ("attempt_acceptances", attempt_accept.SCHEMA),
    ):
        db.execute(schema)
        db.execute(
            f"CREATE TRIGGER IF NOT EXISTS {prefix}_{table} BEFORE INSERT ON {table} "  # noqa: S608
            f"WHEN EXISTS (SELECT 1 FROM {records} WHERE attempt_id=NEW.attempt_id) "
            "BEGIN SELECT RAISE(ABORT, 'this attempt has a retirement request'); END"
        )


def request(db: sqlite3.Connection, attempt: str, session: str, harness: str) -> Retirement:
    if previous := load(db, attempt, session, harness):
        return previous
    if (
        attempt_pulls.exists(db, "attempt_finishes")
        and db.execute("SELECT 1 FROM attempt_finishes WHERE attempt_id=?", (attempt,)).fetchone()
    ):
        raise ValueError("attempt already finished; use spore close with its finish receipt")
    guard_retired_attempt(db, harness)
    table = retirement_record.TABLES[harness]
    receipt = uuid4().hex
    db.execute(
        f"INSERT INTO {table}(attempt_id,receipt,session,requested_at) VALUES (?,?,?,?)",  # noqa: S608
        (attempt, receipt, session, int(time.time())),
    )
    return Retirement(attempt, receipt, None, None)


def check_exit(
    directory: Path,
    retirement: Retirement,
    target: tuple[str, PinnedLaunch],
    lead: str,
    caller: Callable[[], str],
) -> Retirement:
    session, launch = target
    attempt = retirement.attempt
    current = retirement
    try:
        remaining = remaining_processes(launch)
        with transaction(directory, initialize=False, read_only=bool(remaining)) as db:
            if caller() != lead:
                raise ValueError("the calling lead changed while checking retirement")
            if ready_target(db, attempt, lead) != target:
                raise ValueError("the retirement target changed during exit verification")
            latest = load(db, attempt, session, launch.key[1])
            if latest is None or latest.receipt != retirement.receipt:
                raise ValueError("the retirement request changed during exit verification")
            current = latest
            if remaining or current.exited_at is not None:
                return current
            exited_at = int(time.time())
            db.execute(
                f"UPDATE {retirement_record.TABLES[launch.key[1]]} SET exited_at=? WHERE attempt_id=?",  # noqa: S608
                (exited_at, attempt),
            )
            return Retirement(attempt, current.receipt, current.queued_at, exited_at)
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError) as exc:
        raise ExitUnverified(current, exc) from exc


def retire(directory: Path, attempt: str, caller: Callable[[], str]) -> Retirement:
    checked_id(attempt, "attempt ID")
    lead = caller()
    with transaction(directory, initialize=False, read_only=True) as db:
        target = ready_target(db, attempt, lead)
        session, launch = target
        retirement = load(db, attempt, session, launch.key[1])
    if retirement is None:
        with transaction(directory, initialize=False) as db:
            if caller() != lead or ready_target(db, attempt, lead) != target:
                raise ValueError(
                    "the calling lead or retirement target changed while recording retirement"
                )
            retirement = request(db, attempt, session, launch.key[1])
    if retirement.exited_at is not None:
        return retirement
    return check_exit(directory, retirement, target, lead, caller)
