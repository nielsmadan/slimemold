import os
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from slimemold.runtime.resource_sample import read_process_identity as read_process
from slimemold.spores import attempt_origin, retirement_record
from slimemold.spores.attempt_finish import origin_finish_receipt
from slimemold.spores.attempt_retire import guard_writes, not_exited_error
from slimemold.spores.dispatch import checked_id, table_exists, transaction
from slimemold.spores.dispatch_observation import store_identity
from slimemold.spores.origin_control import (
    DIALOG_CLOSED_PREFIX,
    OWNERSHIP_REASONS,
    UncertainSend,
    request_quit,
)
from slimemold.spores.origin_terminal import TerminalWitness

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_origin_shutdowns (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_origin_starts(attempt_id),
    receipt TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('close','retire')),
    submission TEXT NOT NULL DEFAULT 'pending' CHECK (submission IN ('pending','submitting','submitted')),
    exited_at INTEGER
) STRICT
"""

EXIT_SECONDS = 2.0
SEND_SECONDS = 5.0
CLAIM_SECONDS = 0.2
RELEASE_SECONDS = 5.0
EXITED = "original terminal processes exited"
BY_HAND = (
    "it will not be sent again; if the spore stays open, press Ctrl-D twice in its terminal "
    "and retry"
)
type Submission = Literal["pending", "submitting", "submitted"]

NO_TERMINAL = (
    "no original terminal is saved for this attempt; no input sent. If its start has ended, look "
    "for a leftover spore by hand: this command cannot verify its exit"
)
ATTEMPTED: Mapping[Submission, str] = {
    "pending": "no input sent; retry",
    "submitting": f"a quit may already have been sent; {BY_HAND}",
    "submitted": f"the quit was sent; {BY_HAND}",
}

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
    environment: Mapping[str, str]
    busy: Callable[[attempt_origin.OriginStart], str | None]


@dataclass(frozen=True)
class Result:
    attempt_id: str
    receipt: str
    submission: Submission
    processes: Processes
    exited: bool
    detail: str


class PostSendError(ValueError):
    def __init__(self, result: Result, problem: Exception) -> None:
        super().__init__(f"{result.detail}")
        self.result = result
        self.problem = problem


def process_state(pid: int, birth_us: int) -> ProcessState:
    try:
        process = read_process(pid)
    except ProcessLookupError:
        return "gone"
    except (OSError, ValueError):
        return "unverified"
    if process.started_us != birth_us:
        return "gone"
    uid = getattr(process, "uid", -1)
    if isinstance(uid, int) and uid >= 0 and uid != os.getuid():
        return "unverified"
    return "live"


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
        raise ValueError(f"attempt already finished; close with its finish receipt {finished}")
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


@dataclass(frozen=True)
class Authority:
    directory: Path
    source: tuple[int, int]
    action: Action
    lead: str

    def origin(self, db: sqlite3.Connection) -> attempt_origin.OriginStart:
        if self.source != store_identity(self.directory):
            raise ValueError("dispatch state changed while checking the original terminal")
        if attempt_origin.managed_home(db, self.action.attempt) is None:
            raise ValueError(f"{self.action.kind} requires a configured Antigravity attempt")
        return authorize(db, self.action, self.lead)


@dataclass(frozen=True)
class Request:
    authority: Authority
    start: attempt_origin.OriginStart
    witness: TerminalWitness
    receipt: str

    def current(self, db: sqlite3.Connection) -> Submission:
        action = self.authority.action
        saved = (self.authority.origin(db), attempt_origin.saved_terminal(db, action.attempt))
        if saved != (self.start, self.witness):
            raise ValueError("the original terminal witness changed during the request")
        row = db.execute(
            "SELECT submission FROM attempt_origin_shutdowns "
            "WHERE attempt_id=? AND receipt=? AND kind=?",
            (action.attempt, self.receipt, action.kind),
        ).fetchone()
        if row is None:
            raise ValueError("the recorded request changed")
        submission: Submission = row[0]
        return submission

    def advance(self, before: Submission, after: Submission, timeout: float) -> bool:
        with transaction(self.authority.directory, initialize=False, timeout=timeout) as db:
            if self.current(db) != before:
                return False
            db.execute(
                "UPDATE attempt_origin_shutdowns SET submission=? WHERE receipt=?",
                (after, self.receipt),
            )
        return True


def send(
    request: Request,
    environment: Mapping[str, str],
    same_lead: Callable[[], bool],
    busy: Callable[[], str | None],
) -> tuple[Submission, str | None, bool, Exception | None]:
    witness, claimed = request.witness, False
    submission: Submission = "pending"
    dialog_closed, escape_sent, exit_started = False, False, False

    def ready() -> str | None:
        try:
            same = same_lead()
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
            if claimed:
                return f"the calling lead could not be verified ({exc}); retry"
            raise
        if not same:
            return "the calling lead changed before the quit was sent; retry"
        return busy()

    def claim() -> str | None:
        nonlocal claimed, submission
        claimed = request.advance("pending", "submitting", CLAIM_SECONDS)
        if claimed:
            submission = "submitting"
            return None
        return "another controller is already sending the quit; retry"

    try:
        attempt_origin.require_private_directory(witness.socket.parent.lstat())
        refused = busy()
        if refused is None:
            deadline = time.monotonic() + SEND_SECONDS
            outcome = request_quit(witness, environment, deadline, busy=ready, claim=claim)
            refused = outcome.refused
            dialog_closed = outcome.dialog_closed
            escape_sent = outcome.escape_sent
            exit_started = outcome.exit_started
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        if claimed:
            closed = isinstance(exc, UncertainSend) and exc.dialog_closed
            return "submitting", None, closed, None
        return (
            "pending",
            (
                f"the quit could not be prepared ({exc}); no input sent; retry, "
                "and if it stays this way, press Ctrl-D twice in its terminal"
            ),
            False,
            None,
        )
    commit_error: Exception | None = None
    if claimed:
        if refused is not None and exit_started:
            return "submitting", refused, dialog_closed, None
        target: Submission = "submitted" if refused is None else "pending"
        try:
            if request.advance("submitting", target, RELEASE_SECONDS):
                submission = target
            elif refused is None:
                commit_error = ValueError("submission state changed before recording send")
        except (OSError, ValueError, sqlite3.Error) as exc:
            if refused is not None:
                no_send = "No Ctrl-D was sent" if escape_sent else "No input was sent"
                return (
                    "submitting",
                    f"{refused}. {no_send}, but that could not be saved ({exc}); {BY_HAND}",
                    dialog_closed,
                    None,
                )
            commit_error = exc
    return submission, refused, dialog_closed, commit_error


def with_dialog_note(detail: str, dialog_closed: bool) -> str:
    if not dialog_closed or detail.startswith(DIALOG_CLOSED_PREFIX):
        return detail
    return f"{DIALOG_CLOSED_PREFIX}; {detail}"


def describe(
    states: Processes,
    submission: Submission,
    refused: str | None,
    *,
    dialog_closed: bool = False,
) -> str:
    if states.exited:
        return with_dialog_note(EXITED, dialog_closed)
    if states.native == "gone":
        return with_dialog_note(OWNERSHIP_REASONS["native-exited"], dialog_closed)
    return with_dialog_note(refused or ATTEMPTED[submission], dialog_closed)


def post_send_detail(
    states: Processes,
    submission: Submission,
    refused: str | None,
    exc: Exception,
    *,
    dialog_closed: bool = False,
) -> str:
    if states.exited:
        sent = (
            "the quit was sent"
            if submission == "submitted"
            else "a quit may already have been sent"
        )
        base = f"{sent} and {EXITED}, but the exit could not be recorded; retry"
    else:
        base = refused or ATTEMPTED[submission]
    return f"{with_dialog_note(base, dialog_closed)} (post-send check failed: {exc})"


def shutdown(directory: Path, action: Action, caller: Callable[[], str], native: Input) -> Result:
    attempt, kind, finish = action.attempt, action.kind, action.finish
    checked_id(attempt, "attempt ID")
    if finish is not None:
        if kind != "close":
            raise ValueError("a retirement cannot take a finish receipt")
        checked_id(finish, "finish receipt")
    source = store_identity(directory)
    if source is None:
        raise ValueError("dispatch state is missing")
    lead = caller()
    authority = Authority(directory, source, action, lead)
    with transaction(directory, initialize=False, timeout=1) as db:
        start = authority.origin(db)
        witness = attempt_origin.saved_terminal(db, attempt)
        receipt = record(db, start, kind, finish)
        submission, exited_at = db.execute(
            "SELECT submission,exited_at FROM attempt_origin_shutdowns WHERE receipt=?", (receipt,)
        ).fetchone()
    if exited_at is not None:
        gone = Processes("gone", "gone", "gone")
        return Result(attempt, receipt, submission, gone, True, EXITED)
    if witness is None:
        return Result(attempt, receipt, submission, Processes(), False, NO_TERMINAL)
    request = Request(authority, start, witness, receipt)
    states, refused, dialog_closed, commit_error = observe(witness), None, False, None
    exiting = states.native == "gone"
    if submission == "pending" and not exiting:
        submission, refused, dialog_closed, commit_error = send(
            request, native.environment, lambda: caller() == lead, lambda: native.busy(start)
        )
        exiting = refused is None
    if not states.exited:
        states = wait_for_exit(witness, EXIT_SECONDS if exiting else 0)
    if commit_error is not None:
        detail = post_send_detail(
            states, submission, refused, commit_error, dialog_closed=dialog_closed
        )
        raise PostSendError(
            Result(attempt, receipt, submission, states, False, detail), commit_error
        ) from commit_error
    try:
        if states.exited and caller() != lead:
            raise ValueError("the calling lead changed before recording exit")
        with transaction(directory, initialize=False, read_only=not states.exited, timeout=1) as db:
            submission = request.current(db)
            if states.exited:
                save_exit(db, kind, receipt)
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        if submission == "pending":
            raise
        detail = post_send_detail(states, submission, refused, exc, dialog_closed=dialog_closed)
        raise PostSendError(
            Result(attempt, receipt, submission, states, False, detail), exc
        ) from exc
    detail = describe(states, submission, refused, dialog_closed=dialog_closed)
    return Result(attempt, receipt, submission, states, states.exited, detail)


def verified_retire_exit(
    directory: Path, attempt: str, lead: str
) -> tuple[Result, Callable[[Path], bool]]:
    checked_id(attempt, "attempt ID")
    with transaction(directory, initialize=False, read_only=True) as db:
        authorize(db, Action(attempt, "retire"), lead)
        row = (
            db.execute(
                "SELECT receipt, submission, exited_at FROM attempt_origin_shutdowns "
                "WHERE attempt_id=? AND kind='retire'",
                (attempt,),
            ).fetchone()
            if table_exists(db, "attempt_origin_shutdowns")
            else None
        )
        if row is None or row[2] is None:
            raise not_exited_error(attempt)
        witness = attempt_origin.saved_terminal(db, attempt)
    states = observe(witness) if witness is not None else Processes()
    return (
        Result(
            attempt,
            checked_id(row[0], "shutdown receipt"),
            row[1],
            Processes("gone", "gone", "gone") if states.exited else states,
            True,
            EXITED,
        ),
        lambda _p: witness is not None and observe(witness).exited,
    )
