import json
import os
import re
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from slimemold.runtime.events import printable
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.layout import opencode_session
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process, ancestors, processes, startup_processes
from slimemold.scheduler.clock_io import (
    JSON,
    ServiceError,
    child_environment,
    inventory,
    message_object,
    rows,
)
from slimemold.spores import attempt_opencode, dispatch_records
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
    brief: str | None = None


@dataclass(frozen=True)
class Exchange:
    deadline: int
    challenge: str
    session: str | None
    delivered: bool
    answered: bool
    failure: str | None
    opencode: bool = False
    message_id: str | None = None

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
    ordinary = None
    if table_exists(db, "attempt_readiness"):
        ordinary = db.execute(
            "SELECT deadline, challenge, session, delivered, answered, failure "
            "FROM attempt_readiness WHERE attempt_id=?",
            (attempt,),
        ).fetchone()
    if table_exists(db, "attempt_opencode"):
        row = db.execute(
            "SELECT deadline, challenge, session, delivered, answered, failure, message_id "
            "FROM attempt_opencode WHERE attempt_id=?",
            (attempt,),
        ).fetchone()
        if row is not None:
            deadline, challenge, session, delivered, answered, failure, mid = row
            if (
                ordinary is not None
                or session not in (None, opencode_session(attempt))
                or (mid is not None and not MESSAGE_ID.fullmatch(mid))
            ):
                raise ValueError("inconsistent OpenCode startup reservation")
            return Exchange(deadline, challenge, session, delivered, answered, failure, True, mid)
    return Exchange(*ordinary) if ordinary is not None else None


def create_exchange(
    db: sqlite3.Connection, attempt: str, deadline: int | None, *, opencode_cwd: Path | None = None
) -> Exchange:
    if type(deadline) is not int or deadline <= 0:
        raise ValueError("expected an initialized startup check and a positive deadline")
    exchange = Exchange(deadline, uuid4().hex, None, False, False, None)
    if opencode_cwd is not None:
        attempt_opencode.reserve(db, attempt, opencode_cwd, deadline, exchange.challenge)
        return replace(exchange, opencode=True)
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
        if (expire or exchange.opencode) and time.time() >= exchange.deadline:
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
        values = (
            updated.deadline,
            updated.session,
            updated.delivered,
            updated.answered,
            updated.failure,
        )
        if exchange.opencode:
            db.execute(
                "UPDATE attempt_opencode SET deadline=?, session=?, delivered=?, answered=?, "
                "failure=?, message_id=? WHERE attempt_id=?",
                (*values, updated.message_id, attempt),
            )
        else:
            db.execute(
                "UPDATE attempt_readiness SET deadline=?, session=?, delivered=?, answered=?, "
                "failure=? WHERE attempt_id=?",
                (*values, attempt),
            )
        return updated


def record_start_failure(directory: Path, attempt: str, reason: str) -> Exchange:
    return update(directory, attempt, expire=False, change=lambda e: replace(e, failure=reason))


TRANSPORTS = {
    "pi": ("pi-extension",),
    "codex": ("codex-app-server",),
    "claude": ("claude-relay", "claude-socket"),
    "opencode": ("opencode-plugin",),
}


