import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

from slimemold.runtime.launch_records import Kind, dispatch_roles
from slimemold.runtime.layout import valid_name
from slimemold.runtime.leftover_sessions import (
    Generation,
    LaunchKey,
    Member,
    consistent_pair,
    member,
    member_files,
    opencode_server_of,
    positive_int,
)
from slimemold.runtime.self_exit import Process, processes
from slimemold.spores import attempt_opencode
from slimemold.spores.dispatch import checked_id, table_exists, transaction

LAUNCHES = """
CREATE TABLE attempt_launches (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    agent TEXT NOT NULL, harness TEXT NOT NULL, launch_id TEXT NOT NULL,
    UNIQUE (agent, harness, launch_id)
) STRICT
"""
PROCESSES = """
CREATE TABLE attempt_processes (
    attempt_id TEXT NOT NULL REFERENCES attempt_launches(attempt_id),
    role TEXT NOT NULL, part TEXT NOT NULL, nonce TEXT NOT NULL,
    pid INTEGER NOT NULL, started_at INTEGER NOT NULL,
    PRIMARY KEY (attempt_id, role, part), UNIQUE (pid, started_at)
) STRICT
"""


@dataclass(frozen=True)
class StartedMember:
    owner: Generation
    child: Generation | None


class ProcessPin(NamedTuple):
    role: Kind
    part: str
    nonce: str
    pid: int
    started_at: int


@dataclass(frozen=True)
class PinnedLaunch:
    key: LaunchKey
    processes: tuple[ProcessPin, ...]
    cwd: Path | None = None
    terminal: Generation | None = None

    def process_mismatch(self, table: Mapping[int, Process], *, phase: str) -> str | None:
        owners = {p.role: p.pid for p in self.processes if p.part == "owner"}
        if self.terminal is not None and (
            not self.terminal.live(table)
            or owners[Kind.OPENCODE] not in table
            or table[owners[Kind.OPENCODE]].parent != self.terminal.pid
        ):
            return "the OpenCode pane lost its private terminal"
        for p in self.processes:
            if not Generation(p.pid, p.started_at).live(table):
                return f"a pinned process exited before {phase}"
            if p.part != "child":
                continue
            owner = owners[p.role]
            if p.role == Kind.OPENCODE:
                if not opencode_server_of(owner, p.pid, table):
                    return "the OpenCode server no longer belongs to the pinned pane"
            elif table[p.pid].parent != owner:
                return "a pinned process changed parent"
        return None


def expected_roles(key: LaunchKey) -> set[Kind]:
    agent, harness, launch_id = key
    if not valid_name(agent):
        raise ValueError("invalid launch agent")
    width = 8 if harness == "codex" else 32
    if not re.fullmatch(rf"[0-9a-f]{{{width}}}", launch_id):
        raise ValueError("invalid dispatch launch key")
    return dispatch_roles(harness)


def checked_launch(key: LaunchKey, pins: tuple[ProcessPin, ...]) -> PinnedLaunch:
    roles = expected_roles(key)
    parts = {(role, "owner") for role in roles} | {(role, "child") for role in roles - {Kind.PI}}
    if {(pin.role, pin.part) for pin in pins} != parts or len(pins) != len(parts):
        raise ValueError("incomplete or duplicate launch members")
    if len({positive_int(pin.pid) for pin in pins}) != len(pins):
        raise ValueError("overlapping launch processes")
    for pin in pins:
        positive_int(pin.started_at)
        checked_id(pin.nonce, "member nonce")
    role_nonces = {(pin.role, pin.nonce) for pin in pins}
    if len(role_nonces) != len(roles) or len({nonce for _, nonce in role_nonces}) != len(roles):
        raise ValueError("inconsistent launch member nonces")
    return PinnedLaunch(key, tuple(sorted(pins)))


def match_member(record: Member, started: StartedMember) -> list[ProcessPin]:
    child = None if record.kind == Kind.PI else record.harness_process
    if record.ended_at is not None or started != StartedMember(record.owner, child):
        raise ValueError("member differs from the processes started by the launcher")
    return [
        ProcessPin(record.kind, part, record.nonce, generation.pid, generation.started_at)
        for part, generation in (("owner", record.owner), ("child", child))
        if generation is not None
    ]


def observe(
    directory: Path, key: LaunchKey, started: Mapping[Kind, StartedMember], attempt: str
) -> PinnedLaunch:
    roles = expected_roles(key)
    if roles != started.keys():
        raise ValueError("incomplete launcher observation")
    prefix = f"{key[0]}.{key[2]}."

    def files() -> dict[Path, tuple[int, ...]]:
        return {p: v for p, v in member_files(directory).items() if p.name.startswith(prefix)}

    before = files()
    records = [member(path) for path in before]
    if len(records) != len(roles) or {r.kind for r in records} != roles:
        raise ValueError("incomplete or duplicate launch members")
    if any(r.key != key for r in records) or not consistent_pair(records):
        raise ValueError("inconsistent launch members")
    if key[1] == "claude" and records[0].session != str(UUID(attempt)):
        raise ValueError("Claude launch record names a different native session")
    pins = tuple(pin for record in records for pin in match_member(record, started[record.kind]))
    result = checked_launch(key, pins)
    table = processes()
    for record in records:
        if not all(g.live(table) for g in record.generations):
            raise ValueError("launch process generation is no longer live")
        if record.kind != Kind.PI and table[record.harness_process.pid].parent != record.owner.pid:
            raise ValueError("launch child has a different parent")
    if before != files():
        raise ValueError("launch records changed during observation")
    return result


