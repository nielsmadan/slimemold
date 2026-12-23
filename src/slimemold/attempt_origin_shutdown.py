import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from slimemold import attempt_origin, retirement_record
from slimemold.attempt_finish import origin_finish_receipt
from slimemold.attempt_retire import guard_writes
from slimemold.dispatch import checked_id, table_exists, transaction
from slimemold.dispatch_observation import store_identity
from slimemold.origin_control import request_quit
from slimemold.origin_terminal import TerminalWitness
from slimemold.resource_sample import read_process

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_origin_shutdowns (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_origin_starts(attempt_id),
    receipt TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('close','retire')),
    submission TEXT NOT NULL DEFAULT 'pending' CHECK (submission IN ('pending','submitting','submitted')),
    exited_at INTEGER
) STRICT
"""

type Kind = Literal["close", "retire"]
type ProcessState = Literal["live", "gone", "unverified"]


@dataclass(frozen=True)
class Processes:
    server: ProcessState = "unverified"
    supervisor: ProcessState = "unverified"
    native: ProcessState = "unverified"

    @property
    def exited(self) -> bool:
        return self.server == self.supervisor == self.native == "gone"


@dataclass(frozen=True)
class Action:
    attempt: str
    kind: Kind
    finish: str | None = None


@dataclass(frozen=True)
class Input:
    socket: Path
    environment: Mapping[str, str]
    idle: Callable[[], bool]


@dataclass(frozen=True)
class Result:
    attempt_id: str
    receipt: str
    submission: str
    processes: Processes
    exited: bool
    detail: str


def process_state(pid: int, birth_us: int) -> ProcessState:
    try:
        return "live" if read_process(pid).started_us == birth_us else "gone"
    except ProcessLookupError:
        return "gone"
    except (OSError, ValueError):
        return "unverified"


def observe(witness: TerminalWitness) -> Processes:
    server = process_state(witness.server, witness.server_birth_us)
    supervisor = process_state(witness.pane.process.pid, witness.pane.process.birth_us)
    native = (
        supervisor
        if witness.native == witness.pane.process
        else process_state(witness.native.pid, witness.native.birth_us)
    )
    return Processes(server, supervisor, native)


def wait_for_exit(witness: TerminalWitness, timeout: float) -> Processes:
    end = time.monotonic() + timeout
    while not (states := observe(witness)).exited and (left := end - time.monotonic()) > 0:
        time.sleep(min(0.05, left))
    return states


def authorize(db: sqlite3.Connection, action: Action, lead: str) -> attempt_origin.OriginStart:
    attempt, kind, finish = action.attempt, action.kind, action.finish
    row = db.execute(
        "SELECT lead FROM requests JOIN attempts USING(receipt) WHERE attempt_id=?", (attempt,)
    ).fetchone()
    if row != (lead,):
        raise ValueError(f"only the dispatching lead can {kind} this attempt")
    start = attempt_origin.stored(db, attempt)
    if start is None or start.key != (f"spore-{attempt}", "antigravity", attempt):
        raise ValueError("a reserved Antigravity origin is required")
    legacy_finish = (
        table_exists(db, "attempt_finishes")
        and db.execute("SELECT 1 FROM attempt_finishes WHERE attempt_id=?", (attempt,)).fetchone()
        is not None
    )
    if legacy_finish:
        raise ValueError("a legacy finish cannot be used with an origin-only attempt")
    finished = origin_finish_receipt(db, attempt)
    if kind == "close":
        if not finish or finished != finish:
            raise ValueError("close requires the accepted finish receipt of this attempt")
        retirement_record.require_not_retired(db, attempt)
    elif finished is not None:
        raise ValueError("attempt already finished; close with its finish receipt")
    return start


def record(
    db: sqlite3.Connection, start: attempt_origin.OriginStart, kind: Kind, finish: str | None
) -> str:
    attempt = start.attempt
    db.execute(SCHEMA)
    row = db.execute(
        "SELECT receipt,kind FROM attempt_origin_shutdowns WHERE attempt_id=?", (attempt,)
    ).fetchone()
    if row is not None:
        if row[1] != kind or (finish is not None and row[0] != finish):
            raise ValueError("existing request is for a different action")
        return checked_id(row[0], "shutdown receipt")
    receipt = finish if finish is not None else uuid4().hex
    if kind == "retire":
        retirement_record.require_not_retired(db, attempt)
        db.execute(retirement_record.ORIGIN_SCHEMA.format(table=retirement_record.ORIGIN_TABLE))
        guard_writes(db, retirement_record.ORIGIN_TABLE, "antigravity_retired")
        db.execute(
            "INSERT INTO attempt_antigravity_retirements(attempt_id,receipt,session,requested_at) "
            "VALUES (?,?,?,?)",
            (attempt, receipt, start.session, int(time.time())),
        )
    db.execute(
        "INSERT INTO attempt_origin_shutdowns(attempt_id,receipt,kind) VALUES (?,?,?)",
        (attempt, receipt, kind),
    )
    return receipt


def save_exit(db: sqlite3.Connection, kind: Kind, receipt: str) -> None:
    at = int(time.time())
    db.execute(
        "UPDATE attempt_origin_shutdowns SET exited_at=? WHERE receipt=? AND exited_at IS NULL",
        (at, receipt),
    )
    if kind == "retire":
        db.execute(
            "UPDATE attempt_antigravity_retirements SET exited_at=? "
            "WHERE receipt=? AND exited_at IS NULL",
            (at, receipt),
        )


def managed_request(directory: Path, action: Action, caller: Callable[[], str]) -> Result:
    attempt, kind, finish = action.attempt, action.kind, action.finish
    checked_id(attempt, "attempt ID")
    if finish is not None:
        if kind != "close":
            raise ValueError("a retirement cannot take a finish receipt")
        checked_id(finish, "finish receipt")
    source = store_identity(directory)
    lead = caller()

    def target(db: sqlite3.Connection) -> attempt_origin.OriginStart:
        if source is None or source != store_identity(directory):
            raise ValueError("dispatch state changed while checking the original terminal")
        if attempt_origin.managed_home(db, attempt) is None:
            raise ValueError("shutdown requires a configured original-session reservation")
        return authorize(db, action, lead)

    with transaction(directory, initialize=False, timeout=0) as db:
        start = target(db)
        witness = attempt_origin.saved_terminal(db, attempt)
        receipt = record(db, start, kind, finish)
        (submission, exited_at) = db.execute(
            "SELECT submission,exited_at FROM attempt_origin_shutdowns WHERE receipt=?", (receipt,)
        ).fetchone()
    if exited_at is not None:
        return Result(
            attempt,
            receipt,
            submission,
            Processes("gone", "gone", "gone"),
            True,
            "original terminal processes exited",
        )
    states = observe(witness) if witness is not None else Processes()
    if not states.exited:
        return Result(
            attempt,
            receipt,
            submission,
            states,
            False,
            "terminal idle is not verified; no input sent",
        )
    if caller() != lead:
        raise ValueError("the calling lead changed before recording exit")
    with transaction(directory, initialize=False, timeout=0) as db:
        if target(db).key != start.key or attempt_origin.saved_terminal(db, attempt) != witness:
            raise ValueError("the original terminal witness changed before recording exit")
        row = db.execute(
            "SELECT receipt,kind FROM attempt_origin_shutdowns WHERE attempt_id=?", (attempt,)
        ).fetchone()
        if row != (receipt, kind):
            raise ValueError("the recorded request changed")
        save_exit(db, kind, receipt)
    return Result(attempt, receipt, submission, states, True, "original terminal processes exited")


def shutdown(
    directory: Path,
    action: Action,
    caller: Callable[[], str],
    native_input: Input,
) -> Result:
    attempt, kind, finish = action.attempt, action.kind, action.finish
    socket = native_input.socket
    checked_id(attempt, "attempt ID")
    if finish is not None:
        if kind != "close":
            raise ValueError("a retirement cannot take a finish receipt")
        checked_id(finish, "finish receipt")
    lead = caller()
    attempt_origin.require_private_directory(socket.parent.lstat())
    with transaction(directory, initialize=False, timeout=1) as db:
        if attempt_origin.managed_home(db, attempt) is not None:
            raise ValueError("configured original terminals support exit verification only")
        start = authorize(db, action, lead)
        if caller() != lead:
            raise ValueError("the calling lead changed before recording the request")
        witness = attempt_origin.saved_terminal(db, attempt)
        receipt = record(db, start, kind, finish)

    def current(db: sqlite3.Connection) -> str:
        if (
            caller() != lead
            or authorize(db, action, lead).key != start.key
            or attempt_origin.saved_terminal(db, attempt) != witness
        ):
            raise ValueError("the calling lead or original terminal witness changed")
        row = db.execute(
            "SELECT submission FROM attempt_origin_shutdowns WHERE attempt_id=? AND receipt=? AND kind=?",
            (attempt, receipt, kind),
        ).fetchone()
        if row is None:
            raise ValueError("the recorded request changed")
        return str(row[0])

    def update(db: sqlite3.Connection, submission: str) -> None:
        db.execute(
            "UPDATE attempt_origin_shutdowns SET submission=? WHERE receipt=?",
            (submission, receipt),
        )

    def before_send() -> None:
        with transaction(directory, initialize=False, timeout=0) as db:
            if current(db) != "pending":
                raise ValueError("a controller already attempted submission")
            update(db, "submitting")

    with transaction(directory, initialize=False, read_only=True, timeout=1) as db:
        submission = current(db)
    if witness is None or witness.socket != socket:
        return Result(
            attempt,
            receipt,
            submission,
            Processes(),
            False,
            "original terminal witness unavailable",
        )
    states = observe(witness)
    detail = (
        "graceful request already submitted"
        if submission == "submitted"
        else "submission unverified"
    )
    if not states.exited and submission == "pending":
        try:
            detail = request_quit(
                witness,
                native_input.environment,
                time.monotonic() + 2,
                native_input.idle,
                before_send,
            )
            if detail in ("submitted", "terminal identity changed at action"):
                with transaction(directory, initialize=False, timeout=1) as db:
                    if current(db) == "submitting":
                        update(db, "submitted" if detail == "submitted" else "pending")
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
            detail = "graceful request could not be verified"
        states = wait_for_exit(
            witness, 2 if detail in ("submitted", "graceful request could not be verified") else 0
        )
    with transaction(directory, initialize=False, read_only=not states.exited, timeout=1) as db:
        submission = current(db)
        if states.exited:
            save_exit(db, kind, receipt)
    return Result(attempt, receipt, submission, states, states.exited, detail)
