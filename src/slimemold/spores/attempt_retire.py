import sqlite3
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from slimemold.spores import (
    attempt_accept,
    attempt_drop,
    attempt_finish,
    attempt_pulls,
    failed_start,
    job_links,
    retirement_record,
)
from slimemold.spores.attempt_exit import remaining_processes
from slimemold.spores.attempt_members import PinnedLaunch, has_ownership_tables, stored
from slimemold.spores.dispatch import checked_id, transaction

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


@dataclass(frozen=True)
class Target:
    session: str | None
    launch: PinnedLaunch
    failed: bool

    @property
    def table(self) -> str:
        return failed_start.TABLE if self.failed else retirement_record.TABLES[self.launch.key[1]]


def retirement_target(db: sqlite3.Connection, attempt: str, lead: str) -> Target:
    if job_links.link_for_attempt(db, attempt) is not None:
        raise ValueError("job attempts cannot be retired with spore retire")
    failure = None
    if attempt_pulls.exists(db, "attempt_readiness"):
        failure = db.execute(
            "SELECT r.lead FROM attempts a JOIN requests r USING(receipt) "
            "JOIN attempt_readiness v USING(attempt_id) WHERE a.attempt_id=? AND v.failure IS NOT NULL",
            (attempt,),
        ).fetchone()
    if failure is None:
        _, session = attempt_accept.ready_task_session(db, attempt, lead, action="retire")
    elif failure[0] != lead:
        raise ValueError("only the dispatching lead can retire this attempt")
    launch = stored(db, attempt) if has_ownership_tables(db) else None
    if launch is None or launch.key[1] not in retirement_record.TABLES:
        raise ValueError("spore retire requires a pinned Codex, Pi or Claude launch")
    if failure is not None:
        return Target(failed_start.session_for(db, attempt, launch), launch, True)
    return Target(session, launch, False)


def load(db: sqlite3.Connection, attempt: str, target: Target) -> Retirement | None:
    session, harness = target.session, target.launch.key[1]
    if target.failed:
        if not attempt_pulls.exists(db, failed_start.TABLE):
            return None
        row = db.execute(
            "SELECT receipt,queued_at,exited_at,session,harness,launch FROM "
            "attempt_failed_start_retirements WHERE attempt_id=?",
            (attempt,),
        ).fetchone()
        if row is None:
            return None
        if row[3:] != (session, harness, failed_start.signature(target.launch)):
            raise ValueError("the failed-start retirement target changed")
        return Retirement(attempt, checked_id(row[0], "retirement receipt"), row[1], row[2])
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


def guard_retired_attempt(db: sqlite3.Connection, target: Target) -> None:
    harness = target.launch.key[1]
    records = target.table
    db.execute(
        failed_start.SCHEMA if target.failed else retirement_record.SCHEMA.format(table=records)
    )
    # Older tools may still write to this store.
    prefix = "retired" if harness == "codex" else f"{harness}_retired"
    if target.failed:
        prefix = "failed_start_retired"
    guard_writes(db, records, prefix)


def guard_writes(db: sqlite3.Connection, records: str, prefix: str) -> None:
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


def request(
    db: sqlite3.Connection, attempt: str, target: Target, verified_exit: int | None
) -> Retirement:
    if previous := load(db, attempt, target):
        return previous
    if attempt_pulls.exists(db, "attempt_finishes") and (
        finished := db.execute(
            "SELECT receipt FROM attempt_finishes WHERE attempt_id=?", (attempt,)
        ).fetchone()
    ):
        raise ValueError(
            f"attempt already finished; use spore close with its finish receipt {finished[0]}"
        )
    guard_retired_attempt(db, target)
    receipt = uuid4().hex
    values = (attempt, receipt, target.session, int(time.time()))
    if target.failed:
        db.execute(
            "INSERT INTO attempt_failed_start_retirements"
            "(attempt_id,receipt,session,requested_at,harness,launch,exited_at) VALUES (?,?,?,?,?,?,?)",
            (*values, target.launch.key[1], failed_start.signature(target.launch), verified_exit),
        )
    else:
        db.execute(
            f"INSERT INTO {target.table}(attempt_id,receipt,session,requested_at) VALUES (?,?,?,?)",  # noqa: S608
            values,
        )
    return Retirement(attempt, receipt, None, verified_exit)


def check_exit(
    directory: Path,
    retirement: Retirement,
    target: Target,
    lead: str,
    caller: Callable[[], str],
) -> Retirement:
    attempt = retirement.attempt
    current = retirement
    try:
        remaining = remaining_processes(target.launch)
        with transaction(directory, initialize=False, read_only=bool(remaining)) as db:
            if caller() != lead:
                raise ValueError("the calling lead changed while checking retirement")
            if retirement_target(db, attempt, lead) != target:
                raise ValueError("the retirement target changed during exit verification")
            latest = load(db, attempt, target)
            if latest is None or latest.receipt != retirement.receipt:
                raise ValueError("the retirement request changed during exit verification")
            current = latest
            if remaining or current.exited_at is not None:
                return current
            exited_at = int(time.time())
            db.execute(
                f"UPDATE {target.table} SET exited_at=? WHERE attempt_id=?",  # noqa: S608
                (exited_at, attempt),
            )
            return Retirement(attempt, current.receipt, current.queued_at, exited_at)
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError) as exc:
        raise ExitUnverified(current, exc) from exc


def retire(directory: Path, attempt: str, caller: Callable[[], str]) -> Retirement:
    checked_id(attempt, "attempt ID")
    lead = caller()
    with transaction(directory, initialize=False, read_only=True) as db:
        target = retirement_target(db, attempt, lead)
        retirement = load(db, attempt, target)
    if retirement is None:
        verified_exit = None
        if target.session is None:
            if remaining_processes(target.launch):
                raise ValueError(
                    "the launch did not pin the original Codex thread; cannot queue a graceful close"
                )
            verified_exit = int(time.time())
        with transaction(directory, initialize=False) as db:
            if caller() != lead or retirement_target(db, attempt, lead) != target:
                raise ValueError(
                    "the calling lead or retirement target changed while recording retirement"
                )
            retirement = request(db, attempt, target, verified_exit)
    if retirement.exited_at is not None:
        return retirement
    return check_exit(directory, retirement, target, lead, caller)
