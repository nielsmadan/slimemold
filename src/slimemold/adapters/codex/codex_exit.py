import os
import sqlite3
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path

from slimemold.adapters.codex.codex_pane import inventory, pane_location, pane_root
from slimemold.adapters.codex.codex_transport import paired_terminal
from slimemold.runtime.bindings import binding_db, binding_store
from slimemold.runtime.self_exit import Process, ancestors, processes, same_program

CODEX_EXITS = ("app server exited", "thread no longer listed")


class UncertainGeneration(ValueError):
    pass


@dataclass(frozen=True)
class CodexGeneration:
    server: int
    pane: str
    pane_pid: int
    terminal: int
    server_start: str | None = None
    pane_start: str | None = None
    terminal_start: str | None = None

    def __post_init__(self) -> None:
        if any(
            type(p) is not int or p <= 0 for p in (self.server, self.pane_pid, self.terminal)
        ) or not isinstance(self.pane, str):
            raise ValueError("invalid Codex launch generation")
        stamps = (self.server_start, self.pane_start, self.terminal_start)
        if any(s is not None for s in stamps) and not all(
            isinstance(s, str) and datetime.fromisoformat(s).tzinfo is not None for s in stamps
        ):
            raise ValueError("invalid Codex process start times")


def recorded(
    env: Mapping[str, str], agent: str, sid: str, state: str
) -> tuple[int, str, str | None, str | None]:
    with binding_db(binding_store(env)) as conn:
        row = conn.execute(
            "SELECT app_server_pid, tmux_target, detail, process_started_at, app_server_socket FROM bindings WHERE agent=? AND session_id=? AND harness='codex' AND state=?",
            (agent, sid, state),
        ).fetchone()
    if (
        row is None
        or type(row[0]) is not int
        or row[0] <= 0
        or not isinstance(row[1], str)
        or (state == "failed" and row[2] not in CODEX_EXITS)
    ):
        raise UncertainGeneration("cannot confirm Codex binding")
    return row[0], row[1], row[3], row[4]


def terminal_pid(table: Mapping[int, Process], server: int, root: int) -> int:
    server_chain = ancestors(server, table)
    if root not in server_chain:
        raise UncertainGeneration("Codex server is not in its bound pane")
    candidates = [
        chain[0]
        for pid, proc in table.items()
        if pid not in server_chain
        and same_program(proc, table[server])
        and root in (chain := ancestors(pid, table))
        and server not in chain
    ]
    if len(candidates) != 1:
        raise UncertainGeneration("cannot identify one Codex terminal in the bound pane")
    return candidates[0]


def capture(env: Mapping[str, str], agent: str, sid: str) -> CodexGeneration:
    try:
        pid, target, started, endpoint = recorded(env, agent, sid, "live")
        root = pane_root(target, env)
        if root is None:
            raise UncertainGeneration("bound Codex pane is gone")
        table = processes()
        if pid not in table or not started or datetime.fromisoformat(started) != table[pid].start:
            raise UncertainGeneration("Codex process generation changed")
        try:
            registered = paired_terminal(Path(endpoint), table[pid].parent) if endpoint else None
        except (ValueError, OSError) as exc:
            raise UncertainGeneration("cannot verify paired Codex terminal") from exc
        try:
            terminal = registered if registered is not None else terminal_pid(table, pid, root)
            ui_chain = ancestors(terminal, table)
            server_chain = ancestors(pid, table)
        except ValueError as exc:
            raise UncertainGeneration("cannot establish the Codex launch ancestry") from exc
        if (
            root not in server_chain
            or root not in ui_chain
            or pid in ui_chain
            or not same_program(table[terminal], table[pid])
        ):
            raise UncertainGeneration("paired Codex terminal changed")
        return CodexGeneration(
            pid,
            target,
            root,
            terminal,
            table[pid].start.isoformat(),
            table[root].start.isoformat(),
            table[terminal].start.isoformat(),
        )
    except (sqlite3.Error, subprocess.SubprocessError) as exc:
        raise ValueError("cannot capture the old Codex launch") from exc


def pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        return False
    return False


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("call deadline expired")
    return left


def _list_processes(deadline: float | None) -> dict[int, Process]:
    left = _remaining(deadline)
    return processes() if left is None else processes(timeout=left)


def server_ended(pid: int, started: str | None, *, deadline: float | None = None) -> bool:
    if pid_gone(pid):
        return True
    if started is None:
        return False
    current = _list_processes(deadline).get(pid)
    return current is not None and current.start != datetime.fromisoformat(started)


def teardown_complete(
    env: Mapping[str, str], generation: CodexGeneration, *, deadline: float | None = None
) -> bool:
    return generation in gone_in_round(env, {generation}, deadline=deadline)


def gone_in_round(
    env: Mapping[str, str],
    generations: set[CodexGeneration],
    *,
    deadline: float | None = None,
) -> set[CodexGeneration]:
    @cache
    def table() -> dict[int, Process]:
        return _list_processes(deadline)

    @cache
    def panes(socket: str) -> dict[str, int]:
        left = _remaining(deadline)
        return inventory(socket, env) if left is None else inventory(socket, env, timeout=left)

    def gone(pid: int, stamp: str | None) -> bool:
        if stamp is None:
            return pid_gone(pid)
        proc = table().get(pid)
        return pid_gone(pid) if proc is None else proc.start != datetime.fromisoformat(stamp)

    def finished(g: CodexGeneration) -> bool:
        try:
            if not (
                gone(g.server, g.server_start)
                and gone(g.terminal, g.terminal_start)
                and gone(g.pane_pid, g.pane_start)
            ):
                return False
            socket, pane = pane_location(g.pane)
            current = panes(socket).get(pane)
            return current is None or (
                g.pane_start is not None
                and (current != g.pane_pid or (current in table() and gone(current, g.pane_start)))
            )
        except (ValueError, OSError, subprocess.SubprocessError):
            return False

    return {g for g in generations if finished(g)}


def server_gone(
    env: Mapping[str, str], agent: str, sid: str, *, deadline: float | None = None
) -> bool:
    try:
        _remaining(deadline)
        pid, target, started, _ = recorded(env, agent, sid, "failed")
        if not server_ended(pid, started, deadline=deadline):
            return False
        left = _remaining(deadline)
        found = pane_root(target, env) if left is None else pane_root(target, env, timeout=left)
        return found is None
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError):
        return False
