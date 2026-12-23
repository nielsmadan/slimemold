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
        return (
            "bellhop",
            "send",
            "--key",
            key_for(origin, exchange),
            session,
            self.body,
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


def pin_cursor(db: sqlite3.Connection, attempt: str, cursor: Cursor) -> None:
    db.execute(
        "UPDATE attempt_answer_cursors SET path=?,device=?,inode=?,length=?,digest=? "
        "WHERE attempt_id=? AND path IS NULL",
        (str(cursor.path), cursor.device, cursor.inode, cursor.length, cursor.digest, attempt),
    )


def original_report(origin: OriginStart, report: JSON, path: Path) -> bool:
    process = origin.process
    if (
        process is None
        or origin.session is None
        or type(report.get("protocol")) is not int
        or report["protocol"] != 1
        or report.get("problems") != []
    ):
        return False
    try:
        sessions = rows(report, "sessions")
    except ValueError:
        return False
    matches = []
    for row in sessions:
        session, observed = row.get("session"), row.get("process")
        if not isinstance(session, dict):
            continue
        if session.get("id") == origin.session or (
            row.get("agent") == origin.key[1]
            and row.get("running") is True
            and isinstance(observed, dict)
            and observed.get("pid") == process.pid
        ):
            matches.append(row)
    if len(matches) != 1:
        return False
    row = matches[0]
    session, observed = row["session"], row.get("process")
    return (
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


def expired(origin: OriginStart, now: float) -> Failure | None:
    if origin.failure is not None:
        return Failure.ORIGIN
    return Failure.DEADLINE if now >= origin.deadline else None


def observed_receipt(origin: OriginStart, exchange: Exchange, receipt: JSON | None) -> Exchange:
    if receipt is None or origin.process is None:
        return exchange
    msg = message(receipt, sends=exchange.message_id is None)
    if msg is None or msg.get("sender") != SENDER:
        return exchange
    return accept_receipt(origin, origin.process, exchange, receipt)


@dataclass(frozen=True)
class Controller:
    directory: Path
    app_home: Path
    call: Call
    clock: Callable[[], float] = time.time

    def request(self, origin: OriginStart, args: tuple[str, ...]) -> JSON | None:
        remaining = origin.deadline - self.clock()
        return self.call(args, min(4, remaining)) if remaining > 0 else None

    def bound(self, origin: OriginStart, path: Path) -> bool:
        board = self.request(origin, ("callboard", "who", "--json"))
        if not joined(origin, board):
            return False
        report = self.request(origin, ("hooklinesinker", "sessions", "--json"))
        return report is not None and original_report(origin, report, path)

    def inspect(self, origin: OriginStart, exchange: Exchange, prompt: Prompt) -> Exchange:
        mid, cursor = exchange.message_id, prompt.cursor
        if mid is None or cursor is None:
            return exchange
        receipt = self.request(origin, ("bellhop", "status", mid, "--json"))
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

    def advance(
        self, db: sqlite3.Connection, origin: OriginStart, exchange: Exchange, prompt: Prompt
    ) -> tuple[Exchange, tuple[str, ...] | None]:
        session = origin.session
        if session is None or origin.process is None:
            return exchange, None
        path = agy_transcript.transcript_path(self.app_home, session)
        if not self.bound(origin, path) or (
            prompt.cursor is not None and prompt.cursor.path != path
        ):
            return exchange, None
        if exchange.message_id is not None:
            return self.inspect(origin, exchange, prompt), None
        baseline = agy_transcript.snapshot(path)
        if baseline is None:
            return exchange, None
        if prompt.cursor is None:
            pin_cursor(db, origin.attempt, baseline.cursor())
        elif baseline.suffix(prompt.cursor) is None:
            return exchange, None
        return exchange, prompt.send_command(origin, exchange, session)

    def step(self, attempt: str) -> Progress:
        checked_id(attempt, "attempt ID")
        with transaction(self.directory, initialize=False) as db:
            origin = origin_for(db, attempt)
            exchange, prompt = load_prompt(db, origin)
            if exchange.terminal():
                return progress(origin, exchange)
            send = None
            updated = exchange
            if expired(origin, self.clock()) is None:
                try:
                    updated, send = self.advance(db, origin, exchange, prompt)
                except JoinMismatch:
                    updated = replace(exchange, failure=Failure.JOIN)
            if failure := expired(origin, self.clock()):
                updated, send = replace(exchange, failure=failure), None
            exchange = save(db, attempt, exchange, updated)
        if send is None:
            return progress(origin, exchange)
        # The cursor transaction must commit before the first keyed send can reach Bellhop.
        receipt = self.request(origin, send)
        with transaction(self.directory, initialize=False) as db:
            origin = origin_for(db, attempt)
            exchange, _ = load_prompt(db, origin)
            if exchange.terminal():
                return progress(origin, exchange)
            if failure := expired(origin, self.clock()):
                updated = replace(exchange, failure=failure)
            elif exchange.message_id is None:
                updated = observed_receipt(origin, exchange, receipt)
            else:
                updated = exchange
            return progress(origin, save(db, attempt, exchange, updated))
