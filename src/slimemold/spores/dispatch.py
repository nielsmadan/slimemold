import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.layout import LEVELS, valid_name

NAME = "dispatch.sqlite3"
MAX_BRIEF_BYTES = 16 * 1024
READ_TRIES, READ_PAUSE = 5, 0.01
SCHEMA = """
CREATE TABLE requests (
    project TEXT NOT NULL,
    task TEXT NOT NULL,
    lead TEXT NOT NULL,
    profile TEXT NOT NULL,
    brief TEXT NOT NULL,
    receipt TEXT NOT NULL UNIQUE,
    PRIMARY KEY (project, task)
) STRICT
"""
CALLERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS request_callers (
    receipt TEXT PRIMARY KEY REFERENCES requests(receipt),
    dispatched_at INTEGER NOT NULL CHECK (dispatched_at > 0),
    harness TEXT,
    model TEXT,
    effort TEXT
) STRICT
"""
CHOICES_SCHEMA = """
CREATE TABLE IF NOT EXISTS request_choices (
    receipt TEXT PRIMARY KEY REFERENCES requests(receipt),
    level TEXT NOT NULL,
    subscription TEXT NOT NULL,
    priority TEXT NOT NULL CHECK (priority IN ('normal', 'high')),
    reason TEXT NOT NULL
) STRICT
"""
USE_LEVEL = f"{LEVELS} is configured, use --level"


@dataclass(frozen=True)
class Request:
    project: str
    task: str
    lead: str
    profile: str
    brief: str


@dataclass(frozen=True)
class Choice:
    profile: str
    subscription: str
    reason: str


@dataclass(frozen=True)
class LevelRequest:
    project: str
    task: str
    lead: str
    level: str
    brief: str
    priority: str
    choose: Callable[[str | None], Choice]
    check_replay: Callable[[str], None] | None = None
    prepare: Callable[[], object] | None = None


@dataclass(frozen=True)
class CallerEngine:
    harness: str | None = None
    model: str | None = None
    effort: str | None = None


@dataclass(frozen=True)
class Attempt:
    id: str
    created: bool


def checked_id(value: object, label: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise ValueError(f"invalid dispatch {label}")
    return value


def check_brief_size(size: int) -> None:
    if size > MAX_BRIEF_BYTES:
        raise ValueError(f"brief exceeds {MAX_BRIEF_BYTES} UTF-8 bytes")


def read_brief(path: Path) -> str:
    with path.open("rb") as stream:
        raw = stream.read(MAX_BRIEF_BYTES + 1)
    check_brief_size(len(raw))
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def table_exists(db: sqlite3.Connection, table: str) -> bool:
    found = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,))
    return found.fetchone() is not None


def begin_read(db: sqlite3.Connection) -> None:
    for left in reversed(range(READ_TRIES)):
        db.execute("BEGIN")
        try:
            db.execute("PRAGMA user_version").fetchone()
        except sqlite3.OperationalError as exc:
            # A writer that rolls back at this moment looks like one that died with its journal left.
            if left == 0 or exc.sqlite_errorcode != sqlite3.SQLITE_READONLY_ROLLBACK:
                raise
            db.rollback()
            time.sleep(READ_PAUSE)
        else:
            return


@contextmanager
def transaction(
    directory: Path,
    *,
    initialize: bool,
    timeout: float = 5.0,
    exclusive: bool = False,
    read_only: bool = False,
) -> Iterator[sqlite3.Connection]:
    if read_only and (initialize or exclusive):
        raise ValueError("a read-only dispatch transaction cannot initialize or lock exclusively")
    path = directory / NAME
    flags = (os.O_RDONLY if read_only else os.O_RDWR) | os.O_NOFOLLOW
    if initialize:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags |= os.O_CREAT
    os.close(os.open(path, flags, 0o600))
    mode = "ro" if read_only else "rw"
    with (
        closing(
            sqlite3.connect(path.absolute().as_uri() + f"?mode={mode}", uri=True, timeout=timeout)
        ) as db,
        db,
    ):
        db.execute("PRAGMA foreign_keys = ON")
        if read_only:
            begin_read(db)
        else:
            db.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if (
            initialize
            and version == 0
            and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
        ):
            db.execute(SCHEMA)
            db.execute("PRAGMA user_version = 1")
        elif version != 1:
            raise ValueError(f"unsupported dispatch schema {version}")
        yield db


def _optional_text(value: str | None) -> str | None:
    return value if isinstance(value, str) and value else None


def _validate(request: Request | LevelRequest) -> None:
    selector = "level" if isinstance(request, LevelRequest) else "profile"
    for label in ("project", "task", "lead", selector):
        if not valid_name(getattr(request, label)):
            raise ValueError(f"{label} must be a lowercase fleet name")
    check_brief_size(len(request.brief.encode("utf-8")))
    if not request.brief.strip() or "\0" in request.brief:
        raise ValueError("the brief must contain text")


def _replay(
    db: sqlite3.Connection, request: Request | LevelRequest, *, require_level: bool
) -> dict[str, str] | None:
    row = db.execute(
        "SELECT lead, profile, brief, receipt FROM requests WHERE project = ? AND task = ?",
        (request.project, request.task),
    ).fetchone()
    if row is None:
        return None
    lead, profile, brief, saved = row
    receipt = checked_id(saved, "receipt")
    choice = None
    if (require_level or isinstance(request, LevelRequest)) and table_exists(db, "request_choices"):
        choice = db.execute(
            "SELECT level, subscription, priority, reason FROM request_choices WHERE receipt = ?",
            (receipt,),
        ).fetchone()
    if isinstance(request, Request):
        matches = choice is None and profile == request.profile
    else:
        matches = choice is not None and choice[0] == request.level
    if lead != request.lead or brief != request.brief or not matches:
        if require_level:
            raise ValueError(USE_LEVEL)
        raise ValueError(
            "a different request already holds this project and task key; look it up with "
            "`slimemold spore list`, and only if its spore has exited, dispatch under a new task key"
        )
    if choice is None or isinstance(request, Request):
        _verify_replay_record(db, receipt, request.project, request.task, lead, profile, brief)
        return {"receipt": receipt}
    _verify_replay_record(db, receipt, request.project, request.task, lead, profile, brief)
    level, subscription, priority, reason = choice
    return {
        "receipt": receipt,
        "profile": profile,
        "level": level,
        "subscription": subscription,
        "priority": priority,
        "reason": reason,
    }


def _verify_replay_record(  # noqa: PLR0913, PLR0917
    db: sqlite3.Connection,
    receipt: str,
    project: str,
    task: str,
    lead: str,
    profile: str,
    brief: str,
) -> None:
    from slimemold.spores import dispatch_records  # noqa: PLC0415

    directory = dispatch_records.directory_for_connection(db)
    if directory is not None:
        dispatch_records.verify_request(
            directory, receipt, project=project, task=task, lead=lead, profile=profile, brief=brief
        )


def _select(
    db: sqlite3.Connection, request: LevelRequest, initial: Choice | None
) -> dict[str, str]:
    db.execute(CHOICES_SCHEMA)
    last = db.execute(
        "SELECT subscription FROM request_choices ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    selected = (
        initial
        if initial is not None and last is None
        else request.choose(last[0] if last else None)
    )
    return {
        "profile": selected.profile,
        "level": request.level,
        "subscription": selected.subscription,
        "priority": request.priority,
        "reason": selected.reason,
    }


def record_dispatch(
    directory: Path,
    request: Request | LevelRequest,
    *,
    caller: CallerEngine | None = None,
    now: int | None = None,
    require_level: bool = False,
) -> dict[str, str]:
    _validate(request)
    dispatched_at = int(time.time()) if now is None else now
    if type(dispatched_at) is not int or dispatched_at <= 0:
        raise ValueError("invalid dispatch timestamp")
    engine = caller or CallerEngine()
    recorded_caller = (
        _optional_text(engine.harness),
        _optional_text(engine.model),
        _optional_text(engine.effort),
    )

    from slimemold.spores import dispatch_records  # noqa: PLC0415

    dispatch_records.ensure_backfilled(directory)
    initial = None
    if not (directory / NAME).exists(follow_symlinks=False):
        if require_level:
            raise ValueError(USE_LEVEL)
        if isinstance(request, LevelRequest):
            initial = request.choose(None)
    elif isinstance(request, LevelRequest) and request.check_replay is not None:
        with transaction(directory, initialize=False, read_only=True) as db:
            existing = _replay(db, request, require_level=require_level)
        if existing is not None:
            request.check_replay(existing["profile"])
            return existing
        if request.prepare is not None:
            request.prepare()
    with transaction(directory, initialize=not require_level, read_only=require_level) as db:
        existing = _replay(db, request, require_level=require_level)
        if existing is None:
            return _insert(
                directory, db, request, initial, require_level, dispatched_at, recorded_caller
            )
    if isinstance(request, LevelRequest) and request.check_replay is not None:
        request.check_replay(existing["profile"])
    return existing


def _insert(  # noqa: PLR0913, PLR0917
    directory: Path,
    db: sqlite3.Connection,
    request: Request | LevelRequest,
    initial: Choice | None,
    require_level: bool,
    dispatched_at: int,
    recorded_caller: tuple[str | None, str | None, str | None],
) -> dict[str, str]:
    from slimemold.spores import dispatch_records  # noqa: PLC0415

    if require_level:
        raise ValueError(USE_LEVEL)
    choice = _select(db, request, initial) if isinstance(request, LevelRequest) else {}
    profile = choice["profile"] if isinstance(request, LevelRequest) else request.profile
    receipt = uuid.uuid4().hex
    db.execute(
        "INSERT INTO requests(project, task, lead, profile, brief, receipt) VALUES (?,?,?,?,?,?)",
        (request.project, request.task, request.lead, profile, request.brief, receipt),
    )
    if choice:
        db.execute(
            "INSERT INTO request_choices(receipt, level, subscription, priority, reason) "
            "VALUES (?,?,?,?,?)",
            (
                receipt,
                choice["level"],
                choice["subscription"],
                choice["priority"],
                choice["reason"],
            ),
        )
    db.execute(CALLERS_SCHEMA)
    db.execute(
        "INSERT INTO request_callers(receipt, dispatched_at, harness, model, effort) "
        "VALUES (?,?,?,?,?)",
        (receipt, dispatched_at, *recorded_caller),
    )
    dispatch_records.write_request(
        directory,
        dispatch_records.RequestRecord(
            receipt,
            request.project,
            request.task,
            request.lead,
            profile,
            request.brief,
            False,
        ),
    )
    dispatch_records.mark_backfilled(directory)
    return {"receipt": receipt, **choice}


def record_request(
    directory: Path,
    request: Request,
    *,
    caller: CallerEngine | None = None,
    now: int | None = None,
) -> str:
    return record_dispatch(directory, request, caller=caller, now=now)["receipt"]


ATTEMPTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts (
    receipt TEXT PRIMARY KEY REFERENCES requests(receipt),
    attempt_id TEXT NOT NULL UNIQUE
) STRICT
"""


