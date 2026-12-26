import contextlib
import json
import os
import selectors
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet

from slimemold.runtime.events import printable

DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_OUTPUT_BYTES = 1024 * 1024
REAP_SECONDS = 0.2
STDERR_TAIL_BYTES = 512
MINIMAL_ENV_KEYS = ("PATH", "HOME", "LANG")
READ_CHUNK_BYTES = 65536


class TriggerError(ValueError):
    pass


class TriggerTimeoutError(TriggerError):
    pass


def _reject_constant(value: str) -> object:
    raise TriggerError(f"trigger output contains invalid JSON constant: {value}")


def _validate_command(command: Sequence[str]) -> list[str]:
    if (
        isinstance(command, (str, bytes))
        or not command
        or not all(isinstance(arg, str) and "\0" not in arg for arg in command)
        or not command[0].strip()
    ):
        raise TriggerError("trigger command must be a non-empty list of strings")
    return list(command)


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


def _read_streams(
    child: subprocess.Popen[bytes],
    until: float,
    max_output_bytes: int,
) -> tuple[bytes, bytes]:
    if child.stdout is None or child.stderr is None:
        raise TriggerError("trigger pipes unavailable")
    stdout_fd = child.stdout.fileno()
    stderr_fd = child.stderr.fileno()
    out = bytearray()
    err = bytearray()
    with child.stdout, child.stderr, selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ, "stdout")
        selector.register(child.stderr, selectors.EVENT_READ, "stderr")
        while selector.get_map():
            left = until - time.monotonic()
            if left <= 0:
                raise TriggerTimeoutError("trigger timeout")
            ready = selector.select(left)
            if not ready:
                raise TriggerTimeoutError("trigger timeout")
            for key, _ in ready:
                if key.data == "stdout":
                    part = os.read(
                        stdout_fd, min(READ_CHUNK_BYTES, max_output_bytes + 1 - len(out))
                    )
                    if not part:
                        selector.unregister(key.fileobj)
                        continue
                    out.extend(part)
                    if len(out) > max_output_bytes:
                        raise TriggerError("trigger output too large")
                else:
                    part = os.read(stderr_fd, READ_CHUNK_BYTES)
                    if not part:
                        selector.unregister(key.fileobj)
                        continue
                    if len(err) < STDERR_TAIL_BYTES:
                        err.extend(part[: STDERR_TAIL_BYTES - len(err)])
    return bytes(out), bytes(err)


def _parse_items(raw: bytes) -> list[dict[str, object]]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TriggerError("trigger output is not valid UTF-8") from exc
    try:
        parsed = json.loads(text, parse_constant=_reject_constant)
    except TriggerError:
        raise
    except (ValueError, RecursionError) as exc:
        raise TriggerError("trigger output is not valid JSON") from exc
    if not isinstance(parsed, list):
        raise TriggerError("trigger output must be a JSON list")
    items: list[dict[str, object]] = []
    seen: set[str] = set()
    for index, entry in enumerate(parsed):
        if not isinstance(entry, dict):
            raise TriggerError(f"trigger item {index} must be a JSON object")
        item_id = entry.get("id")
        if (
            not isinstance(item_id, str)
            or not item_id
            or not item_id.strip()
            or not item_id.isprintable()
            or "\0" in item_id
        ):
            raise TriggerError(f"trigger item {index} has an invalid id")
        if item_id in seen:
            raise TriggerError(f"trigger output contains duplicate id {item_id!r}")
        seen.add(item_id)
        items.append(entry)
    return items


def run_trigger(
    command: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> list[dict[str, object]]:
    argv = _validate_command(command)
    if timeout_seconds <= 0:
        raise TriggerError("trigger timeout must be positive")
    if max_output_bytes < 1:
        raise TriggerError("trigger output limit must be positive")
    minimal_env = {key: env[key] for key in MINIMAL_ENV_KEYS if key in env}
    until = time.monotonic() + timeout_seconds
    try:
        child = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=minimal_env,
            start_new_session=True,
        )
    except OSError as exc:
        raise TriggerError(f"trigger command unavailable: {exc}") from exc
    try:
        raw_out, raw_err = _read_streams(child, until, max_output_bytes)
        if not _wait_unreaped(child, until):
            raise TriggerTimeoutError("trigger timeout")
        if child.returncode is None:
            _kill_group(child.pid, signal.SIGKILL)
        try:
            status = child.wait(timeout=REAP_SECONDS)
        except subprocess.TimeoutExpired:
            raise TriggerTimeoutError("trigger timeout") from None
    finally:
        _terminate_group(child)
    if status != 0:
        detail = printable(raw_err.decode("utf-8", errors="replace").strip())[:200]
        suffix = f": {detail}" if detail else ""
        raise TriggerError(f"trigger exited with status {status}{suffix}")
    return _parse_items(raw_out)


def filter_new_items(
    items: Sequence[dict[str, object]], handed_over: AbstractSet[str]
) -> list[dict[str, object]]:
    return [item for item in items if item["id"] not in handed_over]
