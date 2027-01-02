import os
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from slimemold.scheduler.clock_io import JSON
from slimemold.spores import (
    attempt_accept,
    attempt_drop,
    attempt_exit,
    attempt_finish,
    attempt_opencode,
    attempt_pulls,
    failed_start,
    job_links,
    opencode_control,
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
    launch: PinnedLaunch | None
    failed: bool
    unpinned: failed_start.UnpinnedLaunch | None = None
    joined: bool = False

    @property
    def table(self) -> str:
        if self.unpinned is not None:
            return failed_start.UNPINNED_TABLE
        assert self.launch is not None  # noqa: S101
        return failed_start.TABLE if self.failed else retirement_record.TABLES[self.launch.key[1]]

    @property
    def key(self) -> tuple[str, str, str]:
        if self.unpinned is not None:
            return self.unpinned.key
        assert self.launch is not None  # noqa: S101
        return self.launch.key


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
    if launch is None:
        if failure is not None:
            unpinned = failed_start.unpinned_for(db, attempt)
            joined = failed_start.has_joined_session(db, attempt)
            return Target(None, None, True, unpinned, joined)
        raise ValueError("spore retire requires a pinned Codex, Pi or Claude launch")
    if launch.key[1] not in retirement_record.TABLES:
        raise ValueError("spore retire requires a pinned Codex, Pi or Claude launch")
    if failure is not None:
        joined = failed_start.has_joined_session(db, attempt)
        return Target(failed_start.session_for(db, attempt, launch), launch, True, None, joined)
    return Target(session, launch, False)


def _load_unpinned(db: sqlite3.Connection, attempt: str, target: Target) -> Retirement | None:
    if not attempt_pulls.exists(db, failed_start.UNPINNED_TABLE):
        return None
    row = db.execute(
        "SELECT receipt,exited_at,harness,processes FROM attempt_unpinned_retirements "
        "WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    assert target.unpinned is not None  # noqa: S101
    if row[2:] != (target.key[1], failed_start.unpinned_signature(target.unpinned)):
        raise ValueError("the failed-start retirement target changed")
    return Retirement(attempt, checked_id(row[0], "retirement receipt"), None, row[1])


def _load_failed(db: sqlite3.Connection, attempt: str, target: Target) -> Retirement | None:
    if not attempt_pulls.exists(db, failed_start.TABLE):
        return None
    row = db.execute(
        "SELECT receipt,queued_at,exited_at,session,harness,launch FROM "
        "attempt_failed_start_retirements WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    assert target.launch is not None  # noqa: S101
    if row[3:] != (target.session, target.key[1], failed_start.signature(target.launch)):
        raise ValueError("the failed-start retirement target changed")
    return Retirement(attempt, checked_id(row[0], "retirement receipt"), row[1], row[2])


def load(db: sqlite3.Connection, attempt: str, target: Target) -> Retirement | None:
    if target.unpinned is not None:
        return _load_unpinned(db, attempt, target)
    if target.failed:
        return _load_failed(db, attempt, target)
    session, harness = target.session, target.key[1]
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
    harness = target.key[1]
    records = target.table
    if target.unpinned is not None:
        schema = failed_start.UNPINNED_SCHEMA
        prefix = "unpinned_retired"
    elif target.failed:
        schema = failed_start.SCHEMA
        prefix = "failed_start_retired"
    else:
        schema = retirement_record.SCHEMA.format(table=records)
        # Older tools may still write to this store.
        prefix = "retired" if harness == "codex" else f"{harness}_retired"
    db.execute(schema)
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
    if target.unpinned is not None:
        assert verified_exit is not None  # noqa: S101
        db.execute(
            "INSERT INTO attempt_unpinned_retirements"
            "(attempt_id,receipt,harness,processes,requested_at,exited_at) VALUES (?,?,?,?,?,?)",
            (
                attempt,
                receipt,
                target.unpinned.key[1],
                failed_start.unpinned_signature(target.unpinned),
                int(time.time()),
                verified_exit,
            ),
        )
    elif target.failed:
        assert target.launch is not None  # noqa: S101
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
    assert target.launch is not None  # noqa: S101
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


def guard_opencode_writes(db: sqlite3.Connection) -> None:
    guard_writes(db, attempt_opencode.RETIREMENTS_TABLE, "opencode_retired")
    for table, schema in (
        (attempt_opencode.FINISHES_TABLE, attempt_opencode.FINISHES_SCHEMA),
        (attempt_opencode.ACCEPTANCES_TABLE, attempt_opencode.ACCEPTANCES_SCHEMA),
    ):
        db.execute(schema)
        db.execute(
            f"CREATE TRIGGER IF NOT EXISTS opencode_retired_{table} BEFORE INSERT ON {table} "  # noqa: S608
            f"WHEN EXISTS (SELECT 1 FROM {attempt_opencode.RETIREMENTS_TABLE} "
            "WHERE attempt_id=NEW.attempt_id) "
            "BEGIN SELECT RAISE(ABORT, 'this attempt has a retirement request'); END"
        )


@dataclass(frozen=True)
class _OpenCodeTarget:
    attempt: str
    start: attempt_opencode.Start
    session: str | None
    is_failed: bool
    witness: attempt_opencode.TerminalWitness | None
    lead: str


def _opencode_target(db: sqlite3.Connection, attempt: str, lead: str) -> _OpenCodeTarget:
    if job_links.link_for_attempt(db, attempt) is not None:
        raise ValueError("job attempts cannot be retired with spore retire")
    start = attempt_opencode.stored(db, attempt)
    if start is None:
        raise ValueError("expected an OpenCode dispatch attempt")
    failed = attempt_opencode.failed_row(db, attempt)
    if failed is not None:
        owner, session, _ = failed
        is_failed = True
    else:
        ready = attempt_opencode.ready_row(db, attempt)
        if ready is None:
            raise ValueError("expected a ready dispatch attempt")
        _, _, owner, session = ready
        is_failed = False
    if owner != lead:
        raise ValueError("only the dispatching lead can retire this attempt")
    return _OpenCodeTarget(
        attempt, start, session, is_failed, attempt_opencode.stored_witness(db, attempt), lead
    )


def _load_opencode(
    db: sqlite3.Connection, target: _OpenCodeTarget
) -> tuple[Retirement, str] | None:
    if not attempt_pulls.exists(db, attempt_opencode.RETIREMENTS_TABLE):
        return None
    row = db.execute(
        "SELECT receipt,session,failed,launch,queued_at,exited_at,submission "
        "FROM attempt_opencode_retirements WHERE attempt_id=?",
        (target.attempt,),
    ).fetchone()
    if row is None:
        return None
    receipt, saved_session, saved_failed, saved_launch, queued_at, exited_at, submission = row
    if (saved_session, bool(saved_failed), saved_launch) != (
        target.session,
        target.is_failed,
        attempt_opencode.signature(target.start),
    ):
        raise ValueError("the OpenCode retirement target changed")
    return Retirement(
        target.attempt, checked_id(receipt, "retirement receipt"), queued_at, exited_at
    ), str(submission)


def _record_opencode_exit(
    directory: Path,
    target: _OpenCodeTarget,
    retirement: Retirement,
    caller: Callable[[], str],
) -> Retirement:
    try:
        with transaction(directory, initialize=False) as db:
            if caller() != target.lead:
                raise ValueError("the calling lead changed while checking retirement")
            if _opencode_target(db, target.attempt, target.lead) != target:
                raise ValueError("the retirement target changed during exit verification")
            latest = _load_opencode(db, target)
            if latest is None or latest[0].receipt != retirement.receipt:
                raise ValueError("the retirement request changed during exit verification")
            current = latest[0]
            if current.exited_at is not None:
                return current
            exited_at = int(time.time())
            db.execute(
                "UPDATE attempt_opencode_retirements SET exited_at=? WHERE attempt_id=?",
                (exited_at, target.attempt),
            )
            return Retirement(target.attempt, current.receipt, current.queued_at, exited_at)
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError) as exc:
        raise ExitUnverified(retirement, exc) from exc


def _create_opencode_retirement(
    directory: Path, target: _OpenCodeTarget, caller: Callable[[], str]
) -> tuple[Retirement, str]:
    verified_exit = (
        int(time.time()) if not opencode_control.live_generations(target.start) else None
    )
    with transaction(directory, initialize=False) as db:
        if caller() != target.lead or _opencode_target(db, target.attempt, target.lead) != target:
            raise ValueError(
                "the calling lead or retirement target changed while recording retirement"
            )
        if existing := _load_opencode(db, target):
            return existing
        if fin := attempt_opencode.finish_receipt_for_attempt(db, target.attempt):
            raise ValueError(
                f"attempt already finished; use spore close with its finish receipt {fin}"
            )
        db.execute(attempt_opencode.RETIREMENTS_SCHEMA)
        guard_opencode_writes(db)
        receipt = uuid4().hex
        db.execute(
            "INSERT INTO attempt_opencode_retirements"
            "(attempt_id,receipt,session,failed,launch,requested_at,exited_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                target.attempt,
                receipt,
                target.session,
                int(target.is_failed),
                attempt_opencode.signature(target.start),
                int(time.time()),
                verified_exit,
            ),
        )
        return Retirement(target.attempt, receipt, None, verified_exit), "pending"


def _submit_opencode_quit(  # noqa: PLR0913
    directory: Path,
    target: _OpenCodeTarget,
    retirement: Retirement,
    caller: Callable[[], str],
    *,
    runtime_env: Mapping[str, str],
    call: Callable[[tuple[str, ...]], JSON] | None,
    on_refusal: Callable[[str], None] | None,
) -> tuple[Retirement, bool]:
    assert target.witness is not None  # noqa: S101
    claimed = False

    def claim() -> str | None:
        nonlocal claimed
        if caller() != target.lead:
            return "the calling lead changed before retiring the spore"
        with transaction(directory, initialize=False, timeout=0.5) as db:
            if _opencode_target(db, target.attempt, target.lead) != target:
                return "the OpenCode retirement target changed; retry"
            changed = db.execute(
                "UPDATE attempt_opencode_retirements "
                "SET submission='submitting', queued_at=? "
                "WHERE attempt_id=? AND receipt=? AND submission='pending' "
                "AND exited_at IS NULL",
                (int(time.time()), target.attempt, retirement.receipt),
            ).rowcount
            if changed == 1:
                claimed = True
                return None
            return "another controller is already retiring this spore"

    def busy() -> str | None:
        if target.is_failed or target.session is None:
            return None
        return opencode_control.opencode_busy_reason(
            target.attempt, target.start, target.session, runtime_env, call=call
        )

    outcome = opencode_control.request_quit(
        target.start,
        target.witness,
        runtime_env,
        time.monotonic() + opencode_control.SEND_SECONDS,
        mode="failed" if target.is_failed else "idle",
        busy=busy,
        claim=claim,
    )
    sent_now = False
    try:
        with transaction(directory, initialize=False) as db:
            if claimed and outcome.refused is None:
                db.execute(
                    "UPDATE attempt_opencode_retirements SET submission='submitted' "
                    "WHERE attempt_id=? AND receipt=? AND submission='submitting'",
                    (target.attempt, retirement.receipt),
                )
                sent_now = True
            elif claimed and not outcome.exit_started:
                db.execute(
                    "UPDATE attempt_opencode_retirements "
                    "SET submission='pending', queued_at=NULL "
                    "WHERE attempt_id=? AND receipt=? AND submission='submitting'",
                    (target.attempt, retirement.receipt),
                )
            elif claimed:
                sent_now = True
            if updated := _load_opencode(db, target):
                retirement = updated[0]
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise ExitUnverified(retirement, exc) from exc
    if outcome.refused is not None and on_refusal is not None:
        on_refusal(outcome.refused)
    return retirement, sent_now


def _retire_opencode(  # noqa: PLR0913
    directory: Path,
    attempt: str,
    lead: str,
    caller: Callable[[], str],
    *,
    env: Mapping[str, str] | None,
    call: Callable[[tuple[str, ...]], JSON] | None,
    on_refusal: Callable[[str], None] | None,
) -> Retirement:
    with transaction(directory, initialize=False, read_only=True) as db:
        target = _opencode_target(db, attempt, lead)
        loaded = _load_opencode(db, target)
    retirement, submission = loaded or _create_opencode_retirement(directory, target, caller)
    if retirement.exited_at is not None:
        return retirement
    if not opencode_control.live_generations(target.start):
        if target.witness is not None:
            opencode_control.cleanup_socket(target.witness)
        return _record_opencode_exit(directory, target, retirement, caller)
    if target.witness is None:
        if on_refusal is not None:
            on_refusal(opencode_control.NO_WITNESS)
        return retirement
    sent_now = False
    if submission == "pending":
        retirement, sent_now = _submit_opencode_quit(
            directory,
            target,
            retirement,
            caller,
            runtime_env=os.environ if env is None else env,
            call=call,
            on_refusal=on_refusal,
        )
    timeout = opencode_control.EXIT_SECONDS if sent_now else 0.0
    try:
        remaining = opencode_control.wait_for_exit(target.start, target.witness, timeout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ExitUnverified(retirement, exc) from exc
    if not remaining:
        return _record_opencode_exit(directory, target, retirement, caller)
    return retirement


def retire(  # noqa: PLR0913
    directory: Path,
    attempt: str,
    caller: Callable[[], str],
    *,
    env: Mapping[str, str] | None = None,
    call: Callable[[tuple[str, ...]], JSON] | None = None,
    on_refusal: Callable[[str], None] | None = None,
) -> Retirement:
    checked_id(attempt, "attempt ID")
    lead = caller()
    with transaction(directory, initialize=False, read_only=True) as db:
        is_opencode = attempt_opencode.stored(db, attempt) is not None
    if is_opencode:
        return _retire_opencode(
            directory, attempt, lead, caller, env=env, call=call, on_refusal=on_refusal
        )
    with transaction(directory, initialize=False, read_only=True) as db:
        target = retirement_target(db, attempt, lead)
        retirement = load(db, attempt, target)
        records = (
            failed_start.recorded_processes(db, attempt, target.launch)
            if target.failed and target.session is None
            else ()
        )
    if retirement is None:
        verified_exit = None
        if target.session is None:
            remaining = failed_start.remaining_recorded(
                records, read_processes=attempt_exit.snapshot_processes
            )
            if remaining:
                if target.joined:
                    message = (
                        "the session has joined; end it with its own exit command, "
                        "then run this again"
                        if target.unpinned is not None
                        else "the launch did not pin the original Codex thread"
                    )
                    raise ValueError(message)
                refusal = failed_start.stop_recorded(
                    attempt,
                    target.key[0],
                    target.key[1],
                    records,
                    env=os.environ if env is None else env,
                    read_processes=attempt_exit.snapshot_processes,
                )
                remaining = failed_start.remaining_recorded(
                    records, read_processes=attempt_exit.snapshot_processes
                )
                if remaining:
                    roles = failed_start.live_roles(remaining)
                    raise ValueError(refusal or f"recorded startup processes still run ({roles})")
            verified_exit = int(time.time())
        with transaction(directory, initialize=False) as db:
            if (
                caller() != lead
                or retirement_target(db, attempt, lead) != target
                or (
                    target.session is None
                    and failed_start.recorded_processes(db, attempt, target.launch) != records
                )
            ):
                raise ValueError(
                    "the calling lead or retirement target changed while recording retirement"
                )
            retirement = request(db, attempt, target, verified_exit)
    if retirement.exited_at is not None:
        return retirement
    return check_exit(directory, retirement, target, lead, caller)


def not_exited_error(attempt: str) -> ValueError:
    return ValueError(
        "saved commit requires a retirement with a verified exit; "
        f"run slimemold spore retire {attempt} first and wait until state is exited"
    )


def verified_exit(
    directory: Path, attempt: str, lead: str
) -> tuple[Retirement, Callable[[Path], bool]]:
    checked_id(attempt, "attempt ID")
    with transaction(directory, initialize=False, read_only=True) as db:
        if attempt_opencode.stored(db, attempt) is not None:
            oc_target = _opencode_target(db, attempt, lead)
            loaded = _load_opencode(db, oc_target)
            if loaded is None or loaded[0].exited_at is None:
                raise not_exited_error(attempt)
            oc_records = failed_start.recorded_processes(db, attempt, None)

            def oc_exited(_path: Path) -> bool:
                if not attempt_opencode.pinned_generations(oc_target.start) and not oc_records:
                    return False
                if opencode_control.live_generations(oc_target.start):
                    return False
                return not oc_records or not failed_start.remaining_recorded(
                    oc_records, read_processes=attempt_exit.snapshot_processes
                )

            return loaded[0], oc_exited
        target = retirement_target(db, attempt, lead)
        retirement = load(db, attempt, target)
        if retirement is None or retirement.exited_at is None:
            raise not_exited_error(attempt)
        records = failed_start.recorded_processes(db, attempt, target.launch)
        if target.unpinned is not None:
            records = tuple(dict.fromkeys((*records, *target.unpinned.records)))

    def exited(_path: Path) -> bool:
        if not records:
            return False
        if target.launch is not None and remaining_processes(target.launch):
            return False
        return not failed_start.remaining_recorded(
            records, read_processes=attempt_exit.snapshot_processes
        )

    return retirement, exited
