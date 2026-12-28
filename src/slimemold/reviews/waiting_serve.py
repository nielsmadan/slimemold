import contextlib
import os
import signal
import stat
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType

from slimemold.reviews import waiting
from slimemold.runtime.events import render
from slimemold.runtime.self_exit import Process, processes


@dataclass(frozen=True)
class Timing:
    poll: float = 1.0
    retry: float = 5.0
    run: float = 40.0
    term: float = 0.2


def has_request(directory: Path, now: float) -> bool:
    try:
        fd = waiting.open_requests_dir(directory)
    except (OSError, ValueError):
        return False
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                with contextlib.suppress(OSError):
                    info = entry.stat(follow_symlinks=False)
                    if (
                        stat.S_ISREG(info.st_mode)
                        and now - info.st_mtime <= waiting.STALE_REQUEST_SECONDS
                    ):
                        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


def executable_identity(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def process_table() -> dict[int, Process] | None:
    for timeout in (0.3, 0.6, 1.0):
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            if table := processes(timeout=timeout):
                return table
    return None


def descendant_groups(root: int, table: Mapping[int, Process]) -> dict[int, Process]:
    parents: dict[int, list[int]] = {}
    for pid, proc in table.items():
        parents.setdefault(proc.parent, []).append(pid)
    groups: dict[int, Process] = {}
    pending = list(parents.get(root, ()))
    while pending:
        pid = pending.pop()
        pending.extend(parents.get(pid, ()))
        with contextlib.suppress(ProcessLookupError):
            if os.getpgid(pid) == pid:
                groups[pid] = table[pid]
    return groups


def signal_group(pgid: int, sig: signal.Signals) -> None:
    # Darwin can return EPERM for a group containing only zombies.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def cancel(pgid: int, grace: float) -> bool:
    table = process_table()
    groups = {} if table is None else descendant_groups(pgid, table)
    for group in groups:
        signal_group(group, signal.SIGTERM)
    signal_group(pgid, signal.SIGTERM)
    time.sleep(grace)
    if not groups:
        return table is not None
    checked = process_table()
    if checked is None:
        return False
    for group, previous in groups.items():
        current = checked.get(group)
        # The group may outlive its leader, or the leader's PID may have been reused.
        if current is None or current.start == previous.start:
            signal_group(group, signal.SIGKILL)
    return True


def wait_status(pid: int, deadline: float, stopping: Callable[[], bool]) -> str:
    while not stopping():
        # Keep the group leader's PID reserved until the group has been signaled.
        if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None:
            return "exited"
        left = deadline - time.monotonic()
        if left <= 0:
            return "timeout"
        time.sleep(min(0.05, left))
    return "interrupted"


def run_once(
    argv: Sequence[str], env: Mapping[str, str], timing: Timing, stopping: Callable[[], bool]
) -> dict[str, object]:
    try:
        child = subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, ValueError):
        return {"status": "unavailable"}
    result = "interrupted"
    cleanup_complete = True
    try:
        result = wait_status(child.pid, time.monotonic() + timing.run, stopping)
    finally:
        try:
            if result != "exited":
                cleanup_complete = cancel(child.pid, timing.term)
        finally:
            signal_group(child.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=timing.term)
    if not cleanup_complete:
        return {"status": result, "cleanup_incomplete": True}
    if result != "exited":
        return {"status": result}
    return {"status": "ok" if child.returncode == 0 else "failed", "exit": child.returncode}


def serve(
    state: Path,
    argv: Sequence[str],
    env: Mapping[str, str],
    entrypoint: Path,
    *,
    timing: Timing = Timing(),
) -> int:
    requests = state / waiting.REQUESTS_DIR
    installed = executable_identity(entrypoint)
    stopped = False

    def stop(_signal: int, _frame: FrameType | None) -> None:
        nonlocal stopped
        stopped = True

    def stopping() -> bool:
        return stopped

    term = signal.signal(signal.SIGTERM, stop)
    interrupt = signal.signal(signal.SIGINT, stop)
    try:
        next_run = 0.0
        while not stopped:
            current = executable_identity(entrypoint)
            if current is not None:
                if installed is not None and current != installed:
                    break
                installed = current
            if time.monotonic() >= next_run and has_request(requests, time.time()) and not stopped:
                start = time.monotonic()
                result = run_once(argv, env, timing, stopping)
                duration = time.monotonic() - start
                event = {"event": "waiting-serve", "duration_ms": round(duration * 1000), **result}
                print(render(event, time.time()), flush=True)
                delay = timing.poll if result["status"] == "ok" else timing.retry
                next_run = time.monotonic() + delay
                continue
            time.sleep(timing.poll)
    finally:
        signal.signal(signal.SIGTERM, term)
        signal.signal(signal.SIGINT, interrupt)
    return 0
