import errno
import json
import os
import re
import sqlite3
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from slimemold.runtime.launch_records import MAX_RECORD
from slimemold.runtime.leftover_sessions import Generation, LaunchKey, positive_int
from slimemold.spores.attempt_members import require_attempt
from slimemold.spores.dispatch import table_exists, transaction
from slimemold.spores.origin_terminal import Identity, Pane, TerminalWitness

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

MANAGED = "attempt_managed_origins"
MANAGED_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_managed_origins (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_origin_starts(attempt_id),
    app_home TEXT NOT NULL
) STRICT
"""

TERMINALS = "attempt_origin_terminals"
TERMINAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_origin_terminals (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_origin_starts(attempt_id),
    socket TEXT NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL,
    server_pid INTEGER NOT NULL, server_birth_us INTEGER NOT NULL,
    session BLOB NOT NULL, pane BLOB NOT NULL, pane_pid INTEGER NOT NULL, pane_birth_us INTEGER NOT NULL,
    native_pid INTEGER NOT NULL, native_parent INTEGER NOT NULL, native_birth_us INTEGER NOT NULL,
    image TEXT NOT NULL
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


def reserve(db: sqlite3.Connection, directory: Path, start: OriginStart, *, app_home: Path) -> None:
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
    db.execute(MANAGED_SCHEMA)
    db.execute("INSERT INTO attempt_managed_origins VALUES (?,?)", (start.attempt, str(app_home)))


def managed_home(db: sqlite3.Connection, attempt: str) -> Path | None:
    if not table_exists(db, MANAGED):
        return None
    row = db.execute(
        "SELECT app_home FROM attempt_managed_origins WHERE attempt_id=?", (attempt,)
    ).fetchone()
    return Path(row[0]) if row is not None else None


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


def validate_terminal(start: OriginStart, terminal: TerminalWitness, process: Generation) -> None:
    pane, native = terminal.pane, terminal.native
    for value in (
        terminal.source[1],
        terminal.server,
        terminal.server_birth_us,
        pane.process.pid,
        pane.process.birth_us,
        native.pid,
        native.parent,
        native.birth_us,
    ):
        positive_int(value)
    if (
        start.key != (f"spore-{start.attempt}", "antigravity", start.attempt)
        or pane.name != start.key[0]
        or not terminal.socket.is_absolute()
        or terminal.source[0] < 0
        or re.fullmatch(rb"\$[0-9]+", pane.session) is None
        or re.fullmatch(rb"%[0-9]+", pane.pane) is None
        or terminal.server in {pane.process.pid, native.pid}
        or (
            native != pane.process
            if native.pid == pane.process.pid
            else native.parent != pane.process.pid
        )
        or not Path(terminal.image).is_absolute()
        or native.generation() != process
    ):
        raise ValueError("private terminal witness does not match the origin reservation")


def insert_terminal(db: sqlite3.Connection, attempt: str, terminal: TerminalWitness) -> None:
    pane, native = terminal.pane, terminal.native
    db.execute(TERMINAL_SCHEMA)
    db.execute(
        "INSERT INTO attempt_origin_terminals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            attempt,
            str(terminal.socket),
            *terminal.source,
            terminal.server,
            terminal.server_birth_us,
            pane.session,
            pane.pane,
            pane.process.pid,
            pane.process.birth_us,
            native.pid,
            native.parent,
            native.birth_us,
            terminal.image,
        ),
    )


def remember(
    directory: Path, attempt: str, terminal: TerminalWitness | None, *, failure: str | None = None
) -> OriginProgress:
    process = terminal.native.generation() if terminal is not None else None
    with transaction(directory, initialize=False) as db:
        start = stored(db, attempt)
        if start is None:
            raise ValueError("missing original-session reservation")
        if process is not None and start.process not in (None, process):
            raise ValueError("original native process already recorded")
        if failure is not None and start.process is None and start.failure is None:
            db.execute(
                "UPDATE attempt_origin_starts SET failure=? WHERE attempt_id=?", (failure, attempt)
            )
            return OriginProgress("failed", failure, None)
        if (
            terminal is not None
            and process is not None
            and start.process is None
            and start.failure is None
            and time.time() < start.deadline
        ):
            db.execute(
                "UPDATE attempt_origin_starts SET pid=?,started_at=? WHERE attempt_id=?",
                (positive_int(process.pid), positive_int(process.started_at), attempt),
            )
            validate_terminal(start, terminal, process)
            insert_terminal(db, attempt, terminal)
            start = OriginStart(attempt, start.key, start.deadline, process)
        return resolve(db, directory, start)


def saved_terminal(db: sqlite3.Connection, attempt: str) -> TerminalWitness | None:
    start = stored(db, attempt)
    if start is None or start.process is None or not table_exists(db, TERMINALS):
        return None
    require_attempt(db, attempt)
    row = db.execute(
        "SELECT socket,device,inode,server_pid,server_birth_us,session,pane,pane_pid,pane_birth_us,"
        "native_pid,native_parent,native_birth_us,image FROM attempt_origin_terminals WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    (
        socket,
        device,
        inode,
        server,
        birth,
        session,
        pane,
        supervisor,
        supervisor_birth,
        pid,
        parent,
        native_birth,
        image,
    ) = row
    terminal = TerminalWitness(
        Path(socket),
        (device, inode),
        birth,
        Pane(session, pane, Identity(supervisor, server, supervisor_birth), start.key[0]),
        Identity(pid, parent, native_birth),
        image,
    )
    validate_terminal(start, terminal, start.process)
    return terminal


def other_origin_generations(db: sqlite3.Connection, attempt_id: str) -> list[tuple[int, int]]:
    others: list[tuple[int, int]] = []
    if table_exists(db, TABLE):
        rows = db.execute(
            f"SELECT pid, started_at FROM {TABLE} "  # noqa: S608
            "WHERE attempt_id != ? AND pid IS NOT NULL AND started_at IS NOT NULL",
            (attempt_id,),
        ).fetchall()
        others.extend((int(pid), int(started)) for pid, started in rows)
    if table_exists(db, TERMINALS):
        rows = db.execute(
            "SELECT server_pid, server_birth_us, pane_pid, pane_birth_us, "
            "native_pid, native_birth_us "
            "FROM attempt_origin_terminals WHERE attempt_id != ?",
            (attempt_id,),
        ).fetchall()
        for server_pid, server_birth, pane_pid, pane_birth, native_pid, native_birth in rows:
            others.extend(
                (
                    (int(server_pid), int(server_birth) // 1_000_000),
                    (int(pane_pid), int(pane_birth) // 1_000_000),
                    (int(native_pid), int(native_birth) // 1_000_000),
                )
            )
    return others