NOTE_CHARS = 200
STAMP = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]+))?(?:Z|\+00:00)"
)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MESSAGE_ID = re.compile(r"bh_[0-9a-f]{12}")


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
    body = None
    match args:
        case ("callboard", "join", _, "--native-session", sid, "--json") if sid.startswith("ses_"):
            env = {
                **child_environment(os.environ if env is None else env),
                "OPENCODE_SESSION_ID": sid,
            }
        case ("bellhop", "send", "--key", key, sid, text, "--session-only", "--json") if (
            sid.startswith("ses_")
        ):
            args = ("bellhop", "send", "--key", key, "--session-only", sid, "--json")
            body = text
    result = subprocess.run(
        args,
        env=env,
        input=body,
        stdin=subprocess.DEVNULL if body is None else None,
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
        if p.role == Kind.PI
        or (p.role in (Kind.CODEX_SERVER, Kind.CLAUDE, Kind.OPENCODE) and p.part == "child")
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


def opencode_row(report: JSON, sid: str, pin: ProcessPin, cwd: Path | None) -> JSON | None:
    matches = [
        row
        for row in _rows(report, "sessions")
        if isinstance(row.get("session"), dict) and row["session"].get("id") == sid
    ]
    if not matches:
        return None
    if len(matches) != 1:
        raise RouteMismatch("ambiguous OpenCode native session")
    row = matches[0]
    session, proc = row["session"], row.get("process")
    if (
        row.get("agent") != "opencode"
        or row.get("running") is not True
        or "remoteHost" not in row
        or row["remoteHost"] is not None
        or type(row.get("protocol")) is not int
        or row["protocol"] != 1
        or any(
            part.get(field) is not None
            for part in (row, session)
            for field in ("parentID", "parentId", "parent_id")
        )
        or any(
            part.get(field)
            for part in (row, session)
            for field in ("isChild", "isSubagent", "subagent")
        )
    ):
        raise RouteMismatch("expected a local running OpenCode root")
    if cwd is not None and session.get("cwd") != str(cwd):
        raise RouteMismatch("OpenCode root has a different working directory")
    if (
        not isinstance(proc, dict)
        or generation_matches(
            {"pid": proc.get("pid"), "started_at": proc.get("startedAt")},
            Generation(pin.pid, pin.started_at),
        )
        is not True
    ):
        raise RouteMismatch("OpenCode root has a different server generation")
    return row


def generation_row(
    report: JSON, harness: str, sid: str, pin: ProcessPin, *, cwd: Path | None = None
) -> JSON | None:
    require_clean("hooklinesinker sessions", "problems", report_problems(report))
    if harness == "opencode":
        return opencode_row(report, sid, pin, cwd)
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
    return reported(row, settled)


def reported(row: JSON | None, settled: bool) -> bool:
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
    canonical: str | None
    if harness == "opencode":
        canonical = opencode_session(attempt)
    else:
        try:
            canonical = str(UUID(sid)) if isinstance(sid, str) else None
        except ValueError:
            canonical = None
    if not canonical or sid != canonical or sum(p.get("route") == sid for p in people) != 1:
        raise RouteMismatch("task handle has no unique native route")
    if harness not in ("codex", "opencode") and sid != str(UUID(attempt)):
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
            or (harness == "opencode" and os.environ.get("OPENCODE_SESSION_ID") != sid)
        ):
            raise ValueError("reply did not come from the joined session")

    return canonical


def reachable(call: Call, launch: PinnedLaunch, sid: str, *, settled: bool = False) -> bool:
    agent, harness, _ = launch.key
    report = call(("hooklinesinker", "sessions", "--json"))
    row = generation_row(report, harness, sid, harness_process(launch), cwd=launch.cwd)
    if not reported(row, settled):
        return False
    names = _rows(service(call, "bellhop", "agents"), "agents")
    if any(entry.get("agent") in (agent, sid) for entry in names):
        raise RouteMismatch("a named Bellhop agent overlaps the task handle or native route")
    routes = [
        r
        for r in inventory(service(call, "bellhop", "sessions", "--session", sid), "sessions")
        if r.get("session_id") == sid
    ]
    if not routes:
        return False
    if len(routes) != 1 or (
        routes[0].get("harness") != harness or routes[0].get("agent") is not None
    ):
        raise RouteMismatch("native session has a different Bellhop route")
    if routes[0].get("reachable") is not True:
        return False
    if routes[0].get("route") not in TRANSPORTS[harness]:
        raise RouteMismatch("unexpected Bellhop transport for the native session")
    if harness == "opencode" and routes[0].get("cwd") != str(launch.cwd):
        raise RouteMismatch("Bellhop reports a different OpenCode working directory")
    return True