def has_ownership_tables(db: sqlite3.Connection) -> bool:
    tables = db.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name IN "
        "('attempt_launches','attempt_processes')"
    ).fetchall()
    if len(tables) == 1:
        raise ValueError("incomplete dispatch ownership schema")
    return bool(tables) or table_exists(db, "attempt_opencode")


def require_attempt(db: sqlite3.Connection, attempt_id: str) -> None:
    exists = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='attempts'")
    if (
        not exists.fetchone()
        or not db.execute(
            "SELECT 1 FROM attempts JOIN requests USING (receipt) WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
    ):
        raise ValueError("unknown dispatch attempt")


def opencode_launch(attempt: str, start: attempt_opencode.Start) -> PinnedLaunch | None:
    if start.pane is None or start.server is None:
        return None
    key = (f"spore-{attempt}", "opencode", attempt)
    pins = (
        ProcessPin(Kind.OPENCODE, "owner", attempt, start.pane.pid, start.pane.started_at),
        ProcessPin(Kind.OPENCODE, "child", attempt, start.server.pid, start.server.started_at),
    )
    return replace(checked_launch(key, pins), cwd=start.cwd, terminal=start.terminal)


def stored(db: sqlite3.Connection, attempt_id: str) -> PinnedLaunch | None:
    start = attempt_opencode.stored(db, attempt_id)
    if not table_exists(db, "attempt_launches"):
        return opencode_launch(attempt_id, start) if start is not None else None
    key = db.execute(
        "SELECT agent, harness, launch_id FROM attempt_launches WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    rows = db.execute(
        "SELECT role, part, nonce, pid, started_at FROM attempt_processes WHERE attempt_id=? LIMIT 5",
        (attempt_id,),
    )
    pins = tuple(
        ProcessPin(Kind(role), part, nonce, pid, at) for role, part, nonce, pid, at in rows
    )
    if key is None:
        if pins:
            raise ValueError("stored processes lack a launch")
        return opencode_launch(attempt_id, start) if start is not None else None
    if start is not None or key[1] == "opencode":
        raise ValueError("conflicting dispatch launch records")
    return checked_launch((key[0], key[1], key[2]), pins)


def recover_launch(directory: Path, attempt_id: str) -> PinnedLaunch | None:
    checked_id(attempt_id, "attempt ID")
    with transaction(directory, initialize=False) as db:
        require_attempt(db, attempt_id)
        return stored(db, attempt_id) if has_ownership_tables(db) else None


def pin_launch(
    directory: Path, attempt_id: str, key: LaunchKey, started: Mapping[Kind, StartedMember]
) -> PinnedLaunch:
    checked_id(attempt_id, "attempt ID")
    with transaction(directory, initialize=False) as db:
        require_attempt(db, attempt_id)
        launch = observe(directory / "launches", key, started, attempt_id)
        if (
            table_exists(db, "attempt_unpinned_retirements")
            and db.execute(
                "SELECT 1 FROM attempt_unpinned_retirements WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
        ):
            raise ValueError("this attempt has a retirement request")
        if has_ownership_tables(db):
            previous = stored(db, attempt_id)
            if previous is not None:
                if previous != launch:
                    raise ValueError("attempt already owns different launch members")
                return previous
        if not table_exists(db, "attempt_launches"):
            db.execute(LAUNCHES)
            db.execute(PROCESSES)
        db.execute("INSERT INTO attempt_launches VALUES (?,?,?,?)", (attempt_id, *key))
        db.executemany(
            "INSERT INTO attempt_processes VALUES (?,?,?,?,?,?)",
            [(attempt_id, *pin) for pin in launch.processes],
        )
        return launch


def other_process_generations(db: sqlite3.Connection, attempt_id: str) -> list[tuple[int, int]]:
    others: list[tuple[int, int]] = []
    for table_name in ("attempt_processes", "attempt_roots", "attempt_sandbox_wrappers"):
        if table_exists(db, table_name):
            rows = db.execute(
                f"SELECT pid, started_at FROM {table_name} WHERE attempt_id != ?",  # noqa: S608
                (attempt_id,),
            ).fetchall()
            others.extend((int(pid), int(started)) for pid, started in rows)
    if table_exists(db, "attempt_opencode"):
        for row in db.execute(
            "SELECT tmux_pid,tmux_started_at,pane_pid,pane_started_at,pid,started_at "
            "FROM attempt_opencode WHERE attempt_id != ?",
            (attempt_id,),
        ):
            others.extend((row[i], row[i + 1]) for i in (0, 2, 4) if row[i] is not None)
    return others
