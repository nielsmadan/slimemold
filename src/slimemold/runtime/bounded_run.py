import contextlib
import os
import selectors
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

READ_CHUNK_BYTES = 65536
REAP_SECONDS = 0.2


class BudgetExpired(Exception):
    pass


@dataclass(frozen=True)
class Deadline:
    at: float
    monotonic: Callable[[], float] = time.monotonic

    def left(self, cap: float) -> float:
        remaining_seconds = self.at - self.monotonic()
        if remaining_seconds <= 0:
            raise BudgetExpired("time budget expired")
        return min(cap, remaining_seconds)

    def expired(self) -> bool:
        return self.monotonic() >= self.at


def remaining(deadline: Deadline | None, cap: float) -> float:
    return cap if deadline is None else deadline.left(cap)


class BoundedRunError(ValueError):
    pass


class BoundedTimeoutError(BoundedRunError):
    def __init__(self, message: str = "process timed out", *, stderr: bytes = b"") -> None:
        super().__init__(message)
        self.stderr = stderr


class BoundedOutputLimitError(BoundedRunError):
    pass


class BoundedUnavailableError(BoundedRunError):
    pass


@dataclass(frozen=True)
class BoundedResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    stderr_truncated: bool = False


def _wait_unreaped(child: subprocess.Popen[bytes], until: float) -> bool:
    while child.returncode is None:
        try:
            info = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        except ChildProcessError:
            return False
        if info is not None:
            return True
        left = until - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(0.01, left))
    return True


def _kill_group(pid: int, sig: int) -> None:
    # Darwin returns EPERM when signaling a zombie-only process group.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


def _terminate_group(child: subprocess.Popen[bytes]) -> None:
    if child.returncode is not None:
        return
    _kill_group(child.pid, signal.SIGTERM)
    _wait_unreaped(child, time.monotonic() + REAP_SECONDS)
    if child.returncode is None:
        _kill_group(child.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=REAP_SECONDS)


def _append_stderr(err: bytearray, part: bytes, limit: int, *, tail: bool) -> bool:
    if limit == 0:
        return True
    if tail:
        if len(part) >= limit:
            truncated = bool(err) or len(part) > limit
            err[:] = part[-limit:]
            return truncated
        err.extend(part)
        if len(err) > limit:
            del err[: len(err) - limit]
            return True
        return False
    remaining_stderr = limit - len(err)
    if remaining_stderr <= 0:
        return True
    err.extend(part[:remaining_stderr])
    return len(part) > remaining_stderr


def _read_streams(
    child: subprocess.Popen[bytes],
    until: float,
    max_stdout_bytes: int,
    max_stderr_bytes: int,
    *,
    stderr_tail: bool = False,
) -> tuple[bytes, bytes, bool]:
    if child.stdout is None or child.stderr is None:
        raise BoundedRunError("process pipes unavailable")
    stdout_fd = child.stdout.fileno()
    stderr_fd = child.stderr.fileno()
    out = bytearray()
    err = bytearray()
    stderr_truncated = False
    with child.stdout, child.stderr, selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ, "stdout")
        selector.register(child.stderr, selectors.EVENT_READ, "stderr")
        while selector.get_map():
            left = until - time.monotonic()
            if left <= 0:
                raise BoundedTimeoutError("process timed out", stderr=bytes(err))
            ready = selector.select(left)
            if not ready:
                raise BoundedTimeoutError("process timed out", stderr=bytes(err))
            for key, _ in ready:
                if key.data == "stdout":
                    part = os.read(
                        stdout_fd, min(READ_CHUNK_BYTES, max_stdout_bytes + 1 - len(out))
                    )
                    if not part:
                        selector.unregister(key.fileobj)
                        continue
                    out.extend(part)
                    if len(out) > max_stdout_bytes:
                        raise BoundedOutputLimitError("process output exceeded size limit")
                else:
                    part = os.read(stderr_fd, READ_CHUNK_BYTES)
                    if not part:
                        selector.unregister(key.fileobj)
                        continue
                    if _append_stderr(err, part, max_stderr_bytes, tail=stderr_tail):
                        stderr_truncated = True
    return bytes(out), bytes(err), stderr_truncated


def run_bounded(  # noqa: PLR0913
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout_seconds: float,
    max_stdout_bytes: int,
    max_stderr_bytes: int,
    cwd: Path | None = None,
    stderr_tail: bool = False,
) -> BoundedResult:
    if timeout_seconds <= 0:
        raise BoundedTimeoutError("process timed out")
    if max_stdout_bytes < 1:
        raise BoundedRunError("stdout limit must be positive")
    if max_stderr_bytes < 0:
        raise BoundedRunError("stderr limit must be non-negative")
    until = time.monotonic() + timeout_seconds
    try:
        child = subprocess.Popen(
            list(argv),
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(env),
            start_new_session=True,
        )
    except OSError as exc:
        raise BoundedUnavailableError(str(exc)) from exc
    try:
        raw_out, raw_err, stderr_truncated = _read_streams(
            child, until, max_stdout_bytes, max_stderr_bytes, stderr_tail=stderr_tail
        )
        if not _wait_unreaped(child, until):
            raise BoundedTimeoutError("process timed out", stderr=raw_err)
        if child.returncode is None:
            _kill_group(child.pid, signal.SIGKILL)
        try:
            status = child.wait(timeout=REAP_SECONDS)
        except subprocess.TimeoutExpired:
            raise BoundedTimeoutError("process timed out", stderr=raw_err) from None
    finally:
        _terminate_group(child)
    return BoundedResult(status, raw_out, raw_err, stderr_truncated=stderr_truncated)