def bind_opencode(call: Call, launch: PinnedLaunch, attempt: str) -> str | None:
    agent = f"spore-{attempt}"
    if launch.cwd is None or launch.key != (agent, "opencode", attempt):
        raise RouteMismatch("incomplete OpenCode launch ownership")
    sid = opencode_session(attempt)
    if not reachable(call, launch, sid):
        return None
    live(launch)
    reply = service(call, "callboard", "join", agent, "--native-session", sid)
    participant = reply.get("participant")
    if (
        not isinstance(participant, dict)
        or participant.get("handle") != agent
        or participant.get("kind") != "agent"
        or participant.get("route") != sid
        or reply.get("displaced")
    ):
        raise RouteMismatch("Callboard did not bind the exact OpenCode root")
    return joined_handle(call, launch, attempt, caller=False)


def joined(
    call: Call, launch: PinnedLaunch, attempt: str, *, caller: bool, settled: bool = False
) -> str | None:
    sid = joined_handle(call, launch, attempt, caller=caller)
    if sid is None or not reachable(call, launch, sid, settled=settled):
        return None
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


def opencode_receipt(msg: JSON, launch: PinnedLaunch, previous: str | None) -> str:
    mid = msg.get("id")
    if not isinstance(mid, str) or not MESSAGE_ID.fullmatch(mid) or previous not in (None, mid):
        raise RouteMismatch("unexpected OpenCode startup message ID")
    target = msg["target"]
    if target.get("agent") is not None:
        raise RouteMismatch("OpenCode delivery names a Bellhop agent")
    pin = harness_process(launch)
    generation = target.get("process_generation")
    if generation is None and msg.get("state") == "pending":
        return mid
    if generation_matches(generation, Generation(pin.pid, pin.started_at)) is not True:
        raise RouteMismatch("OpenCode delivery lacks the pinned server generation")
    if msg.get("state") in ("sent", "confirmed") and msg.get("route") != "opencode-plugin":
        raise RouteMismatch("OpenCode delivery has a different transport")
    return mid


def deliver(
    attempt: str, call: Call, launch: PinnedLaunch, sid: str, exchange: Exchange
) -> tuple[bool, str | None]:
    key = f"startup-{attempt}-{exchange.challenge}"
    body = f"Startup check for {launch.key[0]}. Answer attempt {attempt} with challenge {exchange.challenge}."
    if exchange.opencode:
        body = f"Startup check for {launch.key[0]}. Run: slimemold spore answer {attempt} {exchange.challenge}"
    args = (
        ("bellhop", "status", exchange.message_id, "--json")
        if exchange.message_id
        else ("bellhop", "send", "--key", key, sid, body, "--session-only", "--json")
    )
    response = call(args)
    rejected = exchange.message_id is None and rejected_push(response)
    if not rejected:
        envelope(response, args)
    if exchange.message_id:
        messages = _rows(response, "messages")
        if len(messages) != 1:
            raise UnreadableReport("expected one startup delivery receipt")
        msg = messages[0]
    else:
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
    mid = opencode_receipt(msg, launch, exchange.message_id) if exchange.opencode else None
    if msg.get("state") == "confirmed":
        current = joined(call, launch, attempt, caller=False)
        live(launch)
        if current is None:
            return False, mid
        if current != sid:
            raise RouteMismatch("task handle changed during startup delivery")
        return True, mid
    if msg.get("state") not in ("pending", "sending", "sent"):
        raise UnreadableReport("unexpected startup message state")
    return False, mid


def record_delivery(exchange: Exchange, confirmed: bool, mid: str | None) -> Exchange:
    if exchange.message_id not in (None, mid):
        return replace(exchange, failure="the startup message ID changed")
    updated = replace(exchange, message_id=mid)
    if confirmed:
        return confirm_delivery(updated, late_grace=0 if exchange.opencode else LATE_RECOVERY_GRACE)
    return updated


def _advance_pinned(
    directory: Path, attempt: str, launch: PinnedLaunch, call: Call, exchange: Exchange
) -> Readiness:
    live(launch)
    sid = (
        bind_opencode(call, launch, attempt)
        if exchange.opencode and exchange.session is None
        else joined(call, launch, attempt, caller=False)
    )
    if sid is None:
        return update(directory, attempt, expire=True).result()
    exchange = update(
        directory,
        attempt,
        expire=False,
        change=lambda e: bind_session(e, sid, late_grace=0 if e.opencode else LATE_RECOVERY_GRACE),
    )
    if exchange.result().state != "waiting" or exchange.delivered:
        return update(directory, attempt, expire=True).result()
    if exchange.opencode:
        live(launch)
    confirmed, mid = deliver(attempt, call, launch, sid, exchange)
    if confirmed or mid is not None:
        return update(
            directory,
            attempt,
            expire=False,
            change=lambda e: record_delivery(e, confirmed, mid),
        ).result()
    return update(directory, attempt, expire=True).result()


