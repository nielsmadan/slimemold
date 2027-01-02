import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from slimemold.config.service_policy import account_home
from slimemold.config.sync import load_settings
from slimemold.runtime.bindings import configured_runtime_path
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.resource_sample import read_process_identity
from slimemold.runtime.self_exit import Process, ancestors, processes
from slimemold.scheduler.clock_io import child_environment
from slimemold.spores import spore_diagnostics
from slimemold.spores.attempt_members import PinnedLaunch, has_ownership_tables, stored
from slimemold.spores.attempt_origin import require_private_directory
from slimemold.spores.attempt_pulls import exists
from slimemold.spores.dispatch import transaction

TABLE = "attempt_failed_start_retirements"
UNPINNED_TABLE = "attempt_unpinned_retirements"
SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_failed_start_retirements (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_readiness(attempt_id),
    receipt TEXT NOT NULL UNIQUE,
    session TEXT,
    harness TEXT NOT NULL,
    launch TEXT NOT NULL,
    requested_at INTEGER NOT NULL,
    queued_at INTEGER,
    exited_at INTEGER,
    CHECK (harness IN ('pi','claude') OR (harness='codex' AND session IS NULL)),
    CHECK (session IS NOT NULL OR (queued_at IS NULL AND exited_at IS NOT NULL))
) STRICT
"""
UNPINNED_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_unpinned_retirements (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_readiness(attempt_id),
    receipt TEXT NOT NULL UNIQUE,
    harness TEXT NOT NULL CHECK (harness IN ('codex','pi','claude')),
    processes TEXT NOT NULL,
    requested_at INTEGER NOT NULL,
    exited_at INTEGER NOT NULL CHECK (exited_at > 0)
) STRICT
"""

IDENTITIES = """
CREATE TABLE IF NOT EXISTS attempt_start_identities (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    session TEXT
) STRICT
"""

SUPPORTED_HARNESSES = ("codex", "pi", "claude")
TERMINAL_ROLES = {"pi": "pi", "claude": "claude", "codex": "codex-terminal"}
SIGNAL_ORDER = ("child", "wrapper", "owner", "root")
TERMINAL_SECONDS = 2.0
EXIT_WAIT_SECONDS = 2.0
PANE_ROW = re.compile(
    rb"([1-9][0-9]*)\|(\$[0-9]+)\|(%[0-9]+)\|([1-9][0-9]*)\|0\|1\|1\|1\|([a-z0-9-]+)\n"
)


@dataclass(frozen=True)
class RecordedProcess:
    role: str
    part: str
    gen: Generation


@dataclass(frozen=True)
class UnpinnedLaunch:
    key: tuple[str, str, str]
    records: tuple[RecordedProcess, ...]

    @property
    def generations(self) -> tuple[Generation, ...]:
        return tuple(dict.fromkeys(record.gen for record in self.records))


@dataclass(frozen=True)
class _TerminalPane:
    tmux: str
    socket: Path
    source: tuple[int, int]
    session: str
    pane: str
    guard: str
    root: RecordedProcess


@dataclass(frozen=True)
class _PaneQuery:
    attempt: str
    agent: str
    harness: str
    records: Sequence[RecordedProcess]
    env: Mapping[str, str]
    runtime: Path | None
    read_processes: Callable[[], Mapping[int, Process]]


def mark(db: sqlite3.Connection, attempt: str, harness: str) -> None:
    db.execute(IDENTITIES)
    db.execute(
        "INSERT INTO attempt_start_identities VALUES (?,?)",
        (attempt, None if harness == "codex" else str(UUID(attempt))),
    )


def signature(launch: PinnedLaunch) -> str:
    return json.dumps((launch.key, launch.processes), separators=(",", ":"))


def unpinned_signature(launch: UnpinnedLaunch) -> str:
    rows = [[item.role, item.part, item.gen.pid, item.gen.started_at] for item in launch.records]
    return json.dumps((launch.key, rows), separators=(",", ":"))


