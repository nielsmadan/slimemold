import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from slimemold import agy_transcript
from slimemold.agy_transcript import Cursor
from slimemold.attempt_origin import OriginStart
from slimemold.attempt_receipt import (
    Exchange,
    Failure,
    JoinMismatch,
    Progress,
    accept_receipt,
    find_exchange,
    generation_matches,
    joined,
    key_for,
    load,
    message,
    origin_for,
    progress,
    save,
)
from slimemold.clock_io import JSON, rows
from slimemold.dispatch import checked_id, transaction
from slimemold.retirement_record import require_not_retired

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_answer_cursors (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_receipt_exchanges(attempt_id),
    body TEXT NOT NULL,
    reply TEXT NOT NULL,
    path TEXT,
    device INTEGER,
    inode INTEGER,
    length INTEGER,
    digest TEXT
) STRICT
"""
SENDER = "slimemold"
Call = Callable[[tuple[str, ...], float], JSON | None]


@dataclass(frozen=True)
class Prompt:
    body: str
    reply: str
    cursor: Cursor | None = None

    def send_command(
        self, origin: OriginStart, exchange: Exchange, session: str
    ) -> tuple[str, ...]:
        return send_command(key_for(origin, exchange), session, self.body)


def send_command(key: str, session: str, body: str) -> tuple[str, ...]:
    return (
        "bellhop",
        "send",
        "--key",
        key,
        session,
        body,
        "--from",
        SENDER,
        "--session-only",
        "--json",
    )


def load_prompt(db: sqlite3.Connection, origin: OriginStart) -> tuple[Exchange, Prompt]:
    db.execute(SCHEMA)
    row = db.execute(
        "SELECT body, reply, path, device, inode, length, digest "
        "FROM attempt_answer_cursors WHERE attempt_id=?",
        (origin.attempt,),
    ).fetchone()
    exchange = find_exchange(db, origin.attempt)
    if row is not None and exchange is not None:
        body, reply, path, device, inode, length, digest = row
        cursor = Cursor(Path(path), device, inode, length, digest) if path is not None else None
        return exchange, Prompt(body, reply, cursor)
    if exchange is not None:
        raise ValueError("supplied-evidence exchange has no observed pre-send boundary")
    exchange = load(db, origin.attempt)
    reply = f"STARTUP_ANSWER {origin.key[0]} {exchange.challenge}"
    body = (
        f"Startup check for {origin.key[0]}. "
        f"Reply in plain text with exactly this line, without using any tools: {reply}"
    )
    db.execute(
        "INSERT INTO attempt_answer_cursors (attempt_id,body,reply) VALUES (?,?,?)",
        (origin.attempt, body, reply),
    )
    return exchange, Prompt(body, reply)


@dataclass(frozen=True)
class State:
    origin: OriginStart
    exchange: Exchange
    prompt: Prompt

    def progress(self) -> Progress:
        return progress(self.origin, self.exchange)


def load_state(db: sqlite3.Connection, attempt: str) -> State:
    require_not_retired(db, attempt)
    origin = origin_for(db, attempt)
    exchange, prompt = load_prompt(db, origin)
    return State(origin, exchange, prompt)


@dataclass(frozen=True)
class Observation:
    exchange: Exchange
    send: tuple[str, ...] | None = None
    cursor: Cursor | None = None


def pin_cursor(db: sqlite3.Connection, attempt: str, cursor: Cursor) -> None:
    db.execute(
        "UPDATE attempt_answer_cursors SET path=?,device=?,inode=?,length=?,digest=? "
        "WHERE attempt_id=? AND path IS NULL",
        (str(cursor.path), cursor.device, cursor.inode, cursor.length, cursor.digest, attempt),
    )


def report_problem(report: JSON | None) -> str | None:
    if report is None:
        return "no report"
    if type(report.get("protocol")) is not int or report["protocol"] != 1:
        return "unsupported protocol"
    problems = report.get("problems")
    if not isinstance(problems, list):
        return "no problem list"
    return f"{len(problems)} recent problem(s) on this machine" if problems else None


def original_row(
    origin: OriginStart, report: JSON, path: Path, *, unique_pid: bool = False
) -> JSON | None:
    process = origin.process
    if process is None or origin.session is None or report_problem(report) is not None:
        return None
    try:
        sessions = rows(report, "sessions")
    except ValueError:
        return None
    matches = []
    for row in sessions:
        session, observed = row.get("session"), row.get("process")
        same_pid = (
            row.get("running") is True
            and isinstance(observed, dict)
            and observed.get("pid") == process.pid
        )
        if not isinstance(session, dict):
            if unique_pid and same_pid:
                return None
            continue
        if session.get("id") == origin.session or (
            same_pid and (unique_pid or row.get("agent") == origin.key[1])
        ):
            matches.append(row)
    if len(matches) != 1:
        return None
    row = matches[0]
    session, observed = row["session"], row.get("process")
    matched = (
        row.get("agent") == origin.key[1]
        and row.get("running") is True
        and "remoteHost" in row
        and row["remoteHost"] is None
        and session.get("id") == origin.session
        and session.get("transcriptPath") == str(path)
        and isinstance(observed, dict)
        and generation_matches(
            {"pid": observed.get("pid"), "started_at": observed.get("startedAt")}, process
        )
        is True
    )
    return row if matched else None


def expired(origin: OriginStart, now: float) -> Failure | None:
    if origin.failure is not None:
        return Failure.ORIGIN
    return Failure.DEADLINE if now >= origin.deadline else None


def observed_receipt(
    origin: OriginStart, exchange: Exchange, receipt: JSON | None, *, key: str | None = None
) -> Exchange:
    if receipt is None or origin.process is None:
        return exchange
    msg = message(receipt, sends=exchange.message_id is None)
    if msg is None or msg.get("sender") != SENDER:
        return exchange
    return accept_receipt(origin, origin.process, exchange, receipt, key=key)


@dataclass(frozen=True)
class Controller:
    directory: Path
    app_home: Path
    call: Call
    clock: Callable[[], float] = time.time

    def request(self, deadline: int, args: tuple[str, ...]) -> JSON | None:
        remaining = deadline - self.clock()
        return self.call(args, min(4, remaining)) if remaining > 0 else None

    def bound(self, origin: OriginStart, path: Path, *, finish_deadline: int | None = None) -> bool:
        deadline = origin.deadline if finish_deadline is None else finish_deadline
        board = self.request(deadline, ("callboard", "who", "--json"))
        if not joined(origin, board):
            return False
        report = self.request(deadline, ("hooklinesinker", "sessions", "--json"))
        return (
            report is not None
            and original_row(origin, report, path, unique_pid=finish_deadline is not None)
            is not None
        )

    def inspect(self, origin: OriginStart, exchange: Exchange, prompt: Prompt) -> Exchange:
        mid, cursor = exchange.message_id, prompt.cursor
        if mid is None or cursor is None:
            return exchange
        receipt = self.request(origin.deadline, ("bellhop", "status", mid, "--json"))
        fresh = observed_receipt(origin, replace(exchange, delivered=False), receipt)
        if not fresh.delivered:
            return fresh
        current = agy_transcript.snapshot(cursor.path)
        envelope = f"[bellhop {mid} from {SENDER}] {prompt.body}"
        if current is None or not agy_transcript.answered(
            current.suffix(cursor), envelope, prompt.reply
        ):
            return fresh
        if not self.bound(origin, cursor.path) or agy_transcript.snapshot(cursor.path) != current:
            return fresh
        return replace(fresh, answered=True)

    def observe(self, state: State) -> Observation:
        origin, exchange, prompt = state.origin, state.exchange, state.prompt
        session = origin.session
        if session is None or origin.process is None or expired(origin, self.clock()):
            return Observation(exchange)
        path = agy_transcript.transcript_path(self.app_home, session)
        try:
            if not self.bound(origin, path) or (
                prompt.cursor is not None and prompt.cursor.path != path
            ):
                return Observation(exchange)
            if exchange.message_id is not None:
                return Observation(self.inspect(origin, exchange, prompt))
        except JoinMismatch:
            return Observation(replace(exchange, failure=Failure.JOIN))
        baseline = agy_transcript.snapshot(path)
        if baseline is None or (
            prompt.cursor is not None and baseline.suffix(prompt.cursor) is None
        ):
            return Observation(exchange)
        cursor = baseline.cursor() if prompt.cursor is None else None
        return Observation(exchange, prompt.send_command(origin, exchange, session), cursor)

    def reconcile(
        self, before: State, observed: Observation
    ) -> tuple[State, tuple[str, ...] | None]:
        attempt = before.origin.attempt
        with transaction(self.directory, initialize=False) as db:
            current = load_state(db, attempt)
            if current.exchange.terminal():
                return current, None
            prompt = current.prompt
            if failure := expired(current.origin, self.clock()):
                updated = replace(current.exchange, failure=failure)
                send = None
            elif current != before:
                return current, None
            else:
                updated, send = observed.exchange, observed.send
                if observed.cursor is not None:
                    pin_cursor(db, attempt, observed.cursor)
                    prompt = replace(prompt, cursor=observed.cursor)
            saved = save(db, attempt, current.exchange, updated)
            return State(current.origin, saved, prompt), send

    def record_send(self, before: State, receipt: JSON | None) -> Progress:
        attempt = before.origin.attempt
        with transaction(self.directory, initialize=False) as db:
            current = load_state(db, attempt)
            origin, exchange = current.origin, current.exchange
            if (
                origin != before.origin
                or current.prompt != before.prompt
                or exchange.challenge != before.exchange.challenge
                or exchange.message_id is not None
                or exchange.failure not in (None, Failure.DEADLINE)
            ):
                return current.progress()
            updated = observed_receipt(origin, exchange, receipt)
            if failure := expired(origin, self.clock()) or exchange.failure:
                updated = replace(updated, failure=failure, delivered=exchange.delivered)
            return progress(origin, save(db, attempt, exchange, updated))

    def step(self, attempt: str) -> Progress:
        checked_id(attempt, "attempt ID")
        with transaction(self.directory, initialize=False) as db:
            before = load_state(db, attempt)
        if before.exchange.terminal():
            return before.progress()
        current, send = self.reconcile(before, self.observe(before))
        if send is None:
            return current.progress()
        # Commit the cursor before Bellhop can receive the first keyed send.
        return self.record_send(current, self.request(current.origin.deadline, send))
