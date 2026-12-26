import contextlib
import json
import os
import selectors
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from slimemold.diagnostics.usage_config import Settings

READ_CHUNK = 64 * 1024
STDERR_PREFIX_BYTES = 4096
ARGPARSE_ERROR_EXIT = 2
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


class RingleaderTotalsUnsupported(RunnerError):
    def __init__(self) -> None:
        super().__init__("ringleader_totals_unsupported")


def build_argv(executable: str, settings: Settings, day: str) -> list[str]:
    argv = [executable, "usage", "daily", "--zone", settings.zone, "--day", day, "--totals"]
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
) -> tuple[int, bytes, bytes]:
    if proc.stdout is None or proc.stderr is None:
        raise RingleaderFailed
    stdout_fd, stderr_fd = proc.stdout.fileno(), proc.stderr.fileno()
    deadline = clock() + timeout_seconds
    stdout = bytearray()
    stderr = bytearray()
    with selectors.DefaultSelector() as selector:
        for fd in (stdout_fd, stderr_fd):
            os.set_blocking(fd, False)
            selector.register(fd, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - clock()
            if remaining <= 0:
                raise RingleaderTimeout
            for key, _ in selector.select(timeout=remaining):
                try:
                    chunk = os.read(key.fd, READ_CHUNK)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fd)
                elif key.fd == stdout_fd:
                    if len(stdout) + len(chunk) > max_bytes:
                        raise RingleaderOutputLimit
                    stdout.extend(chunk)
                else:
                    stderr.extend(chunk[: STDERR_PREFIX_BYTES - len(stderr)])
    return _wait_exit(proc, deadline, clock), bytes(stdout), bytes(stderr)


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
            stderr=subprocess.PIPE,
            env=dict(env),
            start_new_session=True,
        )
    except FileNotFoundError:
        raise RingleaderNotInstalled from None
    except OSError:
        raise RingleaderFailed from None
    try:
        returncode, stdout, stderr = _read_bounded(proc, max_output_bytes, timeout_seconds, clock)
    except OSError:
        _stop_process(proc)
        raise RingleaderFailed from None
    except BaseException:
        _stop_process(proc)
        raise
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
    if (
        returncode == ARGPARSE_ERROR_EXIT
        and "--totals" in argv
        and not stdout.strip()
        and any(
            line.endswith(b": error: unrecognized arguments: --totals")
            for line in stderr.splitlines()
        )
    ):
        raise RingleaderTotalsUnsupported
    if returncode not in (0, 1):
        raise RingleaderFailed
    return _parse_json(stdout, returncode=returncode)
