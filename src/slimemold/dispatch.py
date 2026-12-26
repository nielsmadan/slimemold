import os
import re
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from slimemold.layout import valid_name

NAME = "dispatch.sqlite3"
MAX_BRIEF_BYTES = 16 * 1024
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


@dataclass(frozen=True)
class Request:
    project: str
    task: str
    lead: str
    profile: str
    brief: str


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
            db.execute("BEGIN")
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


def record_request(
    directory: Path,
    request: Request,
    *,
    caller: CallerEngine | None = None,
    now: int | None = None,
) -> str:
    for label in ("project", "task", "lead", "profile"):
        if not valid_name(getattr(request, label)):
            raise ValueError(f"{label} must be a lowercase fleet name")
    check_brief_size(len(request.brief.encode("utf-8")))
    if not request.brief.strip() or "\0" in request.brief:
        raise ValueError("the brief must contain text")
    dispatched_at = int(time.time()) if now is None else now
    if type(dispatched_at) is not int or dispatched_at <= 0:
        raise ValueError("invalid dispatch timestamp")
    engine = caller or CallerEngine()
    recorded_caller = (
        _optional_text(engine.harness),
        _optional_text(engine.model),
        _optional_text(engine.effort),
    )

    with transaction(directory, initialize=True) as db:
        key = (request.project, request.task)
        details = (request.lead, request.profile, request.brief)
        row = db.execute(
            "SELECT lead, profile, brief, receipt FROM requests WHERE project = ? AND task = ?", key
        ).fetchone()
        if row is not None:
            if row[:3] != details:
                raise ValueError("a different request already holds this project and task key")
            return checked_id(row[3], "receipt")
        receipt = uuid.uuid4().hex
        db.execute(
            "INSERT INTO requests(project, task, lead, profile, brief, receipt) VALUES (?,?,?,?,?,?)",
            (*key, *details, receipt),
        )
        db.execute(CALLERS_SCHEMA)
        db.execute(
            "INSERT INTO request_callers(receipt, dispatched_at, harness, model, effort) "
            "VALUES (?,?,?,?,?)",
            (receipt, dispatched_at, *recorded_caller),
        )
        return receipt


def begin_attempt(directory: Path, receipt: str, *, lead: str | None = None) -> Attempt:
    checked_id(receipt, "receipt")
    with transaction(directory, initialize=False) as db:
        owner = db.execute("SELECT lead FROM requests WHERE receipt = ?", (receipt,)).fetchone()
        if owner is None:
            raise ValueError("unknown dispatch receipt")
        if lead is not None and lead != owner[0]:
            raise ValueError("only the dispatching lead can start this receipt")
        db.execute("""
            CREATE TABLE IF NOT EXISTS attempts (
                receipt TEXT PRIMARY KEY REFERENCES requests(receipt),
                attempt_id TEXT NOT NULL UNIQUE
            ) STRICT
        """)
        row = db.execute("SELECT attempt_id FROM attempts WHERE receipt = ?", (receipt,)).fetchone()
        if row is not None:
            return Attempt(checked_id(row[0], "attempt ID"), created=False)
        attempt_id = uuid.uuid4().hex
        db.execute("INSERT INTO attempts(receipt, attempt_id) VALUES (?, ?)", (receipt, attempt_id))
        return Attempt(attempt_id, created=True)
