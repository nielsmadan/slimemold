import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread

from slimemold.runtime import darwin_proc
from slimemold.runtime.bindings import binding_db, binding_store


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


EXIT_TTL_SECONDS = 120
PROCESS_TIMEOUT = 3
SESSION_PATTERN = r"[a-zA-Z0-9][a-zA-Z0-9_.-]*"
SHELLS = {"/bin/bash", "/bin/zsh", "/bin/sh"}
SIDE_SESSION = "SLIMEMOLD_SIDE_SESSION"
SIDE_SESSION_REFUSED = (
    "this is a side session; the person at the terminal closes it with the harness's own "
    "exit command"
)


def _check_deadline(deadline: float, timeout: float) -> None:
    if time.monotonic() >= deadline:
        raise subprocess.TimeoutExpired("process table", timeout)


def _darwin_processes(*, timeout: float = PROCESS_TIMEOUT) -> dict[int, Process]:
    deadline = time.monotonic() + timeout
    _check_deadline(deadline, timeout)
    entries = darwin_proc.process_table()
    _check_deadline(deadline, timeout)
    table: dict[int, Process] = {}
    for info in entries:
        _check_deadline(deadline, timeout)
        name = darwin_proc.executable_name(info)
        _check_deadline(deadline, timeout)
        table[info.pid] = Process(info.parent, datetime.fromtimestamp(info.started_at, UTC), name)
    return table


def _ps_processes(*, timeout: float = PROCESS_TIMEOUT) -> dict[int, Process]:
    child = subprocess.Popen(
        ["/bin/ps", "-axo", "pid=,ppid=,lstart=,comm="],
        env={"LC_ALL": "C", "TZ": "UTC0"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        stdout, stderr = child.communicate(timeout=timeout)
    except BaseException:
        try:
            child.kill()
        except PermissionError:
            # A sandbox can forbid killing its unsandboxed ps. Reap it off the caller's path.
            Thread(target=child.wait, daemon=True).start()
        else:
            child.wait()
        raise
    finally:
        if child.stdout is not None:
            child.stdout.close()
        if child.stderr is not None:
            child.stderr.close()
    if child.returncode:
        raise subprocess.CalledProcessError(child.returncode, child.args, stdout, stderr)
    table = {}
    for line in stdout.splitlines():
        pid, parent, *rest = line.split(maxsplit=7)
        # A process without a command still counts: one missing from the table is taken for ended.
        started, exe = rest[:5], "".join(rest[5:])
        stamp = datetime.strptime(" ".join(started), "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)
        table[int(pid)] = Process(int(parent), stamp, exe)
    return table


def processes(*, timeout: float = PROCESS_TIMEOUT) -> dict[int, Process]:
    if sys.platform == "darwin":
        return _darwin_processes(timeout=timeout)
    return _ps_processes(timeout=timeout)


def same_program(first: Process, second: Process) -> bool:
    name = Path(first.executable).name
    return bool(name) and name == Path(second.executable).name


def startup_processes(
    read: Callable[..., dict[int, Process]], deadline: float
) -> dict[int, Process]:
    remaining = deadline - time.time()
    # An answer can still arrive during late delivery recovery.
    timeout = min(PROCESS_TIMEOUT, remaining) if remaining > 0 else PROCESS_TIMEOUT
    try:
        return read(timeout=timeout)
    except subprocess.TimeoutExpired:
        remaining = deadline - time.time()
        if remaining <= 0:
            raise
        return read(timeout=min(PROCESS_TIMEOUT, remaining))


def startup_process_table() -> dict[int, Process]:
    return startup_processes(processes, time.time() + 2 * PROCESS_TIMEOUT)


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


def antigravity_request_dir(env: Mapping[str, str]) -> Path:
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    state = Path(env.get("XDG_STATE_HOME") or home / ".local/state")
    return state / "slimemold" / "antigravity-exit"


def check_private_dir(directory: Path) -> None:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("antigravity exit directory must be a real directory")
    st = directory.lstat()
    if st.st_uid != os.geteuid() or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        raise ValueError("antigravity exit directory permissions are unsafe")


def store_antigravity_request(target: Path, payload: Mapping[str, object]) -> None:
    directory = target.parent
    fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=f".{target.stem}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def write_antigravity_request(
    owner: Owner, env: Mapping[str, str], *, now: float | None = None
) -> str:
    if not re.fullmatch(SESSION_PATTERN, owner.session):
        raise ValueError("invalid bound session identity")
    directory = antigravity_request_dir(env)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    check_private_dir(directory)
    receipt = secrets.token_hex(16)
    payload = {
        "version": 1,
        "session": owner.session,
        "pid": owner.pid,
        "process_started_at": owner.start.isoformat(),
        "receipt": receipt,
        "expires_at": (time.time() if now is None else now) + EXIT_TTL_SECONDS,
        "input_digest": None,
    }
    store_antigravity_request(directory / f"{owner.session}.json", payload)
    return receipt


def request_exit(env: Mapping[str, str]) -> str:
    if env.get(SIDE_SESSION):
        raise ValueError(SIDE_SESSION_REFUSED)
    db = binding_store(env)
    pid = os.getpid()
    try:
        table = processes()
    except PermissionError as exc:
        raise ValueError(
            "process list is blocked by the terminal sandbox; disable the sandbox for permanent agents"
        ) from exc
    owner = caller(db, pid, table)
    if owner.harness == "codex":
        raise ValueError("use the launcher's no-argument slimemold.exit tool in Codex")
    if owner.harness == "antigravity":
        return f"slimemold exit: requested {write_antigravity_request(owner, env)}"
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
