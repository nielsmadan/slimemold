import contextlib
import json
import os
import selectors
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from slimemold.diagnostics.usage_config import Settings

READ_CHUNK = 64 * 1024
KILL_GRACE_SECONDS = 2.0


class RunnerError(Exception):
    code: str

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class RingleaderNotInstalled(RunnerError):
    def __init__(self) -> None:
        super().__init__("ringleader_not_installed")


class RingleaderTimeout(RunnerError):
    def __init__(self) -> None:
        super().__init__("ringleader_timeout")


class RingleaderOutputLimit(RunnerError):
    def __init__(self) -> None:
        super().__init__("ringleader_output_limit")


class RingleaderFailed(RunnerError):
    def __init__(self) -> None:
        super().__init__("ringleader_failed")


class RingleaderMalformed(RunnerError):
    def __init__(self) -> None:
        super().__init__("ringleader_malformed")


def build_argv(executable: str, settings: Settings, day: str) -> list[str]:
    argv = [executable, "usage", "daily", "--zone", settings.zone, "--day", day]
    for harness in settings.harnesses:
        for root in settings.roots[harness]:
            argv.extend(("--source", harness, "exclusive", str(root)))
    return argv


def resolve_executable(command: str, env: Mapping[str, str]) -> str:
    if "/" in command:
        path = Path(command)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise RingleaderNotInstalled
        return command
    found = shutil.which(command, path=env.get("PATH", ""))
    if found is None:
        raise RingleaderNotInstalled
    return found


def _stop_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(OSError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=KILL_GRACE_SECONDS)


def _reject_constant(value: str) -> object:
    raise ValueError(f"invalid JSON constant: {value}")


@dataclass(frozen=True)
class _ReadBounds:
    max_bytes: int
    deadline: float
    clock: Callable[[], float]


def _read_available(
    fd: int,
    proc: subprocess.Popen[bytes],
    chunks: list[bytes],
    total: int,
    bounds: _ReadBounds,
) -> tuple[int, bool]:
    while True:
        if bounds.clock() >= bounds.deadline:
            _stop_process(proc)
            raise RingleaderTimeout
        try:
            chunk = os.read(fd, READ_CHUNK)
        except BlockingIOError:
            return total, False
        if not chunk:
            return total, True
        total += len(chunk)
        if total > bounds.max_bytes:
            _stop_process(proc)
            raise RingleaderOutputLimit
        chunks.append(chunk)


def _wait_exit(proc: subprocess.Popen[bytes], deadline: float, clock: Callable[[], float]) -> int:
    remaining = deadline - clock()
    if remaining <= 0 and proc.poll() is None:
        _stop_process(proc)
        raise RingleaderTimeout
    try:
        return proc.wait(timeout=max(0.0, remaining))
    except subprocess.TimeoutExpired:
        _stop_process(proc)
        raise RingleaderTimeout from None


def _read_bounded(
    proc: subprocess.Popen[bytes],
    max_bytes: int,
    timeout_seconds: float,
    clock: Callable[[], float],
) -> tuple[int, bytes]:
    if proc.stdout is None:
        raise RingleaderFailed
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)
    deadline = clock() + timeout_seconds
    bounds = _ReadBounds(max_bytes, deadline, clock)
    chunks: list[bytes] = []
    total = 0
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - clock()
            if remaining <= 0:
                _stop_process(proc)
                raise RingleaderTimeout
            events = selector.select(timeout=min(remaining, 0.25))
            if not events:
                if proc.poll() is not None:
                    _read_available(fd, proc, chunks, total, bounds)
                    break
                continue
            total, eof = _read_available(fd, proc, chunks, total, bounds)
            if eof:
                break
    return _wait_exit(proc, deadline, clock), b"".join(chunks)


def _parse_json(raw: bytes, *, returncode: int) -> dict[str, object]:
    if not raw.strip():
        raise RingleaderFailed if returncode != 0 else RingleaderMalformed
    try:
        text = raw.decode("utf-8")
        parsed = json.loads(text, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise RingleaderFailed if returncode != 0 else RingleaderMalformed from None
    if not isinstance(parsed, dict):
        raise RingleaderFailed if returncode != 0 else RingleaderMalformed
    return parsed


def run_daily(
    settings: Settings,
    day: str,
    *,
    env: Mapping[str, str],
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, object]:
    executable = resolve_executable(settings.ringleader, env)
    argv = build_argv(executable, settings, day)
    return invoke_argv(
        argv,
        env=env,
        timeout_seconds=settings.timeout_seconds,
        max_output_bytes=settings.max_output_bytes,
        clock=clock,
    )


def invoke_argv(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout_seconds: float,
    max_output_bytes: int,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, object]:
    try:
        proc = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=dict(env),
            start_new_session=True,
        )
    except FileNotFoundError:
        raise RingleaderNotInstalled from None
    except OSError:
        raise RingleaderFailed from None
    try:
        returncode, stdout = _read_bounded(proc, max_output_bytes, timeout_seconds, clock)
    except OSError:
        _stop_process(proc)
        raise RingleaderFailed from None
    except BaseException:
        _stop_process(proc)
        raise
    finally:
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()
    if returncode not in (0, 1):
        raise RingleaderFailed
    return _parse_json(stdout, returncode=returncode)
