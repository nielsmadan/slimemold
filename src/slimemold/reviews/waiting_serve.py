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
from slimemold.runtime.process_group import (
    cancel_blocking,
    descendant_groups,
    executable_identity,
    other_descendant_groups,
    other_group_members_alive,
    signal_group,
)
from slimemold.runtime.process_group import (
    process_table as _process_table,
)
from slimemold.runtime.self_exit import Process, processes

__all__ = [
    "Timing",
    "cancel",
    "descendant_groups",
    "executable_identity",
    "has_request",
    "process_table",
    "processes",
    "run_once",
    "serve",
    "serve_with_parent",
    "signal_group",
    "wait_status",
]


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


def process_table() -> dict[int, Process] | None:
    return _process_table(read_processes=processes)


def cancel(pgid: int, grace: float) -> bool:
    return cancel_blocking(pgid, grace, read_processes=processes)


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


def _cancel_own_group(pid: int, grace: float) -> tuple[int, ...] | None:
    others = other_descendant_groups(pid, read_processes=processes)
    signal_group(pid, signal.SIGTERM)
    if grace > 0:
        deadline = time.monotonic() + grace
        while True:
            try:
                exited = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
            except ChildProcessError:
                break
            if exited and other_group_members_alive(pid, read_processes=processes) is False:
                break
            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(0.05, left))
    return others


def run_once(
    argv: Sequence[str],
    env: Mapping[str, str],
    timing: Timing,
    stopping: Callable[[], bool],
    *,
    own_group_only: bool = False,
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
    other_groups: tuple[int, ...] | None = None
    try:
        result = wait_status(child.pid, time.monotonic() + timing.run, stopping)
    finally:
        try:
            if result != "exited":
                if own_group_only:
                    other_groups = _cancel_own_group(child.pid, timing.term)
                else:
                    cleanup_complete = cancel(child.pid, timing.term)
        finally:
            signal_group(child.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=timing.term)
    extra: dict[str, object] = {}
    if other_groups:
        extra["other_groups_left"] = list(other_groups)
    if not cleanup_complete:
        return {"status": result, "cleanup_incomplete": True, **extra}
    if result != "exited":
        return {"status": result, **extra}
    return {
        "status": "ok" if child.returncode == 0 else "failed",
        "exit": child.returncode,
        **extra,
    }


@dataclass(frozen=True)
class _ServeTarget:
    state: Path
    argv: Sequence[str]
    env: Mapping[str, str]
    entrypoint: Path
    exit_with_parent: bool = False


def _run_serve(target: _ServeTarget, timing: Timing) -> int:
    requests = target.state / waiting.REQUESTS_DIR
    installed = executable_identity(target.entrypoint)
    initial_ppid = os.getppid() if target.exit_with_parent else 0
    stopped = False

    def stop(_signal: int, _frame: FrameType | None) -> None:
        nonlocal stopped
        stopped = True

    def stopping() -> bool:
        return stopped or (
            target.exit_with_parent and (initial_ppid <= 1 or os.getppid() != initial_ppid)
        )

    term = signal.signal(signal.SIGTERM, stop)
    interrupt = signal.signal(signal.SIGINT, stop)
    try:
        next_run = 0.0
        while not stopping():
            current = executable_identity(target.entrypoint)
            if current is not None:
                if installed is not None and current != installed:
                    break
                installed = current
            if (
                time.monotonic() >= next_run
                and has_request(requests, time.time())
                and not stopping()
            ):
                start = time.monotonic()
                result = run_once(
                    target.argv,
                    target.env,
                    timing,
                    stopping,
                    own_group_only=target.exit_with_parent,
                )
                duration = time.monotonic() - start
                event = {"event": "waiting-serve", "duration_ms": round(duration * 1000), **result}
                try:
                    print(render(event, time.time()), flush=True)
                except BrokenPipeError:
                    break
                delay = timing.poll if result["status"] == "ok" else timing.retry
                next_run = time.monotonic() + delay
                continue
            time.sleep(timing.poll)
    finally:
        signal.signal(signal.SIGTERM, term)
        signal.signal(signal.SIGINT, interrupt)
    return 0


def serve(
    state: Path,
    argv: Sequence[str],
    env: Mapping[str, str],
    entrypoint: Path,
    *,
    timing: Timing = Timing(),
) -> int:
    return _run_serve(_ServeTarget(state, argv, env, entrypoint, exit_with_parent=False), timing)


def serve_with_parent(
    state: Path,
    argv: Sequence[str],
    env: Mapping[str, str],
    entrypoint: Path,
    *,
    timing: Timing = Timing(),
) -> int:
    return _run_serve(_ServeTarget(state, argv, env, entrypoint, exit_with_parent=True), timing)
