import errno
import json
import os
import sqlite3
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from slimemold.dispatch import table_exists, transaction
from slimemold.launch_records import MAX_RECORD
from slimemold.leftover_sessions import Generation, LaunchKey, positive_int

TABLE = "attempt_origin_starts"
DIRECTORY_MODE = 0o700
RECORD_MODE = 0o600
SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_origin_starts (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    agent TEXT NOT NULL, harness TEXT NOT NULL, launch_id TEXT NOT NULL,
    deadline INTEGER NOT NULL CHECK (deadline > 0),
    pid INTEGER, started_at INTEGER, native_session_id TEXT, failure TEXT,
    UNIQUE (agent, harness, launch_id),
    CHECK ((pid IS NULL AND started_at IS NULL) OR
           (pid IS NOT NULL AND started_at IS NOT NULL AND pid > 0 AND started_at > 0)),
    CHECK (native_session_id IS NULL OR (pid IS NOT NULL AND failure IS NULL))
) STRICT
"""


@dataclass(frozen=True)
class OriginStart:
    attempt: str
    key: LaunchKey
    deadline: int
    process: Generation | None = None
    session: str | None = None
    failure: str | None = None

    def path(self, directory: Path) -> Path:
        return directory.resolve() / "attempt-origins" / f"{self.attempt}.json"

    def environment(self, directory: Path) -> dict[str, str]:
        agent, _, launch_id = self.key
        return {
            "SLIMEMOLD_ATTEMPT_ID": self.attempt,
            "SLIMEMOLD_LAUNCH_ID": launch_id,
            "SLIMEMOLD_LAUNCH_AGENT": agent,
            "SLIMEMOLD_ORIGIN_FILE": str(self.path(directory)),
        }


@dataclass(frozen=True)
class OriginProgress:
    state: Literal["waiting", "bound", "failed"]
    detail: str
    process: Generation | None
    native_session_id: str | None = None


def require_private_directory(info: os.stat_result) -> None:
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != DIRECTORY_MODE
    ):
        raise ValueError("original-session directory is not private")


def reserve(db: sqlite3.Connection, directory: Path, start: OriginStart) -> None:
    target = start.path(directory)
    target.parent.mkdir(mode=DIRECTORY_MODE, exist_ok=True)
    require_private_directory(target.parent.lstat())
    if os.path.lexists(target):
        raise ValueError("original-session file already exists before launch")
    db.execute(SCHEMA)
    db.execute(
        "INSERT INTO attempt_origin_starts(attempt_id,agent,harness,launch_id,deadline) "
        "VALUES (?,?,?,?,?)",
        (start.attempt, *start.key, start.deadline),
    )


def stored(db: sqlite3.Connection, attempt: str) -> OriginStart | None:
    if not table_exists(db, TABLE):
        return None
    row = db.execute(
        "SELECT agent,harness,launch_id,deadline,pid,started_at,native_session_id,failure "
        "FROM attempt_origin_starts WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    agent, harness, launch_id, deadline, pid, started_at, session, failure = row
    process = Generation(positive_int(pid), positive_int(started_at)) if pid is not None else None
    return OriginStart(attempt, (agent, harness, launch_id), deadline, process, session, failure)


def require_ordinary(db: sqlite3.Connection, attempt: str) -> None:
    if stored(db, attempt) is not None:
        raise ValueError("original-session handoff does not support readiness")


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate original-session fields")
    return fields


def read_record(path: Path) -> object:
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        require_private_directory(os.fstat(parent))
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != RECORD_MODE
            ):
                raise ValueError("original-session file is not private")
            raw = stream.read(MAX_RECORD + 1)
    finally:
        os.close(parent)
    if len(raw) > MAX_RECORD:
        raise ValueError("original-session file is too large")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)


def session_for(start: OriginStart, record: object) -> str:
    agent, harness, launch_id = start.key
    expected = {
        "schema_version": 1,
        "attempt_id": start.attempt,
        "handle": agent,
        "harness": harness,
        "launch_id": launch_id,
    }
    if (
        not isinstance(record, dict)
        or record.keys() != expected.keys() | {"process", "native_session_id"}
        or type(record["schema_version"]) is not int
        or any(record[key] != value for key, value in expected.items())
    ):
        raise ValueError("original-session record does not match the assigned launch")
    process = record["process"]
    if (
        not isinstance(process, dict)
        or process.keys() != {"pid", "started_at"}
        or Generation(positive_int(process["pid"]), positive_int(process["started_at"]))
        != start.process
    ):
        raise ValueError("original-session record does not match the observed native generation")
    sid = record["native_session_id"]
    if not isinstance(sid, str) or str(UUID(sid)) != sid:
        raise ValueError("invalid original native session UUID")
    return sid


def resolve(db: sqlite3.Connection, directory: Path, start: OriginStart) -> OriginProgress:
    if start.session is not None:
        return OriginProgress(
            "bound", "original native session recorded", start.process, start.session
        )
    if start.failure is not None:
        return OriginProgress("failed", start.failure, start.process)
    failure = None
    session = None
    if time.time() >= start.deadline:
        failure = "no verified original native session by deadline"
    elif start.process is not None:
        try:
            session = session_for(start, read_record(start.path(directory)))
        except FileNotFoundError:
            pass
        except (ValueError, RecursionError):
            failure = "refused invalid or conflicting original-session record"
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.ELOOP, errno.ENOTDIR, errno.EPERM}:
                failure = "refused invalid or conflicting original-session record"
            elif exc.errno not in {errno.EAGAIN, errno.EINTR, errno.EMFILE, errno.ENFILE}:
                failure = "original-session record could not be read"
        if time.time() >= start.deadline:
            failure = "no verified original native session by deadline"
    if failure is not None:
        db.execute(
            "UPDATE attempt_origin_starts SET failure=? WHERE attempt_id=?",
            (failure, start.attempt),
        )
        return OriginProgress("failed", failure, start.process)
    if session is not None:
        db.execute(
            "UPDATE attempt_origin_starts SET native_session_id=? WHERE attempt_id=?",
            (session, start.attempt),
        )
        return OriginProgress("bound", "original native session recorded", start.process, session)
    detail = (
        "waiting for original-session file" if start.process else "no observed native generation"
    )
    return OriginProgress("waiting", detail, start.process)


def remember(directory: Path, attempt: str, process: Generation | None) -> OriginProgress:
    with transaction(directory, initialize=False) as db:
        start = stored(db, attempt)
        if start is None:
            raise ValueError("missing original-session reservation")
        if process is not None and start.process not in (None, process):
            raise ValueError("original native process already recorded")
        if (
            process is not None
            and start.process is None
            and start.failure is None
            and time.time() < start.deadline
        ):
            db.execute(
                "UPDATE attempt_origin_starts SET pid=?,started_at=? WHERE attempt_id=?",
                (positive_int(process.pid), positive_int(process.started_at), attempt),
            )
            start = OriginStart(attempt, start.key, start.deadline, process)
        return resolve(db, directory, start)