def terminal_socket_name(harness: str, attempt: str, agent: str) -> str | None:
    if harness == "codex":
        return f"codex-{agent}-{attempt[:8]}.tmux"
    if harness in ("pi", "claude"):
        return f"{harness}-{agent}.tmux"
    return None


def require_not_unpinned_retired(db: sqlite3.Connection, attempt: str) -> None:
    if (
        exists(db, UNPINNED_TABLE)
        and db.execute(
            "SELECT 1 FROM attempt_unpinned_retirements WHERE attempt_id=?", (attempt,)
        ).fetchone()
    ):
        raise ValueError("this attempt has a retirement request")


def recorded_processes(
    db: sqlite3.Connection, attempt: str, launch: PinnedLaunch | None = None
) -> tuple[RecordedProcess, ...]:
    found: set[RecordedProcess] = set()
    if launch is not None:
        found.update(
            RecordedProcess(pin.role.value, pin.part, Generation(pin.pid, pin.started_at))
            for pin in launch.processes
        )
    if exists(db, "attempt_sandbox_wrappers"):
        found.update(
            RecordedProcess(str(role), "wrapper", Generation(int(pid), int(birth)))
            for role, pid, birth in db.execute(
                "SELECT role, pid, started_at FROM attempt_sandbox_wrappers WHERE attempt_id=?",
                (attempt,),
            )
        )
    if exists(db, "attempt_roots"):
        found.update(
            RecordedProcess(str(role), "root", Generation(int(pid), int(birth)))
            for role, pid, birth in db.execute(
                "SELECT role, pid, started_at FROM attempt_roots WHERE attempt_id=?",
                (attempt,),
            )
        )
    return tuple(sorted(found, key=lambda r: (r.role, r.part, r.gen.pid, r.gen.started_at)))


def unpinned_for(db: sqlite3.Connection, attempt: str) -> UnpinnedLaunch:
    if not exists(db, "attempt_starts"):
        raise ValueError("the failed start has no recorded startup processes")
    row = db.execute(
        "SELECT s.agent, s.harness, s.token, r.failure FROM attempt_starts s "
        "JOIN attempt_readiness r USING(attempt_id) "
        "WHERE s.attempt_id=? AND r.failure IS NOT NULL",
        (attempt,),
    ).fetchone()
    if row is None:
        raise ValueError("the launch has no failed-start process record")
    agent, harness, marker, failure = row
    if not isinstance(failure, str) or not failure.strip():
        raise ValueError("invalid dispatch readiness failure")
    if harness not in SUPPORTED_HARNESSES:
        raise ValueError("spore retire requires a Codex, Pi or Claude launch")
    expected_marker = attempt[:8] if harness == "codex" else attempt
    if marker != expected_marker:
        raise ValueError("failed startup has a different launch marker")
    records = recorded_processes(db, attempt)
    if not records:
        raise ValueError("no recorded processes for this failed start")
    return UnpinnedLaunch((str(agent), str(harness), str(marker)), records)


def has_joined_session(db: sqlite3.Connection, attempt: str) -> bool:
    if not exists(db, "attempt_readiness"):
        return False
    row = db.execute(
        "SELECT session FROM attempt_readiness WHERE attempt_id=?", (attempt,)
    ).fetchone()
    return row is not None and row[0] is not None


def session_for(db: sqlite3.Connection, attempt: str, launch: PinnedLaunch) -> str | None:
    if not exists(db, "attempt_start_identities"):
        raise ValueError("the launcher did not record failed-start retirement support")
    row = db.execute(
        "SELECT i.session,r.session,s.agent,s.harness,s.token,r.failure FROM attempt_start_identities i "
        "JOIN attempt_starts s USING(attempt_id) JOIN attempt_readiness r USING(attempt_id) "
        "WHERE i.attempt_id=? AND r.failure IS NOT NULL",
        (attempt,),
    ).fetchone()
    if row is None:
        raise ValueError("the launch has no failed-start retirement identity")
    assigned, joined, agent, harness, marker, failure = row
    if not isinstance(failure, str) or not failure.strip():
        raise ValueError("invalid dispatch readiness failure")
    if (
        launch.key[:2] != (agent, harness)
        or marker != (attempt[:8] if harness == "codex" else attempt)
        or (harness == "codex" and launch.key[2] != marker)
    ):
        raise ValueError("failed startup has a different launch marker")
    if harness == "codex":
        if assigned is not None:
            raise ValueError("the Codex launcher cannot assign an original thread")
        return None
    if assigned != str(UUID(attempt)):
        raise ValueError("failed startup has a different assigned session")
    if joined is not None and joined != assigned:
        raise ValueError("failed startup has conflicting native identities")
    return str(assigned)