def begin_attempt(directory: Path, receipt: str, *, lead: str | None = None) -> Attempt:
    from slimemold.spores import dispatch_records  # noqa: PLC0415

    checked_id(receipt, "receipt")
    dispatch_records.ensure_backfilled(directory)
    with transaction(directory, initialize=False) as db:
        owner = db.execute(
            "SELECT project, task, lead, profile, brief FROM requests WHERE receipt = ?",
            (receipt,),
        ).fetchone()
        if owner is None:
            raise ValueError("unknown dispatch receipt")
        project, task, req_lead, profile, brief = owner
        dispatch_records.verify_request(
            directory,
            receipt,
            project=project,
            task=task,
            lead=req_lead,
            profile=profile,
            brief=brief,
        )
        if lead is not None and lead != req_lead:
            raise ValueError("only the dispatching lead can start this receipt")
        db.execute(ATTEMPTS_SCHEMA)
        row = db.execute("SELECT attempt_id FROM attempts WHERE receipt = ?", (receipt,)).fetchone()
        if row is not None:
            attempt_id = checked_id(row[0], "attempt ID")
            dispatch_records.verify_attempt(directory, attempt_id, receipt)
            return Attempt(attempt_id, created=False)
        attempt_id = uuid.uuid4().hex
        db.execute("INSERT INTO attempts(receipt, attempt_id) VALUES (?, ?)", (receipt, attempt_id))
        dispatch_records.write_attempt(directory, attempt_id, receipt)
        return Attempt(attempt_id, created=True)
