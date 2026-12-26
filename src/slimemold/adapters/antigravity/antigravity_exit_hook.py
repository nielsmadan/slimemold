import hashlib
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from slimemold.runtime.self_exit import (
    SESSION_PATTERN,
    Process,
    ancestors,
    antigravity_request_dir,
    check_private_dir,
    processes,
    store_antigravity_request,
)
from slimemold.scheduler.clock_io import JSON, child_environment
from slimemold.spores.attempt_origin import unique_fields
from slimemold.spores.dispatch_observation import REPORT_LIMIT

MAX_REQUEST_BYTES = 4096
CANCEL_EVENTS = ("PreToolUse", "UserPromptSubmit")
EXIT_DELAY_SECONDS = 1.0


def read_event() -> JSON | None:
    try:
        raw = sys.stdin.buffer.read(REPORT_LIMIT + 1)
        if len(raw) > REPORT_LIMIT:
            return None
        event = json.loads(raw, object_pairs_hook=unique_fields)
    except (OSError, ValueError, RecursionError):
        return None
    return event if isinstance(event, dict) else None


def root_conversation(event: JSON) -> str | None:
    conversation = event.get("conversationId")
    if not isinstance(conversation, str) or not re.fullmatch(SESSION_PATTERN, conversation):
        return None
    root = event.get("rootConversationId")
    if root is not None and (not isinstance(root, str) or (root and root != conversation)):
        return None
    return conversation


def ancestor_agy(pid: int, table: Mapping[int, Process]) -> tuple[int, datetime] | None:
    try:
        chain = ancestors(pid, table)[1:]
    except ValueError:
        return None
    for ancestor in chain:
        if Path(table[ancestor].executable).name == "agy":
            return ancestor, table[ancestor].start
    return None