def check_readiness(directory: Path, attempt: str, deadline: int, call: Call) -> Readiness:
    exchange = update(directory, attempt, deadline=deadline, expire=False)
    if exchange.result().state != "waiting":
        return exchange.result()
    try:
        if exchange.opencode:
            try:
                attempt_opencode.observe_server(directory, attempt)
            except ValueError as exc:
                raise RouteMismatch(str(exc)) from exc
        launch = recover_launch(directory, attempt)
        if launch is None:
            return update(directory, attempt, expire=True).result()
        if exchange.opencode != (launch.key[1] == "opencode"):
            raise RouteMismatch("the startup exchange does not match the pinned launch")
        return _advance_pinned(directory, attempt, launch, call, exchange)
    except RouteMismatch as exc:
        return record_start_failure(directory, attempt, str(exc)).result()
    except (
        ValueError,
        ServiceError,
        subprocess.SubprocessError,
        OSError,
        KeyError,
        TypeError,
    ):
        if not exchange.opencode:
            raise
        return update(directory, attempt).result()


def verify_process_caller(
    launch: PinnedLaunch, *, phase: str = "readiness", deadline: int | None = None
) -> None:
    table = live(launch, phase=phase, deadline=deadline)
    if harness_process(launch).pid not in ancestors(os.getpid(), table):
        raise ValueError("caller is outside the pinned harness process")


def verify_caller_session(call: Call, launch: PinnedLaunch, attempt: str, session: str) -> None:
    if joined(call, launch, attempt, caller=True) != session:
        raise ValueError("caller has a different native session")


def ready_brief(directory: Path, attempt: str, exchange: Exchange) -> str:
    with transaction(directory, initialize=False, read_only=True) as db:
        if saved_exchange(db, attempt) != exchange:
            raise ValueError("the OpenCode startup exchange changed")
        if (
            table_exists(db, "attempt_drops")
            and db.execute("SELECT 1 FROM attempt_drops WHERE attempt_id=?", (attempt,)).fetchone()
        ):
            raise ValueError("the lead dropped this attempt")
        row = db.execute(
            "SELECT a.receipt, r.project, r.task, r.lead, r.profile, r.brief "
            "FROM requests r JOIN attempts a USING(receipt) WHERE a.attempt_id=?",
            (attempt,),
        ).fetchone()
        if row is None:
            raise ValueError("unknown dispatch attempt")
        receipt, project, task, lead, profile, brief = row
        job_fields = dispatch_records.job_fields_for_attempt(db, attempt)
    dispatch_records.verify_attempt(directory, attempt, receipt)
    dispatch_records.verify_request(
        directory,
        receipt,
        project=project,
        task=task,
        lead=lead,
        profile=profile,
        brief=brief,
        is_job=job_fields is not None,
        job_fields=job_fields,
    )
    return f"Task {project}/{task} from {lead}:\n{brief}"


def answer_startup(directory: Path, attempt: str, challenge: str, call: Call) -> Readiness:
    exchange = update(directory, attempt, expire=False)
    if exchange.session is None or (challenge != exchange.challenge and not exchange.opencode):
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
    if challenge != exchange.challenge:
        failed = record_start_failure(directory, attempt, "incorrect OpenCode startup reply")
        if failed.failure is None:
            raise ValueError("no matching startup challenge")
        return failed.result()
    exchange = update(directory, attempt, expire=False, change=lambda e: replace(e, answered=True))
    if exchange.opencode and exchange.message_id is not None and not exchange.delivered:
        check_readiness(directory, attempt, exchange.deadline, call)
        exchange = update(directory, attempt)
    result = exchange.result()
    if exchange.opencode and result.state == "ready":
        return replace(result, brief=ready_brief(directory, attempt, exchange))
    return result