def remaining_recorded(
    records: Sequence[RecordedProcess],
    *,
    read_processes: Callable[[], Mapping[int, Process]] = processes,
) -> tuple[RecordedProcess, ...]:
    table = read_processes()
    if os.getpid() not in table:
        raise ValueError("incomplete process snapshot")
    return tuple(record for record in records if record.gen.live(table))


def live_roles(records: Sequence[RecordedProcess]) -> str:
    return ", ".join(sorted({record.role for record in records}))


def _socket_id(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISSOCK(info.st_mode) else None


def _runtime_dir(env: Mapping[str, str]) -> Path | None:
    if not env.get("XDG_CONFIG_HOME") and not env.get("HOME"):
        return None
    try:
        config_home = Path(env.get("XDG_CONFIG_HOME") or Path(env["HOME"]) / ".config")
        config_path = config_home / "slimemold" / "config.toml"
        if config_path.is_file():
            bellhop_config = load_settings(
                config_path, account_home=account_home(env)
            ).bellhop_config
        else:
            bellhop_config = config_home / "bellhop" / "config.toml"
        path = configured_runtime_path(bellhop_config, env)
        require_private_directory(path.lstat())
    except (OSError, ValueError, KeyError, RuntimeError):
        return None
    return path


def _verify_darwin(gen: Generation) -> tuple[str, str | None]:
    try:
        info = read_process_identity(gen.pid)
    except ProcessLookupError:
        return "gone", None
    except (OSError, ValueError) as exc:
        return "uncertain", f"could not verify owner of PID {gen.pid} ({type(exc).__name__})"
    if info.started_us // 1_000_000 != gen.started_at:
        return "gone", None
    if info.uid != os.getuid():
        return "uncertain", f"PID {gen.pid} is not owned by the current user"
    return "live", None


def _read_proc_start(pid: int, proc_root: Path, clk_tck: int) -> int:
    stat_text = (proc_root / str(pid) / "stat").read_text(encoding="ascii", errors="replace")
    close = stat_text.rfind(")")
    if close < 0:
        raise ValueError("malformed /proc stat")
    tail = stat_text[close + 1 :].split()
    starttime = int(tail[19])
    if starttime < 0:
        raise ValueError("invalid process start ticks")
    boot_stat = proc_root / "stat"
    if not boot_stat.is_file():
        raise ValueError("missing /proc/stat")
    for line in boot_stat.read_text(encoding="ascii", errors="replace").splitlines():
        if line.startswith("btime "):
            return int(line.split()[1]) + starttime // clk_tck
    raise ValueError("missing btime in /proc/stat")


def _verify_proc(
    gen: Generation, *, proc_root: Path = Path("/proc"), clk_tck: int | None = None
) -> tuple[str, str | None]:
    try:
        uid = os.stat(proc_root / str(gen.pid)).st_uid
        ticks = os.sysconf("SC_CLK_TCK") if clk_tck is None else clk_tck
        if ticks <= 0:
            return "uncertain", f"invalid clock tick rate for PID {gen.pid}"
        start_sec = _read_proc_start(gen.pid, proc_root, ticks)
    except FileNotFoundError:
        return "gone", None
    except (OSError, ValueError, IndexError) as exc:
        return (
            "uncertain",
            f"could not verify start or owner of PID {gen.pid} ({type(exc).__name__})",
        )
    if start_sec != gen.started_at:
        return "gone", None
    if uid != os.getuid():
        return "uncertain", f"PID {gen.pid} is not owned by the current user"
    return "live", None


def _verify_uid_and_birth(gen: Generation) -> tuple[str, str | None]:
    return _verify_darwin(gen) if sys.platform == "darwin" else _verify_proc(gen)


def _lineage_mismatch(
    record: RecordedProcess,
    records: Sequence[RecordedProcess],
    table: Mapping[int, Process],
) -> str | None:
    gen = record.gen
    if record.part == "child":
        owners = [
            item.gen
            for item in records
            if item.role == record.role and item.part == "owner" and item.gen.live(table)
        ]
        if owners and all(
            owner.pid != gen.pid and table[gen.pid].parent != owner.pid for owner in owners
        ):
            return f"recorded {record.role} child PID {gen.pid} changed parent"
    if record.part in ("wrapper", "owner"):
        roots = [
            item.gen
            for item in records
            if item.role == record.role and item.part == "root" and item.gen.live(table)
        ]
        if roots:
            try:
                chain = ancestors(gen.pid, table)
            except ValueError:
                return f"incomplete ancestry for recorded {record.role} PID {gen.pid}"
            if all(root.pid != gen.pid and root.pid not in chain for root in roots):
                return f"recorded {record.role} PID {gen.pid} lost its recorded root"
    return None


def _verify_target(
    record: RecordedProcess,
    records: Sequence[RecordedProcess],
    table: Mapping[int, Process],
) -> tuple[str, str | None]:
    gen = record.gen
    if gen.pid <= 1 or gen.pid == os.getpid():
        return "uncertain", f"refusing to signal reserved or current PID {gen.pid}"
    if not gen.live(table):
        return "gone", None
    status, reason = _verify_uid_and_birth(gen)
    if status != "live":
        return status, reason
    if mismatch := _lineage_mismatch(record, records, table):
        return "uncertain", mismatch
    return "live", None


def _tmux_run(
    tmux: str, sock: Path, args: Sequence[str], env: Mapping[str, str], deadline: float
) -> subprocess.CompletedProcess[bytes]:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("private terminal query timed out")
    return subprocess.run(
        (tmux, "-S", str(sock), "-N", *args),
        cwd=sock.parent,
        env=child_environment(env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=left,
        check=False,
    )


def _pane_guard(root_pid: int, session: str, name: str, pane: str, pane_pid: int) -> str:
    checks: tuple[tuple[str, int | str], ...] = (
        ("pid", root_pid),
        ("server_sessions", 1),
        ("session_id", session),
        ("session_name", name),
        ("session_windows", 1),
        ("window_panes", 1),
        ("pane_id", pane),
        ("pane_pid", pane_pid),
        ("pane_dead", 0),
    )
    condition = "1"
    for key, value in checks:
        condition = f"#{{&&:{condition},#{{==:#{{{key}}},{value}}}}}"
    return condition


def _terminal_root(harness: str, records: Sequence[RecordedProcess]) -> RecordedProcess | None:
    role = TERMINAL_ROLES.get(harness)
    if role is None:
        return None
    return next((item for item in records if item.role == role and item.part == "root"), None)


def _socket_state(
    sock: Path,
) -> tuple[str, tuple[int, int] | None]:
    try:
        info = sock.lstat()
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "unverified", None
    if not stat.S_ISSOCK(info.st_mode):
        return "mismatch", None
    return "ready", (info.st_dev, info.st_ino)


def _terminal_root_state(query: _PaneQuery, root: RecordedProcess) -> str:
    table = query.read_processes()
    if os.getpid() not in table:
        return "unverified"
    status = _verify_target(root, query.records, table)[0]
    return status if status in ("live", "gone") else "mismatch"


def _locate_socket_path(
    query: _PaneQuery, name: str
) -> tuple[str, tuple[Path, tuple[int, int], str] | None]:
    base = _runtime_dir(query.env) if query.runtime is None else query.runtime
    if base is None:
        return "unverified", None
    try:
        require_private_directory(base.lstat())
    except (OSError, ValueError):
        return "mismatch", None
    sock = base / name
    state, source = _socket_state(sock)
    if source is None:
        return state, None
    tmux = shutil.which("tmux", path=query.env.get("PATH", os.defpath))
    if tmux is None or not Path(tmux).is_absolute():
        return "unavailable", None
    return "ready", (sock, source, tmux)


def _locate_socket(
    query: _PaneQuery,
) -> tuple[str, tuple[RecordedProcess, Path, tuple[int, int], str] | None]:
    root = _terminal_root(query.harness, query.records)
    name = terminal_socket_name(query.harness, query.attempt, query.agent)
    if root is None or name is None:
        return "missing", None
    root_state = _terminal_root_state(query, root)
    if root_state != "live":
        return root_state, None
    state, resolved = _locate_socket_path(query, name)
    if resolved is None:
        return state, None
    return "ready", (root, *resolved)


def _pane_format() -> tuple[str, ...]:
    return (
        "list-panes",
        "-a",
        "-F",
        (
            "#{pid}|#{session_id}|#{pane_id}|#{pane_pid}|#{pane_dead}"
            "|#{server_sessions}|#{session_windows}|#{window_panes}|#{session_name}"
        ),
    )


def _pane_owns_wrappers(
    query: _PaneQuery,
    root: RecordedProcess,
    pane_pid: int,
    table: Mapping[int, Process],
) -> bool:
    wrappers = [
        item.gen
        for item in query.records
        if item.role == root.role and item.part == "wrapper" and item.gen.live(table)
    ]
    for wrapper in wrappers:
        try:
            chain = ancestors(wrapper.pid, table)
        except ValueError:
            return False
        if pane_pid not in chain:
            return False
    return True


def _build_pane(
    query: _PaneQuery,
    located: tuple[RecordedProcess, Path, tuple[int, int], str],
    stdout: bytes,
) -> tuple[str, _TerminalPane | None]:
    root, sock, source, tmux = located
    match = PANE_ROW.fullmatch(stdout)
    if match is None:
        return "mismatch", None
    after = query.read_processes()
    if os.getpid() not in after:
        return "unverified", None
    server_pid, pane_pid = int(match[1]), int(match[4])
    session_id = match[2].decode("ascii")
    pane_id = match[3].decode("ascii")
    session_name = match[5].decode("ascii")
    owned = (
        server_pid == root.gen.pid
        and session_name == query.agent
        and _verify_target(root, query.records, after)[0] == "live"
        and pane_pid in after
        and after[pane_pid].parent == root.gen.pid
        and _pane_owns_wrappers(query, root, pane_pid, after)
        and _socket_id(sock) == source
    )
    if not owned:
        return "mismatch", None
    guard = _pane_guard(root.gen.pid, session_id, session_name, pane_id, pane_pid)
    return "owned", _TerminalPane(tmux, sock, source, session_id, pane_id, guard, root)


def _verified_pane(query: _PaneQuery, deadline: float) -> tuple[str, _TerminalPane | None]:
    try:
        state, located = _locate_socket(query)
        if located is None:
            return state, None
        root, sock, source, tmux = located
        table = query.read_processes()
        status = _verify_target(root, query.records, table)[0] if os.getpid() in table else ""
        if status != "live":
            return (
                ("unverified" if not status else "gone" if status == "gone" else "mismatch"),
                None,
            )
        reply = _tmux_run(tmux, sock, _pane_format(), query.env, deadline)
        if _socket_id(sock) != source:
            return "mismatch", None
        return (
            _build_pane(query, located, reply.stdout)
            if reply.returncode == 0
            else ("unverified", None)
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unverified", None


def capture_terminal(  # noqa: PLR0913
    attempt: str,
    agent: str,
    harness: str,
    records: Sequence[RecordedProcess],
    env: Mapping[str, str],
    *,
    runtime: Path | None = None,
    read_processes: Callable[[], Mapping[int, Process]] = processes,
) -> str | None:
    deadline = time.monotonic() + TERMINAL_SECONDS
    state, pane = _verified_pane(
        _PaneQuery(attempt, agent, harness, records, env, runtime, read_processes), deadline
    )
    if state != "owned" or pane is None or _socket_id(pane.socket) != pane.source:
        return None
    try:
        result = _tmux_run(
            pane.tmux,
            pane.socket,
            (
                "if-shell",
                "-F",
                "-t",
                pane.pane,
                pane.guard,
                f"capture-pane -p -J -t {pane.pane}",
                "",
            ),
            env,
            deadline,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if result.returncode or not result.stdout or _socket_id(pane.socket) != pane.source:
        return None
    return spore_diagnostics.redact_lines(result.stdout, env)


_TERMINAL_REFUSALS = {
    "mismatch": "private terminal identity mismatch; nothing ended",
    "replaced": (
        "private terminal socket changed after close was requested; "
        "no SIGTERM sent, run retire again"
    ),
    "timeout": (
        "timed out confirming that the private terminal closed; no SIGTERM sent, run retire again"
    ),
    "unavailable": "tmux unavailable; could not verify private terminal identity; nothing ended",
    "unconfirmed": (
        "could not confirm that the private terminal closed; no SIGTERM sent, run retire again"
    ),
    "unverified": "could not verify private terminal identity; nothing ended",
}


def _confirm_gone_after_kill(pane: _TerminalPane, query: _PaneQuery) -> str:
    state, source = _socket_state(pane.socket)
    if state == "ready" and source != pane.source:
        return "replaced"
    if state != "missing":
        return "unconfirmed"
    try:
        table = query.read_processes()
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unconfirmed"
    if os.getpid() not in table:
        return "unconfirmed"
    return (
        "closed" if _verify_target(pane.root, query.records, table)[0] == "gone" else "unconfirmed"
    )


def _kill_pane(pane: _TerminalPane, query: _PaneQuery, deadline: float) -> str:
    if _socket_id(pane.socket) != pane.source:
        return "mismatch"
    try:
        result = _tmux_run(
            pane.tmux,
            pane.socket,
            (
                "if-shell",
                "-F",
                "-t",
                pane.pane,
                pane.guard,
                (
                    f"set-hook -gu session-closed ; set-option -s exit-empty on ; "
                    f"kill-pane -t {pane.pane} ; display-message -p closed"
                ),
                "display-message -p mismatch",
            ),
            query.env,
            deadline,
        )
    except (TimeoutError, subprocess.TimeoutExpired):
        return "timeout"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unconfirmed"
    if result.returncode == 0 and result.stdout == b"closed\n":
        return "closed"
    if result.stdout == b"mismatch\n":
        return "mismatch"
    return _confirm_gone_after_kill(pane, query)


def _wait_for_exit(
    records: Sequence[RecordedProcess],
    timeout: float,
    read_processes: Callable[[], Mapping[int, Process]],
) -> tuple[RecordedProcess, ...]:
    end = time.monotonic() + timeout
    while True:
        remaining = remaining_recorded(records, read_processes=read_processes)
        if not remaining or time.monotonic() >= end:
            return remaining
        time.sleep(min(0.05, max(0.0, end - time.monotonic())))


def _try_private_terminal(  # noqa: PLR0913
    attempt: str,
    agent: str,
    harness: str,
    records: Sequence[RecordedProcess],
    env: Mapping[str, str],
    *,
    runtime: Path | None,
    read_processes: Callable[[], Mapping[int, Process]],
) -> tuple[str | None, bool]:
    query = _PaneQuery(attempt, agent, harness, records, env, runtime, read_processes)
    deadline = time.monotonic() + TERMINAL_SECONDS
    state, pane = _verified_pane(query, deadline)
    if state in ("missing", "gone"):
        return None, False
    if state != "owned" or pane is None:
        return _TERMINAL_REFUSALS.get(state, _TERMINAL_REFUSALS["unverified"]), True
    outcome = _kill_pane(pane, query, deadline)
    if outcome != "closed":
        return _TERMINAL_REFUSALS.get(outcome, _TERMINAL_REFUSALS["unconfirmed"]), True
    _wait_for_exit(records, EXIT_WAIT_SECONDS, read_processes)
    return None, False


def _verify_live_snapshot(
    records: Sequence[RecordedProcess], table: Mapping[int, Process]
) -> tuple[dict[RecordedProcess, str], str | None]:
    statuses: dict[RecordedProcess, str] = {}
    for item in records:
        if not item.gen.live(table):
            continue
        status, reason = _verify_target(item, records, table)
        if status not in ("live", "gone"):
            return statuses, reason or f"could not verify recorded {item.role} PID {item.gen.pid}"
        statuses[item] = status
    return statuses, None


def _signal_tier(
    tier: Sequence[RecordedProcess],
    records: Sequence[RecordedProcess],
    signaled: set[Generation],
    *,
    read_processes: Callable[[], Mapping[int, Process]],
    send_signal: Callable[[int, int], None],
) -> tuple[bool, str | None]:
    sent = False
    for item in tier:
        if item.gen in signaled:
            continue
        table = read_processes()
        if os.getpid() not in table:
            return sent, "incomplete process snapshot"
        statuses, uncertainty = _verify_live_snapshot(records, table)
        if uncertainty is not None:
            return sent, uncertainty
        if statuses.get(item) != "live":
            continue
        try:
            send_signal(item.gen.pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        except PermissionError:
            return sent, f"permission denied signaling PID {item.gen.pid}"
        signaled.add(item.gen)
        sent = True
    return sent, None


def stop_recorded(  # noqa: PLR0913
    attempt: str,
    agent: str,
    harness: str,
    records: Sequence[RecordedProcess],
    *,
    env: Mapping[str, str],
    runtime: Path | None = None,
    read_processes: Callable[[], Mapping[int, Process]] = processes,
    send_signal: Callable[[int, int], None] | None = None,
) -> str | None:
    signal_fn = os.kill if send_signal is None else send_signal
    initial = read_processes()
    if os.getpid() not in initial:
        raise ValueError("incomplete process snapshot")
    statuses, uncertainty = _verify_live_snapshot(records, initial)
    if uncertainty is not None:
        return uncertainty
    if not any(status == "live" for status in statuses.values()):
        return None
    refusal, abort = _try_private_terminal(
        attempt,
        agent,
        harness,
        records,
        env,
        runtime=runtime,
        read_processes=read_processes,
    )
    if abort or not remaining_recorded(records, read_processes=read_processes):
        return refusal
    signaled: set[Generation] = set()
    for part in SIGNAL_ORDER:
        tier = [item for item in records if item.part == part]
        sent, problem = _signal_tier(
            tier,
            records,
            signaled,
            read_processes=read_processes,
            send_signal=signal_fn,
        )
        if problem is not None:
            return problem
        if sent and not _wait_for_exit(records, EXIT_WAIT_SECONDS, read_processes):
            return None
    return None


def _load_start_records(
    directory: Path, attempt: str
) -> tuple[str, str, tuple[RecordedProcess, ...]] | None:
    with transaction(directory, initialize=False, read_only=True) as db:
        if not exists(db, "attempt_starts"):
            return None
        row = db.execute(
            "SELECT agent, harness FROM attempt_starts WHERE attempt_id=?", (attempt,)
        ).fetchone()
        if row is None:
            return None
        launch = stored(db, attempt) if has_ownership_tables(db) else None
        records = recorded_processes(db, attempt, launch)
        return (str(row[0]), str(row[1]), records) if records else None


def describe_live_state(
    directory: Path,
    attempt: str,
    env: Mapping[str, str],
    *,
    runtime: Path | None = None,
    read_processes: Callable[[], Mapping[int, Process]] = processes,
) -> tuple[bool | None, str | None, str | None]:
    with suppress(OSError, sqlite3.Error, ValueError):
        loaded = _load_start_records(directory, attempt)
        if loaded is None:
            return None, None, None
        agent, harness, records = loaded
        try:
            remaining = remaining_recorded(records, read_processes=read_processes)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None, "could not check whether recorded startup processes still run", None
        if not remaining:
            return False, "all recorded startup processes have exited", None
        detail = f"recorded startup process is still running ({live_roles(remaining)})"
        excerpt = capture_terminal(
            attempt,
            agent,
            harness,
            records,
            env,
            runtime=runtime,
            read_processes=read_processes,
        )
        return True, detail, excerpt
    return None, None, None
