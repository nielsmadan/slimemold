import json
import os
import re
import sqlite3
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.launch_records import note_process_list_error
from slimemold.runtime.layout import valid_name
from slimemold.runtime.leftover_sessions import Generation, opencode_server_of, positive_int
from slimemold.runtime.resource_sample import read_process_identity
from slimemold.runtime.self_exit import Process, processes
from slimemold.spores.dispatch import checked_id, table_exists, transaction

# Earlier readers require a known harness and UUID session in the ordinary tables.
SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_opencode (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    cwd TEXT NOT NULL, deadline INTEGER NOT NULL, challenge TEXT NOT NULL UNIQUE,
    tmux_pid INTEGER, tmux_started_at INTEGER,
    pane_pid INTEGER, pane_started_at INTEGER,
    pid INTEGER, started_at INTEGER,
    session TEXT, message_id TEXT UNIQUE,
    delivered INTEGER NOT NULL DEFAULT 0 CHECK (delivered IN (0,1)),
    answered INTEGER NOT NULL DEFAULT 0 CHECK (answered IN (0,1)), failure TEXT,
    UNIQUE (pid, started_at),
    CHECK (session IS NULL OR (session='ses_' || attempt_id AND pid IS NOT NULL)),
    CHECK (session IS NOT NULL OR (delivered=0 AND answered=0)),
    CHECK (delivered=0 OR message_id IS NOT NULL)
) STRICT
"""

TERMINALS_TABLE = "attempt_opencode_terminals"
TERMINALS_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_opencode_terminals (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_opencode(attempt_id),
    socket TEXT NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL,
    tmux_birth_us INTEGER NOT NULL, pane_birth_us INTEGER NOT NULL,
    session BLOB NOT NULL, pane BLOB NOT NULL, name TEXT NOT NULL,
    server_birth_us INTEGER
) STRICT
"""

ACCEPTANCES_TABLE = "attempt_opencode_acceptances"
ACCEPTANCES_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_opencode_acceptances (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_opencode(attempt_id),
    lead TEXT NOT NULL, accepted_at INTEGER NOT NULL,
    outcome TEXT NOT NULL, evidence TEXT NOT NULL
) STRICT
"""

FREEZE_CLAIMS = """
CREATE TRIGGER IF NOT EXISTS freeze_opencode_accepted_claims BEFORE INSERT ON attempt_pulls
WHEN EXISTS (SELECT 1 FROM attempt_opencode_acceptances WHERE attempt_id=NEW.attempt_id)
BEGIN
    SELECT RAISE(ABORT, 'the lead already accepted this attempt; it cannot claim another pull request');
END
"""

FINISHES_TABLE = "attempt_opencode_finishes"
FINISHES_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_opencode_finishes (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_opencode(attempt_id),
    receipt TEXT NOT NULL UNIQUE, report TEXT NOT NULL
) STRICT
"""

DROPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_drops (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    decision TEXT NOT NULL UNIQUE,
    reason TEXT NOT NULL
) STRICT
"""

FREEZE_DROPS = """
CREATE TRIGGER IF NOT EXISTS freeze_opencode_finished_drops BEFORE INSERT ON attempt_drops
WHEN EXISTS (SELECT 1 FROM attempt_opencode_finishes WHERE attempt_id=NEW.attempt_id)
BEGIN
    SELECT RAISE(ABORT, 'attempt already finished and cannot be dropped');
END
"""

SHUTDOWNS_TABLE = "attempt_opencode_shutdowns"
SHUTDOWNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_opencode_shutdowns (
    finish_receipt TEXT PRIMARY KEY REFERENCES attempt_opencode_finishes(receipt),
    requested_at INTEGER NOT NULL,
    submission TEXT NOT NULL DEFAULT 'pending' CHECK (submission IN ('pending','submitting','submitted')),
    exited_at INTEGER
) STRICT
"""

