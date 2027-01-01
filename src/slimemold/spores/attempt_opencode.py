import sqlite3
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.launch_records import note_process_list_error
from slimemold.runtime.leftover_sessions import Generation, positive_int
from slimemold.runtime.self_exit import Process, processes, same_program
from slimemold.spores.dispatch import table_exists, transaction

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


@dataclass(frozen=True)
class Start:
    cwd: Path
    terminal: Generation | None
    pane: Generation | None
    server: Generation | None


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


def record_terminal(directory: Path, attempt: str, cwd: Path, tmux_pid: int, pane_pid: int) -> None:
    table = process_table(directory, attempt)
    terminal = process_generation(table, tmux_pid)
    pane = process_generation(table, pane_pid)
    if table[pane_pid].parent != tmux_pid or pane.started_at < terminal.started_at:
        raise ValueError("the OpenCode pane does not belong to the private terminal")
    with transaction(directory, initialize=False) as db:
        changed = db.execute(
            "UPDATE attempt_opencode SET tmux_pid=?,tmux_started_at=?,pane_pid=?,pane_started_at=? "
            "WHERE attempt_id=? AND cwd=? AND tmux_pid IS NULL AND failure IS NULL",
            (terminal.pid, terminal.started_at, pane.pid, pane.started_at, attempt, str(cwd)),
        ).rowcount
        if changed != 1:
            raise ValueError("the OpenCode terminal does not match the reserved attempt")


def observe_server(directory: Path, attempt: str) -> None:
    with transaction(directory, initialize=False, read_only=True) as db:
        start = stored(db, attempt)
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
    children = [
        pid
        for pid, proc in table.items()
        if proc.parent == pane.pid and same_program(table[pane.pid], proc)
    ]
    if not children:
        return
    if len(children) != 1:
        raise ValueError("the OpenCode pane has ambiguous server processes")
    server = process_generation(table, children[0])
    if server.started_at < pane.started_at:
        raise ValueError("the OpenCode server predates the pane")
    with transaction(directory, initialize=False) as db:
        current = stored(db, attempt)
        if current == start:
            db.execute(
                "UPDATE attempt_opencode SET pid=?,started_at=? WHERE attempt_id=? AND failure IS NULL",
                (server.pid, server.started_at, attempt),
            )
        elif current is None or current.server != server:
            raise ValueError("the OpenCode launch changed during observation")
