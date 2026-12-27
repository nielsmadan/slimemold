import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from slimemold.runtime.leftover_sessions import Generation
from slimemold.scheduler.clock_io import JSON, rows
from slimemold.spores.attempt_origin import OriginStart, stored
from slimemold.spores.attempt_readiness import (
    UnreadableReport,
    envelope,
    rejected_push,
    require_clean,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_receipt_exchanges (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_origin_starts(attempt_id),
    challenge TEXT NOT NULL UNIQUE,
    message_id TEXT UNIQUE,
    pin TEXT NOT NULL CHECK (pin IN ('unknown','present','missing')),
    delivered INTEGER NOT NULL CHECK (delivered IN (0,1)),
    answered INTEGER NOT NULL CHECK (answered IN (0,1)),
    failure TEXT,
    CHECK (delivered=0 OR (message_id IS NOT NULL AND pin='present'))
) STRICT
"""
DEADLINE_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_receipt_deadlines (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_receipt_exchanges(attempt_id),
    deadline INTEGER NOT NULL CHECK (deadline > 0)
) STRICT
"""
STAMP = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]+))?(?:Z|\+00:00)"
)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MESSAGE_ID = re.compile(r"bh_[0-9a-f]{12}")


class Failure(StrEnum):
    ORIGIN = "origin-failed"
    DEADLINE = "deadline-expired"
    JOIN = "joined-route-mismatch"
    TARGET = "receipt-target-mismatch"
    GENERATION = "receipt-generation-mismatch"
    ID = "message-id-mismatch"
    DELIVERY = "delivery-failed"


class JoinMismatch(ValueError):
    pass


class Pin(StrEnum):
    UNKNOWN = "unknown"
    PRESENT = "present"
    MISSING = "missing"


@dataclass(frozen=True)
class Exchange:
    challenge: str
    message_id: str | None = None
    pin: Pin = Pin.UNKNOWN
    delivered: bool = False
    answered: bool = False
    failure: Failure | None = None
    deadline: int | None = None

    def terminal(self) -> bool:
        return self.failure is not None or (self.delivered and self.answered)


@dataclass(frozen=True)
class Progress:
    state: Literal["waiting", "ready", "failed"]
    deadline: int
    session: str | None
    process: Generation | None
    exchange: Exchange
    wrong_reply: bool = False


