import json
import os
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

from slimemold.runtime.events import printable
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.self_exit import Process, ancestors, processes, startup_processes
from slimemold.scheduler.clock_io import JSON, inventory, message_object, rows
from slimemold.spores.attempt_members import (
    PinnedLaunch,
    ProcessPin,
    recover_launch,
    require_attempt,
)
from slimemold.spores.attempt_origin import require_ordinary
from slimemold.spores.dispatch import checked_id, table_exists, transaction

Call = Callable[[tuple[str, ...]], JSON]

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_readiness (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    deadline INTEGER NOT NULL, challenge TEXT NOT NULL UNIQUE,
    session TEXT, delivered INTEGER NOT NULL CHECK (delivered IN (0,1)),
    answered INTEGER NOT NULL CHECK (answered IN (0,1)), failure TEXT,
    CHECK (session IS NOT NULL OR (delivered=0 AND answered=0))
) STRICT
"""


@dataclass(frozen=True)
class Readiness:
    state: str
    detail: str
    session: str | None


@dataclass(frozen=True)
class Exchange:
    deadline: int
    challenge: str
    session: str | None
    delivered: bool
    answered: bool
    failure: str | None

    def result(self) -> Readiness:
        if self.failure:
            return Readiness("failed", self.failure, self.session)
        if self.delivered and self.answered:
            return Readiness("ready", "startup reply verified", self.session)
        detail = "waiting for startup reply" if self.session else "waiting for joined session"
        if self.answered:
            detail = "waiting for delivery confirmation"
        return Readiness("waiting", detail, self.session)


def saved_exchange(db: sqlite3.Connection, attempt: str) -> Exchange | None:
    if not table_exists(db, "attempt_readiness"):
        return None
    row = db.execute(
        "SELECT deadline, challenge, session, delivered, answered, failure "
        "FROM attempt_readiness WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    return Exchange(*row) if row is not None else None


def create_exchange(db: sqlite3.Connection, attempt: str, deadline: int | None) -> Exchange:
    if type(deadline) is not int or deadline <= 0:
        raise ValueError("expected an initialized startup check and a positive deadline")
    exchange = Exchange(deadline, uuid4().hex, None, False, False, None)
    db.execute(SCHEMA)
    db.execute(
        "INSERT INTO attempt_readiness VALUES (?,?,?,NULL,0,0,NULL)",
        (attempt, deadline, exchange.challenge),
    )
    return exchange


def load_exchange(db: sqlite3.Connection, attempt: str, deadline: int | None) -> Exchange:
    require_ordinary(db, attempt)
    return saved_exchange(db, attempt) or create_exchange(db, attempt, deadline)


def update(
    directory: Path,
    attempt: str,
    *,
    deadline: int | None = None,
    change: Callable[[Exchange], Exchange] | None = None,
    expire: bool = True,
) -> Exchange:
    checked_id(attempt, "attempt ID")
    with transaction(directory, initialize=False) as db:
        require_attempt(db, attempt)
        exchange = load_exchange(db, attempt, deadline)
        if exchange.result().state != "waiting":
            return exchange
        if expire and time.time() >= exchange.deadline:
            detail = (
                "startup reply timed out" if exchange.session else "no verified join by deadline"
            )
            if exchange.answered:
                detail = "startup delivery was not confirmed by deadline"
            updated = replace(exchange, failure=detail)
        elif change is not None:
            updated = change(exchange)
        else:
            return exchange
        db.execute(
            "UPDATE attempt_readiness SET deadline=?, session=?, delivered=?, answered=?, "
            "failure=? WHERE attempt_id=?",
            (
                updated.deadline,
                updated.session,
                updated.delivered,
                updated.answered,
                updated.failure,
                attempt,
            ),
        )
        return updated


def record_start_failure(directory: Path, attempt: str, reason: str) -> Exchange:
    checked_id(attempt, "attempt ID")
    with transaction(directory, initialize=False) as db:
        require_attempt(db, attempt)
        exchange = load_exchange(db, attempt, None)
        if exchange.result().state != "waiting":
            return exchange
        db.execute("UPDATE attempt_readiness SET failure=? WHERE attempt_id=?", (reason, attempt))
        return replace(exchange, failure=reason)


TRANSPORTS = {
    "pi": ("pi-extension",),
    "codex": ("codex-app-server",),
    "claude": ("claude-relay", "claude-socket"),
}


NOTE_CHARS = 200


class RouteMismatch(ValueError):
    pass


class UnreadableReport(ValueError):
    pass


def require_clean(command: str, field: str, notes: list[object]) -> None:
    if notes:
        first = notes[0].get("message") if isinstance(notes[0], dict) else notes[0]
        raise UnreadableReport(
            f"{command} answered with {field}, so this check cannot rely on it; "
            f"try again once the {field} clear. First: {printable(first)[:NOTE_CHARS]}"
        )


def envelope(data: JSON, args: tuple[str, ...]) -> JSON:
    command = f"{args[0]} {args[1]}"
    warnings = [] if args[:2] == ("bellhop", "sessions") else data.get("warnings") or []
    if (
        type(data.get("schema_version")) is not int
        or data["schema_version"] != 1
        or data.get("status") != "ok"
        or not isinstance(warnings, list)
    ):
        raise UnreadableReport(f"incomplete {command} response")
    require_clean(command, "warnings", warnings)
    return data


def rejected_push(reply: JSON) -> bool:
    error = reply.get("error")
    message = reply.get("message")
    return (
        type(reply.get("schema_version")) is int
        and reply["schema_version"] == 1
        and reply.get("status") == "error"
        and not reply.get("warnings", [])
        and isinstance(error, dict)
        and error.get("code") == "push_rejected"
        and isinstance(message, dict)
        and message.get("state") == "failed"
    )


def retain_refusal(reply: JSON) -> bool:
    return (
        type(reply.get("protocol")) is int
        and reply["protocol"] == 1
        and isinstance(reply.get("bindingId"), str)
        and reply.get("retained") is False
        and isinstance(reply.get("problems"), list)
    )


def session_command(
    args: tuple[str, ...], *, env: Mapping[str, str] | None = None, timeout: float = 12
) -> JSON:
    result = subprocess.run(
        args,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode:
        if result.returncode == 1 and args[:2] == ("bellhop", "send"):
            with suppress(json.JSONDecodeError):
                reply = json.loads(result.stdout)
                if isinstance(reply, dict) and rejected_push(reply):
                    return reply
        if result.returncode == 1 and args[:3] == ("hooklinesinker", "sessions", "retain"):
            with suppress(json.JSONDecodeError):
                reply = json.loads(result.stdout)
                if isinstance(reply, dict) and retain_refusal(reply):
                    return reply
        result.check_returncode()
    try:
        reply = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise UnreadableReport(f"{args[0]} {args[1]} returned invalid JSON") from exc
    if not isinstance(reply, dict):
        raise UnreadableReport(f"{args[0]} {args[1]} returned an invalid response")
    return reply


def service(call: Call, *args: str) -> JSON:
    return envelope(call((*args, "--json")), args)


def harness_process(launch: PinnedLaunch) -> ProcessPin:
    return next(
        p
        for p in launch.processes
        if p.role == Kind.PI or (p.role in (Kind.CODEX_SERVER, Kind.CLAUDE) and p.part == "child")
    )


def live(
    launch: PinnedLaunch, *, phase: str = "readiness", deadline: int | None = None
) -> dict[int, Process]:
    table = processes() if deadline is None else startup_processes(processes, deadline)
    if reason := launch.process_mismatch(table, phase=phase):
        raise RouteMismatch(reason)
    return table


def report_problems(report: JSON) -> list[object]:
    problems = report.get("problems")
    if (
        type(report.get("protocol")) is not int
        or report["protocol"] != 1
        or not isinstance(problems, list)
    ):
        raise UnreadableReport("incomplete native session report")
    return problems


def _rows(obj: JSON, key: str) -> list[JSON]:
    try:
        return rows(obj, key)
    except ValueError as exc:
        raise UnreadableReport(str(exc)) from exc


def local_rows(report: JSON, harness: str) -> list[JSON]:
    return [
        row
        for row in _rows(report, "sessions")
        if row.get("agent") == harness and row.get("running") is True and row["remoteHost"] is None
    ]


def generation_row(report: JSON, harness: str, sid: str, pin: ProcessPin) -> JSON | None:
    require_clean("hooklinesinker sessions", "problems", report_problems(report))
    candidates = []
    matches = []
    for row in local_rows(report, harness):
        proc, session = row["process"], row["session"]
        if not isinstance(proc, dict) or not isinstance(session, dict):
            raise TypeError("invalid native session report")
        if type(proc.get("pid")) is int and proc["pid"] == pin.pid:
            candidates.append(row)
        if session.get("id") == sid:
            matches.append(row)
    if not candidates and not matches:
        return None
    if len(candidates) != 1 or matches != candidates:
        raise RouteMismatch("native session does not uniquely match the pinned harness process")
    row = candidates[0]
    stamp = datetime.fromisoformat(row["process"]["startedAt"])
    if (
        stamp.tzinfo is None
        or stamp.timestamp() != pin.started_at
        or type(row.get("protocol")) is not int
        or row["protocol"] != 1
    ):
        raise RouteMismatch("native session reports a different process generation")
    return row


def reports_generation(
    call: Call, harness: str, sid: str, pin: ProcessPin, *, settled: bool = False
) -> bool:
    row = generation_row(call(("hooklinesinker", "sessions", "--json")), harness, sid, pin)
    if row is None:
        return False
    if not settled:
        return True
    activity = row.get("activity")
    return (
        row.get("phase") == "idle"
        and isinstance(activity, dict)
        and type(activity.get("subagents")) is int
        and activity["subagents"] == 0
    )


def joined_handle(call: Call, launch: PinnedLaunch, attempt: str, *, caller: bool) -> str | None:
    agent, harness, _ = launch.key
    board = service(call, "callboard", "who")
    people = _rows(board, "participants")
    handles = [p for p in people if p.get("handle") == agent]
    if not handles:
        return None
    if len(handles) != 1 or handles[0].get("kind") != "agent":
        raise RouteMismatch("task handle is ambiguous or belongs to a different participant")
    sid = handles[0]["route"]
    if sid is None:
        return None
    try:
        canonical = str(UUID(sid)) if isinstance(sid, str) else None
    except ValueError:
        canonical = None
    if not canonical or sid != canonical or sum(p.get("route") == sid for p in people) != 1:
        raise RouteMismatch("task handle has no unique native route")
    if harness != "codex" and sid != str(UUID(attempt)):
        raise RouteMismatch(f"task handle routes to a different {harness.capitalize()} session")
    if caller:
        who = service(call, "bellhop", "whoami").get("session")
        if (
            board.get("you") != agent
            or board.get("you_from") != "session"
            or not isinstance(who, dict)
            or who.get("session_id") != sid
            or who.get("harness") != harness
            or who.get("agent") is not None
        ):
            raise ValueError("reply did not come from the joined session")

    return canonical


def joined(
    call: Call, launch: PinnedLaunch, attempt: str, *, caller: bool, settled: bool = False
) -> str | None:
    agent, harness, _ = launch.key
    sid = joined_handle(call, launch, attempt, caller=caller)
    if sid is None or not reports_generation(
        call, harness, sid, harness_process(launch), settled=settled
    ):
        return None
    names = _rows(service(call, "bellhop", "agents"), "agents")
    if any(entry.get("agent") in (agent, sid) for entry in names):
        raise RouteMismatch("a named Bellhop agent overlaps the task handle or native route")
    routes = [
        r
        for r in inventory(service(call, "bellhop", "sessions", "--session", sid), "sessions")
        if r.get("session_id") == sid
    ]
    if not routes:
        return None
    if len(routes) != 1 or (
        routes[0].get("harness") != harness or routes[0].get("agent") is not None
    ):
        raise RouteMismatch("native session has a different Bellhop route")
    if routes[0].get("reachable") is not True:
        return None
    if routes[0].get("route") not in TRANSPORTS[harness]:
        raise RouteMismatch("unexpected Bellhop transport for the native session")
    return sid


LATE_RECOVERY_GRACE = 60


def _with_late_grace(exchange: Exchange, late_grace: int) -> int:
    if late_grace > 0 and time.time() >= exchange.deadline:
        return int(time.time()) + late_grace
    return exchange.deadline


def bind_session(exchange: Exchange, sid: str, *, late_grace: int = 0) -> Exchange:
    if exchange.session not in (None, sid):
        return replace(exchange, failure="task handle changed its native session")
    deadline = (
        _with_late_grace(exchange, late_grace) if exchange.session is None else exchange.deadline
    )
    return replace(exchange, session=sid, deadline=deadline)


def confirm_delivery(exchange: Exchange, *, late_grace: int = 0) -> Exchange:
    deadline = (
        _with_late_grace(exchange, late_grace)
        if not exchange.delivered and not exchange.answered
        else exchange.deadline
    )
    return replace(exchange, delivered=True, deadline=deadline)


def deliver(attempt: str, call: Call, launch: PinnedLaunch, sid: str, challenge: str) -> bool:
    key = f"startup-{attempt}-{challenge}"
    body = (
        f"Startup check for {launch.key[0]}. Answer attempt {attempt} with challenge {challenge}."
    )
    args = ("bellhop", "send", "--key", key, sid, body, "--session-only", "--json")
    response = call(args)
    rejected = rejected_push(response)
    if not rejected:
        envelope(response, args)
    msg = message_object(response)
    target = msg.get("target")
    if not isinstance(target, dict) or (
        target.get("kind") != "session"
        or target.get("session_id") != sid
        or target.get("harness") != launch.key[1]
        or msg.get("key") != key
    ):
        raise RouteMismatch("startup message receipt names a different route")
    if rejected or msg.get("state") == "failed":
        raise RouteMismatch("startup message delivery failed")
    if msg.get("state") == "confirmed":
        current = joined(call, launch, attempt, caller=False)
        live(launch)
        if current is None:
            return False
        if current != sid:
            raise RouteMismatch("task handle changed during startup delivery")
        return True
    if msg.get("state") not in ("pending", "sending", "sent"):
        raise UnreadableReport("unexpected startup message state")
    return False


def _advance_pinned(directory: Path, attempt: str, launch: PinnedLaunch, call: Call) -> Readiness:
    live(launch)
    sid = joined(call, launch, attempt, caller=False)
    if sid is None:
        return update(directory, attempt, expire=True).result()
    exchange = update(
        directory,
        attempt,
        expire=False,
        change=lambda e: bind_session(e, sid, late_grace=LATE_RECOVERY_GRACE),
    )
    if exchange.result().state != "waiting" or exchange.delivered:
        return update(directory, attempt, expire=True).result()
    confirmed = deliver(attempt, call, launch, sid, exchange.challenge)
    if confirmed:
        return update(
            directory,
            attempt,
            expire=False,
            change=lambda e: confirm_delivery(e, late_grace=LATE_RECOVERY_GRACE),
        ).result()
    return update(directory, attempt, expire=True).result()


def check_readiness(directory: Path, attempt: str, deadline: int, call: Call) -> Readiness:
    exchange = update(directory, attempt, deadline=deadline, expire=False)
    if exchange.result().state != "waiting":
        return exchange.result()
    launch = recover_launch(directory, attempt)
    if launch is None:
        return update(directory, attempt, expire=True).result()
    try:
        return _advance_pinned(directory, attempt, launch, call)
    except RouteMismatch as exc:
        reason = str(exc)
        return update(
            directory, attempt, expire=False, change=lambda e: replace(e, failure=reason)
        ).result()


def verify_process_caller(
    launch: PinnedLaunch, *, phase: str = "readiness", deadline: int | None = None
) -> None:
    table = live(launch, phase=phase, deadline=deadline)
    if harness_process(launch).pid not in ancestors(os.getpid(), table):
        raise ValueError("caller is outside the pinned harness process")


def verify_caller_session(call: Call, launch: PinnedLaunch, attempt: str, session: str) -> None:
    if joined(call, launch, attempt, caller=True) != session:
        raise ValueError("caller has a different native session")


def answer_startup(directory: Path, attempt: str, challenge: str, call: Call) -> Readiness:
    exchange = update(directory, attempt, expire=False)
    if challenge != exchange.challenge or exchange.session is None:
        raise ValueError("no matching startup challenge")
    if exchange.failure:
        return exchange.result()
    launch = recover_launch(directory, attempt)
    if launch is None:
        raise ValueError("startup reply has no pinned launch")
    verify_caller_session(call, launch, attempt, exchange.session)
    try:
        verify_process_caller(launch, deadline=exchange.deadline)
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"could not read the process list: {exc}") from exc
    return update(
        directory, attempt, expire=False, change=lambda e: replace(e, answered=True)
    ).result()
