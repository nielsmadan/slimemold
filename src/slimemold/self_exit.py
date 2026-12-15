import json
import os
import re
import socket
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from slimemold.bindings import binding_db, binding_store


@dataclass(frozen=True)
class Process:
    parent: int
    start: datetime
    executable: str


@dataclass(frozen=True)
class Owner:
    agent: str
    harness: str
    session: str
    pid: int
    start: datetime


SHELLS = {"/bin/bash", "/bin/zsh", "/bin/sh"}


def processes(*, timeout: float = 3) -> dict[int, Process]:
    report = subprocess.run(
        ["/bin/ps", "-axo", "pid=,ppid=,lstart=,comm="],
        env={"LC_ALL": "C", "TZ": "UTC0"},
        capture_output=True,
        check=True,
        text=True,
        timeout=timeout,
    )
    table = {}
    for line in report.stdout.splitlines():
        pid, parent, *started, exe = line.split(maxsplit=7)
        stamp = datetime.strptime(" ".join(started), "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)
        table[int(pid)] = Process(int(parent), stamp, exe)
    return table


def ancestors(start: int, table: Mapping[int, Process]) -> list[int]:
    chain: list[int] = []
    pid = start
    while pid > 0:
        if pid in chain or pid not in table:
            raise ValueError("incomplete caller ancestry")
        chain.append(pid)
        pid = table[pid].parent
    return chain


def caller(db: Path, pid: int, table: Mapping[int, Process]) -> Owner:
    return bound_ancestor(db, ancestors(pid, table)[1:], table)


def bound_ancestor(db: Path, chain: list[int], table: Mapping[int, Process]) -> Owner:
    with binding_db(db) as conn:
        rows = conn.execute(
            "SELECT agent, harness, session_id, CASE WHEN harness='codex' THEN app_server_pid ELSE pid END, "
            "process_started_at FROM bindings WHERE state='live'"
        ).fetchall()
    matches = [row for row in rows if row[3] in chain]
    if len(matches) != 1:
        raise ValueError("expected exactly one bound session in caller ancestry")
    agent, harness, sid, p, stamp = matches[0]
    if sum(row[2] == sid for row in rows) != 1:
        raise ValueError("session identity is bound more than once")
    if not isinstance(stamp, str) or datetime.fromisoformat(stamp) != table[p].start:
        raise ValueError("bound process start does not match")
    if not isinstance(sid, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", sid):
        raise ValueError("invalid bound session identity")
    if any(table[item].executable not in SHELLS for item in chain[: chain.index(p)]):
        raise ValueError("caller is not a direct harness tool or its shell")
    return Owner(agent, harness, sid, p, table[p].start)


def peer_pid(sock: socket.socket) -> int:
    if sys.platform != "darwin":
        raise ValueError("unsupported platform for adapter peer credentials")
    return sock.getsockopt(0, 2)  # Darwin SOL_LOCAL, LOCAL_PEERPID


def request_exit(env: Mapping[str, str]) -> str:
    db = binding_store(env)
    pid = os.getpid()
    table = processes()
    owner = caller(db, pid, table)
    if owner.harness == "codex":
        raise ValueError("use the launcher's no-argument slimemold.exit tool in Codex")
    endpoint = env.get("SLIMEMOLD_EXIT_ADAPTER")
    if not endpoint or owner.harness not in {"pi", "claude"}:
        raise ValueError("no supported self-exit adapter for this tool call")
    expected = owner.pid if owner.harness == "pi" else table[owner.pid].parent
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(3)
        sock.connect(endpoint)
        if peer_pid(sock) != expected:
            raise ValueError("adapter does not belong to the bound harness")
        sock.sendall(b'{"event":"request"}\n')
        with sock.makefile("rb") as stream:
            response = json.loads(stream.readline(1024))
    if not isinstance(response, dict) or response.get("session") != owner.session:
        raise ValueError("adapter has not confirmed the bound session")
    if response.get("store") != str(db.absolute()):
        raise ValueError("adapter and caller disagree on the Bellhop store")
    receipt = response.get("receipt")
    if not isinstance(receipt, str) or not re.fullmatch(r"[0-9a-f]{32}", receipt):
        raise ValueError("invalid self-exit receipt")
    if caller(db, pid, processes()) != owner:
        raise ValueError("session binding changed before acknowledgment")
    return f"slimemold exit: requested {receipt}"