def read_request(path: Path) -> JSON | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        st = path.lstat()
        if st.st_uid != os.geteuid() or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
            return None
        if st.st_size > MAX_REQUEST_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def input_digest(event: JSON) -> str | None:
    text = event.get("lastUserInput")
    if not isinstance(text, str):
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def matching_request(
    data: JSON, *, conversation: str, agy_pid: int, agy_start: datetime
) -> tuple[float, str | None] | None:
    pid = data.get("pid")
    stamp = data.get("process_started_at")
    receipt = data.get("receipt")
    expires_at = data.get("expires_at")
    recorded_digest = data.get("input_digest")
    if (
        data.get("version") != 1
        or data.get("session") != conversation
        or type(pid) is not int
        or pid != agy_pid
        or not isinstance(stamp, str)
        or not isinstance(receipt, str)
        or not re.fullmatch(r"[0-9a-f]{32}", receipt)
        or isinstance(expires_at, bool)
        or not isinstance(expires_at, (int, float))
        or not math.isfinite(expires_at)
        or (
            recorded_digest is not None
            and (
                not isinstance(recorded_digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", recorded_digest)
            )
        )
    ):
        return None
    try:
        started = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return (float(expires_at), recorded_digest) if started == agy_start else None


def _load_matching_request(
    request_path: Path, *, conversation: str, agy_pid: int, agy_start: datetime
) -> tuple[JSON, float, str | None] | None:
    try:
        check_private_dir(request_path.parent)
    except (OSError, ValueError):
        return None
    data = read_request(request_path)
    if data is None:
        return None
    matched = matching_request(
        data, conversation=conversation, agy_pid=agy_pid, agy_start=agy_start
    )
    if matched is None:
        return None
    expires_at, recorded_digest = matched
    return data, expires_at, recorded_digest


def _handle_pre_invocation(event: JSON, request_path: Path, data: JSON, *, now: float) -> None:
    if event.get("invocationNum") == 0:
        with suppress(OSError):
            request_path.unlink()
        return
    digest = input_digest(event)
    recorded_digest = data.get("input_digest")
    expires_at = float(data["expires_at"])
    if recorded_digest is None:
        if digest is not None and now < expires_at:
            with suppress(OSError):
                store_antigravity_request(request_path, {**data, "input_digest": digest})
        return
    if digest != recorded_digest:
        with suppress(OSError):
            request_path.unlink()


def _handle_stop(
    event: JSON, request_path: Path, data: JSON, *, agy_pid: int, now: float
) -> tuple[str, int, str] | None:
    if event.get("terminationReason") != "NO_TOOL_CALL" or event.get("fullyIdle") is not True:
        return None
    recorded_digest = data.get("input_digest")
    if recorded_digest is not None and input_digest(event) != recorded_digest:
        with suppress(OSError):
            request_path.unlink()
        return None
    if now >= float(data["expires_at"]):
        return None
    return str(data["session"]), agy_pid, str(data["receipt"])


def handle_event(
    event: JSON,
    *,
    env: Mapping[str, str],
    pid: int,
    table: Mapping[int, Process],
    now: float,
) -> tuple[str, int, str] | None:
    kind = event.get("hookEventName")
    handled = kind in ("Stop", "PreInvocation", *CANCEL_EVENTS)
    conversation = root_conversation(event) if handled else None
    agy = ancestor_agy(pid, table) if conversation is not None else None
    if agy is None or conversation is None:
        return None
    agy_pid, agy_start = agy
    request_path = antigravity_request_dir(env) / f"{conversation}.json"
    loaded = _load_matching_request(
        request_path, conversation=conversation, agy_pid=agy_pid, agy_start=agy_start
    )
    if loaded is None:
        return None
    data, _, _ = loaded
    if kind in CANCEL_EVENTS:
        with suppress(OSError):
            request_path.unlink()
        return None
    if kind == "PreInvocation":
        _handle_pre_invocation(event, request_path, data, now=now)
        return None
    return _handle_stop(event, request_path, data, agy_pid=agy_pid, now=now)


def wait_and_signal(
    conversation: str,
    agy_pid: int,
    receipt: str,
    *,
    env: Mapping[str, str],
    now: Callable[[], float] = time.time,
) -> bool:
    if (
        not re.fullmatch(SESSION_PATTERN, conversation)
        or agy_pid <= 0
        or not re.fullmatch(r"[0-9a-f]{32}", receipt)
    ):
        return False
    time.sleep(EXIT_DELAY_SECONDS)
    try:
        table = processes()
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    proc = table.get(agy_pid)
    request_path = antigravity_request_dir(env) / f"{conversation}.json"
    loaded = (
        _load_matching_request(
            request_path, conversation=conversation, agy_pid=agy_pid, agy_start=proc.start
        )
        if proc is not None and Path(proc.executable).name == "agy"
        else None
    )
    if loaded is None or loaded[0].get("receipt") != receipt or now() >= loaded[1]:
        return False
    try:
        request_path.unlink()
    except OSError:
        return False
    with suppress(ProcessLookupError):
        os.kill(agy_pid, signal.SIGTERM)
    return True


def spawn_waiter(conversation: str, agy_pid: int, receipt: str, env: Mapping[str, str]) -> None:
    subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-m",
            "slimemold.antigravity_exit_hook",
            "--wait",
            conversation,
            str(agy_pid),
            receipt,
        ],
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def main(argv: Sequence[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else list(argv)
    match args:
        case ["--wait", conversation, raw_pid, receipt]:
            try:
                agy_pid = int(raw_pid)
            except ValueError:
                return
            wait_and_signal(conversation, agy_pid, receipt, env=child_environment(os.environ))
            return
        case _:
            pass
    event = read_event()
    if event is None:
        return
    try:
        table = processes()
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    env = child_environment(os.environ)
    target = handle_event(
        event,
        env=env,
        pid=os.getpid(),
        table=table,
        now=time.time(),
    )
    if target is not None:
        conversation, agy_pid, receipt = target
        spawn_waiter(conversation, agy_pid, receipt, env)


if __name__ == "__main__":
    main()