RETIREMENTS_TABLE = "attempt_opencode_retirements"
RETIREMENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_opencode_retirements (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_opencode(attempt_id),
    receipt TEXT NOT NULL UNIQUE,
    session TEXT,
    failed INTEGER NOT NULL CHECK (failed IN (0,1)),
    launch TEXT NOT NULL,
    requested_at INTEGER NOT NULL,
    submission TEXT NOT NULL DEFAULT 'pending' CHECK (submission IN ('pending','submitting','submitted')),
    queued_at INTEGER,
    exited_at INTEGER,
    CHECK (failed=1 OR session='ses_' || attempt_id),
    CHECK (queued_at IS NULL OR submission IN ('submitting','submitted'))
) STRICT
"""

_SESSION_ID = re.compile(rb"\$[0-9]+")
_PANE_ID = re.compile(rb"%[0-9]+")


@dataclass(frozen=True)
class Start:
    cwd: Path
    terminal: Generation | None
    pane: Generation | None
    server: Generation | None


@dataclass(frozen=True)
class TerminalRecord:
    socket: Path
    source: tuple[int, int]
    session: bytes
    pane: bytes
    name: str


@dataclass(frozen=True)
class TerminalWitness:
    socket: Path
    source: tuple[int, int]
    tmux_birth_us: int
    pane_birth_us: int
    session: bytes
    pane: bytes
    name: str
    server_birth_us: int | None = None


def reserve(db: sqlite3.Connection, attempt: str, cwd: Path, deadline: int, challenge: str) -> None:
    if not cwd.is_absolute() or cwd.resolve(strict=True) != cwd or not cwd.is_dir():
        raise ValueError("expected a canonical OpenCode working directory")
    db.execute(SCHEMA)
    db.execute(
        "INSERT INTO attempt_opencode (attempt_id,cwd,deadline,challenge) VALUES (?,?,?,?)",
        (attempt, str(cwd), deadline, challenge),
    )


def generation(pid: object, stamp: object) -> Generation | None:
    if pid is None and stamp is None:
        return None
    return Generation(positive_int(pid), positive_int(stamp))


def stored(db: sqlite3.Connection, attempt: str) -> Start | None:
    if not table_exists(db, "attempt_opencode"):
        return None
    row = db.execute(
        "SELECT cwd,tmux_pid,tmux_started_at,pane_pid,pane_started_at,pid,started_at "
        "FROM attempt_opencode WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    cwd = Path(row[0])
    terminal, pane, server = (generation(*row[i : i + 2]) for i in (1, 3, 5))
    if (
        not cwd.is_absolute()
        or ".." in cwd.parts
        or (terminal is None) != (pane is None)
        or (server is not None and pane is None)
    ):
        raise ValueError("incomplete OpenCode launch evidence")
    return Start(cwd, terminal, pane, server)


def stored_witness(db: sqlite3.Connection, attempt: str) -> TerminalWitness | None:
    if not table_exists(db, TERMINALS_TABLE):
        return None
    row = db.execute(
        "SELECT socket,device,inode,tmux_birth_us,pane_birth_us,session,pane,name,server_birth_us "
        "FROM attempt_opencode_terminals WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    sock = Path(row[0])
    device, inode, tmux_us, pane_us, session, pane, name, server_us = row[1:]
    if (
        not sock.is_absolute()
        or ".." in sock.parts
        or type(device) is not int
        or type(inode) is not int
        or inode <= 0
        or type(tmux_us) is not int
        or tmux_us <= 0
        or type(pane_us) is not int
        or pane_us <= 0
        or not isinstance(session, bytes)
        or _SESSION_ID.fullmatch(session) is None
        or not isinstance(pane, bytes)
        or _PANE_ID.fullmatch(pane) is None
        or not isinstance(name, str)
        or not valid_name(name)
        or (server_us is not None and (type(server_us) is not int or server_us <= 0))
    ):
        raise ValueError("invalid OpenCode terminal witness")
    return TerminalWitness(sock, (device, inode), tmux_us, pane_us, session, pane, name, server_us)


def signature(start: Start) -> str:
    def pair(gen: Generation | None) -> tuple[int, int] | None:
        return None if gen is None else (gen.pid, gen.started_at)

    return json.dumps(
        (pair(start.terminal), pair(start.pane), pair(start.server)),
        separators=(",", ":"),
    )


def pinned_generations(start: Start) -> tuple[Generation, ...]:
    return tuple(gen for gen in (start.terminal, start.pane, start.server) if gen is not None)


def start_timestamp(db: sqlite3.Connection, attempt: str) -> int | None:
    if not table_exists(db, "attempt_opencode"):
        return None
    row = db.execute(
        "SELECT tmux_started_at,pane_started_at,started_at FROM attempt_opencode WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    stamps = [value for value in row if type(value) is int and value > 0]
    return min(stamps) if stamps else None


def ready_row(db: sqlite3.Connection, attempt: str) -> tuple[str, str, str, str] | None:
    if not table_exists(db, "attempt_opencode"):
        return None
    row = db.execute(
        "SELECT r.project,r.task,r.lead,v.session FROM attempts a JOIN requests r USING(receipt) "
        "JOIN attempt_opencode v USING(attempt_id) WHERE a.attempt_id=? AND "
        "v.session IS NOT NULL AND v.delivered=1 AND v.answered=1 AND v.failure IS NULL",
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    return str(row[0]), str(row[1]), str(row[2]), str(row[3])


def failed_row(db: sqlite3.Connection, attempt: str) -> tuple[str, str | None, str] | None:
    if not table_exists(db, "attempt_opencode"):
        return None
    row = db.execute(
        "SELECT r.lead,v.session,v.failure FROM attempts a JOIN requests r USING(receipt) "
        "JOIN attempt_opencode v USING(attempt_id) WHERE a.attempt_id=? AND v.failure IS NOT NULL",
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    return str(row[0]), (None if row[1] is None else str(row[1])), str(row[2])


def has_finish(db: sqlite3.Connection, attempt: str) -> bool:
    return (
        table_exists(db, FINISHES_TABLE)
        and db.execute(
            "SELECT 1 FROM attempt_opencode_finishes WHERE attempt_id=?", (attempt,)
        ).fetchone()
        is not None
    )


def finish_receipt_for_attempt(db: sqlite3.Connection, attempt: str) -> str | None:
    if not table_exists(db, FINISHES_TABLE):
        return None
    row = db.execute(
        "SELECT receipt FROM attempt_opencode_finishes WHERE attempt_id=?", (attempt,)
    ).fetchone()
    return checked_id(row[0], "finish receipt") if row is not None else None


def finish_attempt_for_receipt(db: sqlite3.Connection, receipt: str) -> str | None:
    if not table_exists(db, FINISHES_TABLE):
        return None
    row = db.execute(
        "SELECT attempt_id FROM attempt_opencode_finishes WHERE receipt=?", (receipt,)
    ).fetchone()
    return checked_id(row[0], "attempt ID") if row is not None else None


def has_retirement(db: sqlite3.Connection, attempt: str) -> bool:
    return (
        table_exists(db, RETIREMENTS_TABLE)
        and db.execute(
            "SELECT 1 FROM attempt_opencode_retirements WHERE attempt_id=?", (attempt,)
        ).fetchone()
        is not None
    )


def process_generation(table: Mapping[int, Process], pid: int) -> Generation:
    process = table.get(pid)
    if process is None:
        raise ValueError("the OpenCode terminal process is missing")
    return Generation(pid, int(process.start.timestamp()))


def process_table(directory: Path, attempt: str) -> dict[int, Process]:
    try:
        return processes()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        note_process_list_error(directory, f"spore-{attempt}", exc)
        raise


def _verified_birth_us(pid: int, started_at: int, label: str) -> int:
    info = read_process_identity(pid)
    if (
        info.uid != os.getuid()
        or info.started_us <= 0
        or info.started_us // 1_000_000 != started_at
    ):
        raise ValueError(f"the OpenCode {label} process identity changed")
    return info.started_us


def _validate_witness(
    attempt: str, witness: TerminalRecord, terminal: Generation, pane: Generation
) -> TerminalWitness:
    if (
        not witness.socket.is_absolute()
        or ".." in witness.socket.parts
        or _SESSION_ID.fullmatch(witness.session) is None
        or _PANE_ID.fullmatch(witness.pane) is None
        or witness.name != f"spore-{attempt}"
    ):
        raise ValueError("invalid OpenCode private terminal witness")
    sock_stat = witness.socket.lstat()
    if (
        not stat.S_ISSOCK(sock_stat.st_mode)
        or (sock_stat.st_dev, sock_stat.st_ino) != witness.source
    ):
        raise ValueError("the OpenCode private terminal socket changed")
    tmux_us = _verified_birth_us(terminal.pid, terminal.started_at, "terminal")
    pane_us = _verified_birth_us(pane.pid, pane.started_at, "pane")
    return TerminalWitness(
        witness.socket,
        witness.source,
        tmux_us,
        pane_us,
        witness.session,
        witness.pane,
        witness.name,
    )


def record_terminal(  # noqa: PLR0913
    directory: Path,
    attempt: str,
    cwd: Path,
    tmux_pid: int,
    pane_pid: int,
    *,
    witness: TerminalRecord | None = None,
) -> None:
    table = process_table(directory, attempt)
    terminal = process_generation(table, tmux_pid)
    pane = process_generation(table, pane_pid)
    if table[pane_pid].parent != tmux_pid or pane.started_at < terminal.started_at:
        raise ValueError("the OpenCode pane does not belong to the private terminal")
    saved_witness = (
        _validate_witness(attempt, witness, terminal, pane) if witness is not None else None
    )
    with transaction(directory, initialize=False) as db:
        changed = db.execute(
            "UPDATE attempt_opencode SET tmux_pid=?,tmux_started_at=?,pane_pid=?,pane_started_at=? "
            "WHERE attempt_id=? AND cwd=? AND tmux_pid IS NULL AND failure IS NULL",
            (terminal.pid, terminal.started_at, pane.pid, pane.started_at, attempt, str(cwd)),
        ).rowcount
        if changed != 1:
            raise ValueError("the OpenCode terminal does not match the reserved attempt")
        if saved_witness is not None:
            db.execute(TERMINALS_SCHEMA)
            db.execute(
                "INSERT INTO attempt_opencode_terminals"
                "(attempt_id,socket,device,inode,tmux_birth_us,pane_birth_us,session,pane,name) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    attempt,
                    str(saved_witness.socket),
                    saved_witness.source[0],
                    saved_witness.source[1],
                    saved_witness.tmux_birth_us,
                    saved_witness.pane_birth_us,
                    saved_witness.session,
                    saved_witness.pane,
                    saved_witness.name,
                ),
            )


def observe_server(directory: Path, attempt: str) -> None:
    with transaction(directory, initialize=False, read_only=True) as db:
        start = stored(db, attempt)
        witness = stored_witness(db, attempt)
    if start is None or start.terminal is None or start.pane is None or start.server is not None:
        return
    table = process_table(directory, attempt)
    pane = start.pane
    if (
        not start.terminal.live(table)
        or not pane.live(table)
        or table[pane.pid].parent != start.terminal.pid
    ):
        raise ValueError("the OpenCode terminal or pane changed before startup")
    servers = [pid for pid in table if opencode_server_of(pane.pid, pid, table)]
    if not servers:
        return
    if len(servers) != 1:
        raise ValueError("the OpenCode pane has ambiguous server processes")
    server = process_generation(table, servers[0])
    if server.started_at < pane.started_at:
        raise ValueError("the OpenCode server predates the pane")
    server_birth_us = (
        _verified_birth_us(server.pid, server.started_at, "server") if witness is not None else None
    )
    with transaction(directory, initialize=False) as db:
        current = stored(db, attempt)
        if current == start:
            db.execute(
                "UPDATE attempt_opencode SET pid=?,started_at=? WHERE attempt_id=? AND failure IS NULL",
                (server.pid, server.started_at, attempt),
            )
            if server_birth_us is not None and table_exists(db, TERMINALS_TABLE):
                db.execute(
                    "UPDATE attempt_opencode_terminals SET server_birth_us=? "
                    "WHERE attempt_id=? AND server_birth_us IS NULL",
                    (server_birth_us, attempt),
                )
        elif current is None or current.server != server:
            raise ValueError("the OpenCode launch changed during observation")
