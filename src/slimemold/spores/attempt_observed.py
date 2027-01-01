import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from slimemold.adapters.antigravity import agy_transcript
from slimemold.adapters.antigravity.agy_transcript import Cursor
from slimemold.scheduler.clock_io import JSON, rows
from slimemold.spores.attempt_origin import OriginStart
from slimemold.spores.attempt_readiness import LATE_RECOVERY_GRACE, UnreadableReport, require_clean
from slimemold.spores.attempt_receipt import (
    Exchange,
    Failure,
    JoinMismatch,
    Progress,
    accept_receipt,
    create_exchange,
    find_exchange,
    generation_matches,
    joined,
    key_for,
    message,
    origin_for,
    progress,
    require_board,
    require_message,
    save,
)
from slimemold.spores.dispatch import checked_id, table_exists, transaction
from slimemold.spores.retirement_record import require_not_retired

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
WRONG_REPLY_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_wrong_startup_replies (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_answer_cursors(attempt_id)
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
        if exchange.deadline is None:
            exchange = replace(exchange, deadline=origin.deadline)
        return exchange, Prompt(body, reply, cursor)
    exchange = create_exchange(db, origin.attempt, deadline=origin.deadline)
    reply = f"STARTUP_ANSWER {exchange.challenge}"
    body = (
        "Startup check. Reply in plain text with exactly the line below, without using any tools."
        f"\n\n{reply}"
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
    wrong_reply: bool

    def progress(self) -> Progress:
        return replace(progress(self.origin, self.exchange), wrong_reply=self.wrong_reply)


def load_state(db: sqlite3.Connection, attempt: str) -> State:
    require_not_retired(db, attempt)
    origin = origin_for(db, attempt)
    exchange, prompt = load_prompt(db, origin)
    wrong_reply = (
        table_exists(db, "attempt_wrong_startup_replies")
        and db.execute(
            "SELECT 1 FROM attempt_wrong_startup_replies WHERE attempt_id=?", (attempt,)
        ).fetchone()
        is not None
    )
    return State(origin, exchange, prompt, wrong_reply)


@dataclass(frozen=True)
class Observation:
    exchange: Exchange
    send: tuple[str, ...] | None = None
    cursor: Cursor | None = None
    wrong_reply: bool = False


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


def require_hooklinesinker(report: JSON | None) -> JSON:
    if report is None:
        raise UnreadableReport("hooklinesinker sessions returned no response")
    if type(report.get("protocol")) is not int or report["protocol"] != 1:
        raise UnreadableReport("hooklinesinker sessions: unsupported protocol")
    problems = report.get("problems")
    if not isinstance(problems, list):
        raise UnreadableReport("hooklinesinker sessions: no problem list")
    require_clean("hooklinesinker sessions", "problems", problems)
    try:
        rows(report, "sessions")
    except ValueError as exc:
        raise UnreadableReport(str(exc)) from exc
    return report


def effective_deadline(origin: OriginStart, exchange: Exchange) -> int:
    return exchange.deadline if exchange.deadline is not None else origin.deadline


def with_late_grace(deadline: int, now: float) -> int:
    return int(now) + LATE_RECOVERY_GRACE if now >= deadline else deadline


def expired(origin: OriginStart, exchange: Exchange, now: float) -> Failure | None:
    if origin.failure is not None:
        return Failure.ORIGIN
    return Failure.DEADLINE if now >= effective_deadline(origin, exchange) else None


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

    def request(self, deadline: float, args: tuple[str, ...]) -> JSON | None:
        remaining = deadline - self.clock()
        return self.call(args, min(4, remaining)) if remaining > 0 else None

    def request_startup(self, deadline: int, args: tuple[str, ...]) -> JSON | None:
        remaining = deadline - self.clock()
        budget = min(4.0, remaining) if remaining > 0 else 4.0
        try:
            return self.call(args, budget)
        except UnreadableReport:
            raise
        except (OSError, TypeError, ValueError) as exc:
            raise UnreadableReport(str(exc)) from exc

    def original_session(self, origin: OriginStart, path: Path, deadline: float) -> JSON | None:
        report = self.request(deadline, ("hooklinesinker", "sessions", "--json"))
        return original_row(origin, report, path, unique_pid=True) if report is not None else None

    def bound(self, origin: OriginStart, path: Path, *, finish_deadline: int | None = None) -> bool:
        if finish_deadline is not None:
            board = self.request(finish_deadline, ("callboard", "who", "--json"))
            if not joined(origin, board):
                return False
            return self.original_session(origin, path, finish_deadline) is not None
        board = self.request_startup(origin.deadline, ("callboard", "who", "--json"))
        require_board(board)
        if not joined(origin, board):
            return False
        report = self.request_startup(origin.deadline, ("hooklinesinker", "sessions", "--json"))
        require_hooklinesinker(report)
        return (
            report is not None and original_row(origin, report, path, unique_pid=False) is not None
        )

    def inspect(self, origin: OriginStart, exchange: Exchange, prompt: Prompt) -> Observation:
        mid, cursor = exchange.message_id, prompt.cursor
        if mid is None or cursor is None:
            return Observation(exchange)
        deadline = effective_deadline(origin, exchange)
        receipt = self.request_startup(deadline, ("bellhop", "status", mid, "--json"))
        msg = require_message(receipt, sends=False)
        if msg.get("state") not in ("pending", "sending", "sent", "confirmed", "failed"):
            raise UnreadableReport("unexpected startup message state")
        fresh = observed_receipt(origin, replace(exchange, delivered=False), receipt)
        if fresh.failure is not None or not fresh.delivered:
            return Observation(fresh)
        if not exchange.delivered and not exchange.answered:
            fresh = replace(fresh, deadline=with_late_grace(deadline, self.clock()))
        current = agy_transcript.snapshot(cursor.path)
        envelope = f"[bellhop {mid} from {SENDER}] {prompt.body}"
        tail = current.suffix(cursor) if current is not None else None
        reply = agy_transcript.completed_reply(tail, envelope)
        if current is None or reply is None:
            return Observation(fresh)
        matches = reply == prompt.reply
        if not self.bound(origin, cursor.path):
            return Observation(replace(fresh, deadline=deadline) if matches else fresh)
        if agy_transcript.snapshot(cursor.path) != current:
            return Observation(fresh)
        return Observation(replace(fresh, answered=matches), wrong_reply=not matches)

    def observe(self, state: State) -> Observation:
        origin, exchange, prompt = state.origin, state.exchange, state.prompt
        session = origin.session
        if session is None or origin.process is None or origin.failure is not None:
            return Observation(exchange)
        path = agy_transcript.transcript_path(self.app_home, session)
        try:
            if not self.bound(origin, path) or (
                prompt.cursor is not None and prompt.cursor.path != path
            ):
                return Observation(exchange)
            if exchange.message_id is not None:
                return self.inspect(origin, exchange, prompt)
        except JoinMismatch:
            return Observation(replace(exchange, failure=Failure.JOIN))
        baseline = agy_transcript.snapshot(path)
        if baseline is None or (
            prompt.cursor is not None and baseline.suffix(prompt.cursor) is None
        ):
            return Observation(exchange)
        deadline = effective_deadline(origin, exchange)
        if prompt.cursor is None:
            exchange = replace(exchange, deadline=with_late_grace(deadline, self.clock()))
            cursor: Cursor | None = baseline.cursor()
        else:
            cursor = None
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
            if current.origin.failure is not None:
                updated = replace(current.exchange, failure=Failure.ORIGIN)
                send = None
            elif current != before:
                return current, None
            elif observed.exchange.terminal():
                updated, send = observed.exchange, None
            elif observed.send is None and (
                failure := expired(current.origin, observed.exchange, self.clock())
            ):
                updated = replace(current.exchange, failure=failure)
                send = None
            else:
                updated, send = observed.exchange, observed.send
                if observed.cursor is not None:
                    pin_cursor(db, attempt, observed.cursor)
                    prompt = replace(prompt, cursor=observed.cursor)
            saved = save(db, attempt, current.exchange, updated)
            wrong_reply = current.wrong_reply
            if observed.wrong_reply and not wrong_reply and current.origin.failure is None:
                db.execute(WRONG_REPLY_SCHEMA)
                db.execute("INSERT INTO attempt_wrong_startup_replies VALUES (?)", (attempt,))
                wrong_reply = True
            return State(current.origin, saved, prompt, wrong_reply), send

    def record_send(self, before: State, receipt: JSON | None) -> Progress:
        attempt = before.origin.attempt
        if receipt is not None or self.clock() >= min(
            before.origin.deadline, effective_deadline(before.origin, before.exchange)
        ):
            require_message(receipt, sends=True)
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
            if updated.message_id is not None and not updated.answered:
                updated = replace(
                    updated,
                    deadline=with_late_grace(effective_deadline(origin, updated), self.clock()),
                )
            if (
                updated.failure is None
                and not (updated.delivered and updated.answered)
                and (failure := expired(origin, updated, self.clock()) or exchange.failure)
            ):
                updated = replace(updated, failure=failure, delivered=exchange.delivered)
            return replace(current, exchange=save(db, attempt, exchange, updated)).progress()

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
        deadline = effective_deadline(current.origin, current.exchange)
        return self.record_send(current, self.request_startup(deadline, send))