def saved_deadline(db: sqlite3.Connection, attempt: str) -> int | None:
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempt_receipt_deadlines'"
    ).fetchone():
        return None
    row = db.execute(
        "SELECT deadline FROM attempt_receipt_deadlines WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    return int(row[0]) if row is not None else None


def find_exchange(db: sqlite3.Connection, attempt: str) -> Exchange | None:
    db.execute(SCHEMA)
    row = db.execute(
        "SELECT challenge,message_id,pin,delivered,answered,failure "
        "FROM attempt_receipt_exchanges WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    challenge, message_id, pin, delivered, answered, failure = row
    return Exchange(
        challenge,
        message_id,
        Pin(pin),
        bool(delivered),
        bool(answered),
        Failure(failure) if failure is not None else None,
        saved_deadline(db, attempt),
    )


def create_exchange(
    db: sqlite3.Connection, attempt: str, *, deadline: int | None = None
) -> Exchange:
    db.execute(SCHEMA)
    exchange = Exchange(uuid4().hex, deadline=deadline)
    db.execute(
        "INSERT INTO attempt_receipt_exchanges VALUES (?,?,NULL,'unknown',0,0,NULL)",
        (attempt, exchange.challenge),
    )
    return exchange


def require_board(board: JSON | None) -> JSON:
    if board is None:
        raise UnreadableReport("callboard who returned no response")
    data = envelope(board, ("callboard", "who"))
    try:
        rows(data, "participants")
    except ValueError as exc:
        raise UnreadableReport(str(exc)) from exc
    return data


def require_message(reply: JSON | None, *, sends: bool) -> JSON:
    action = "send" if sends else "status"
    if reply is None:
        raise UnreadableReport(f"bellhop {action} returned no response")
    if sends and rejected_push(reply):
        warnings = reply.get("warnings", [])
        if not isinstance(warnings, list):
            raise UnreadableReport("incomplete bellhop send response")
        require_clean("bellhop send", "warnings", warnings)
    else:
        envelope(reply, ("bellhop", action))
    if sends:
        msg = reply.get("message")
        if not isinstance(msg, dict):
            raise UnreadableReport("incomplete bellhop send response")
        return msg
    try:
        messages = rows(reply, "messages")
    except ValueError as exc:
        raise UnreadableReport(str(exc)) from exc
    if len(messages) != 1:
        raise UnreadableReport("incomplete bellhop status response")
    return messages[0]


def joined(origin: OriginStart, board: JSON | None) -> bool:
    if origin.session is None or board is None:
        return False
    try:
        people = rows(envelope(board, ("callboard", "who")), "participants")
    except ValueError:
        return False
    handles = [p for p in people if p.get("handle") == origin.key[0]]
    routes = [p for p in people if p.get("route") == origin.session]
    if not handles or (len(handles) == 1 and handles[0].get("route") is None):
        return False
    if len(handles) != 1 or handles != routes or handles[0].get("kind") != "agent":
        raise JoinMismatch(Failure.JOIN)
    return True


def generation_matches(raw: object, process: Generation) -> bool | None:
    if not isinstance(raw, dict):
        return None
    pid, started = raw.get("pid"), raw.get("started_at")
    if type(pid) is not int or pid <= 0 or not isinstance(started, str):
        return None
    match = STAMP.fullmatch(started)
    if match is None:
        return None
    try:
        whole = (datetime.fromisoformat(match[1]).replace(tzinfo=UTC) - EPOCH).total_seconds()
    except ValueError:
        return None
    return pid == process.pid and whole == process.started_at and not (match[2] or "").strip("0")


def message(reply: JSON, *, sends: bool) -> JSON | None:
    if reply.get("warnings", []) != []:
        return None
    if not (sends and rejected_push(reply)) and (
        type(reply.get("schema_version")) is not int
        or reply["schema_version"] != 1
        or reply.get("status") != "ok"
    ):
        return None
    if sends:
        msg = reply.get("message")
        return msg if isinstance(msg, dict) else None
    try:
        messages = rows(reply, "messages")
    except ValueError:
        return None
    return messages[0] if len(messages) == 1 else None


def key_for(origin: OriginStart, exchange: Exchange) -> str:
    return f"startup-{origin.attempt}-{exchange.challenge}"


def accept_receipt(
    origin: OriginStart,
    process: Generation,
    exchange: Exchange,
    reply: JSON,
    *,
    key: str | None = None,
) -> Exchange:
    msg = message(reply, sends=exchange.message_id is None)
    if msg is None:
        return exchange
    mid, state, target = msg.get("id"), msg.get("state"), msg.get("target")
    if (
        not isinstance(mid, str)
        or not MESSAGE_ID.fullmatch(mid)
        or not isinstance(target, dict)
        or state not in ("pending", "sending", "sent", "confirmed", "failed")
    ):
        return exchange
    fields = (
        (msg, "key", key if key is not None else key_for(origin, exchange)),
        (target, "kind", "session"),
        (target, "session_id", origin.session),
        (target, "harness", origin.key[1]),
    )
    failure = mismatch(exchange, mid, (*fields, (target, "agent", None)))
    if failure is not None:
        return replace(exchange, failure=failure)
    if any(field not in obj for obj, field, _ in fields):
        return exchange
    generation = generation_matches(target.get("process_generation"), process)
    if generation is False:
        return replace(exchange, failure=Failure.GENERATION)
    pending_null = (
        state == "pending"
        and "process_generation" in target
        and target["process_generation"] is None
    )
    if exchange.pin == Pin.MISSING or (
        generation is None and not (pending_null and exchange.pin == Pin.UNKNOWN)
    ):
        pin = Pin.MISSING
    else:
        pin = Pin.PRESENT if generation is True else Pin.UNKNOWN
    return replace(
        exchange,
        message_id=mid,
        pin=pin,
        delivered=state == "confirmed" and pin == Pin.PRESENT,
        failure=Failure.DELIVERY if state == "failed" else None,
    )


def mismatch(
    exchange: Exchange, mid: str, fields: tuple[tuple[JSON, str, str | None], ...]
) -> Failure | None:
    if exchange.message_id not in (None, mid):
        return Failure.ID
    if any(field in obj and obj[field] != expected for obj, field, expected in fields):
        return Failure.TARGET
    return None


def origin_for(db: sqlite3.Connection, attempt: str) -> OriginStart:
    origin = stored(db, attempt)
    if origin is None or origin.key[1] != "antigravity":
        raise ValueError("missing Antigravity origin reservation")
    return origin


def save(db: sqlite3.Connection, attempt: str, previous: Exchange, exchange: Exchange) -> Exchange:
    if (
        exchange.message_id != previous.message_id
        and db.execute(
            "SELECT 1 FROM attempt_receipt_exchanges WHERE message_id=?", (exchange.message_id,)
        ).fetchone()
        is not None
    ):
        exchange = replace(previous, failure=Failure.ID)
    db.execute(
        "UPDATE attempt_receipt_exchanges SET message_id=?, pin=?, delivered=?, "
        "answered=?, failure=? WHERE attempt_id=?",
        (
            exchange.message_id,
            exchange.pin,
            exchange.delivered,
            exchange.answered,
            exchange.failure,
            attempt,
        ),
    )
    if exchange.deadline is not None and exchange.deadline != previous.deadline:
        db.execute(DEADLINE_SCHEMA)
        db.execute(
            "INSERT INTO attempt_receipt_deadlines (attempt_id, deadline) VALUES (?,?) "
            "ON CONFLICT(attempt_id) DO UPDATE SET deadline=excluded.deadline",
            (attempt, exchange.deadline),
        )
    return exchange


def progress(origin: OriginStart, exchange: Exchange) -> Progress:
    state: Literal["waiting", "ready", "failed"] = (
        "failed" if exchange.failure else "ready" if exchange.terminal() else "waiting"
    )
    deadline = exchange.deadline if exchange.deadline is not None else origin.deadline
    return Progress(state, deadline, origin.session, origin.process, exchange)
