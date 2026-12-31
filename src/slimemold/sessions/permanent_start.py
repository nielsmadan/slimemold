from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol
from uuid import uuid4

from slimemold.runtime import start_record
from slimemold.runtime.files import replace_file
from slimemold.runtime.layout import HOME_KEYS
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process, ancestors
from slimemold.runtime.start_record import (
    StartBusyError,
    StartHarness,
    StartRecord,
    StartSource,
    begin_record,
    format_utc,
    has_control_char,
    is_active,
    needs_settlement,
    parse_utc,
    starts_dir,
    transition_record,
)
from slimemold.scheduler.clock_io import START_PROMPT, Snapshot, child_environment
from slimemold.sessions.attach_start import PROMPT as ATTACH_PROMPT
from slimemold.sessions.private_terminal import PROTECTED_ENV_VARS

SCHEMA_VERSION = 1
MAX_RETRY_SECONDS = 15 * 60
DEFAULT_RETRY_SECONDS = 60
DEFAULT_TICK_INTERVAL_SECS = 300
DEFAULT_STARTUP_SECONDS = 120
DEFAULT_CALL_BUDGET_SECONDS = 30.0
WAKE_REPLY_RESERVE_SECONDS = 1.0
LOCK_WAIT_SECONDS = 5.0
BUSY_RETRY_SECONDS = 5
ACTIVE_POLL_RETRY_SECONDS = 10
UNAVAILABLE_RETRY_SECONDS = 15
POLL_SECONDS = 0.5
BELLHOP_CALL_SECONDS = 12.0
BOOTSTRAP_BYTE_LIMIT = 8000
CAUSE_BYTE_LIMIT = 512
REQUEST_ID_BYTE_LIMIT = 256
MESSAGE_BYTE_LIMIT = 1024
CLOCK_SKEW_SECONDS = 5
SANDBOX_ENV_MARKERS = ("CLAUDE_CODE_SANDBOXED", "SLIMEMOLD_SPORE_SANDBOX_ATTEMPT")
DROP_CALLER_VARS = frozenset({"TERM", "TMUX", "TMUX_PANE"})
RETRYABLE_COMPLETE_CODES = frozenset({"start_not_ready", "hls_unavailable", "already_running"})
UNIX_PATH_BYTES = 104

ReplyOutcome = Literal["started", "already_running", "deferred", "failed"]
StopResult = Literal["stopped", "gone", "unverified"]


class TransientOpenError(RuntimeError):
    def __init__(self, reason: str, message: str, *, stopped: bool = True) -> None:
        super().__init__(message)
        self.reason = reason
        self.stopped = stopped


PROMPTS: Mapping[StartSource, str] = {
    "wake": "Start requested for a waiting message. Read your instructions; a message follows.",
    "clock": START_PROMPT,
    "restart": START_PROMPT,
    "attach": ATTACH_PROMPT,
    "cycle": (
        "Fleet start after shutdown. The fleet was shut down and is being started again. "
        "Consult your standing instructions, read your memory.md and state/current.md, "
        "end your away status on Callboard if you set one, and carry on with your work in "
        "flight. No new task is assigned by this notification."
    ),
    "provider-return": (
        "Your provider is back after an outage. You were not running because it was out. Consult "
        "your standing instructions, read your memory.md and state/current.md, and read the "
        "messages that waited for you. No new task is assigned by this notification."
    ),
    "manual": "Start requested. Read your instructions. No task is assigned by this start.",
}


def safe_message(text: str, limit: int = MESSAGE_BYTE_LIMIT) -> str:
    cleaned = "".join(" " if has_control_char(ch) else ch for ch in text).strip()
    if not cleaned:
        return "failed"
    encoded = cleaned.encode("utf-8")
    if len(encoded) <= limit:
        return cleaned
    return encoded[:limit].decode("utf-8", errors="ignore").strip() or "failed"


def socket_name(harness: StartHarness, agent: str, attempt_id: str) -> str:
    prefix = "agy" if harness == "antigravity" else harness
    return f"{prefix}-{agent}-{attempt_id[:8]}.tmux"


def bootstrap_text(
    source: StartSource, *, marker: str | None = None, cycle_id: str | None = None
) -> str:
    if source == "cycle" and cycle_id is not None:
        if has_control_char(cycle_id) or not cycle_id.strip():
            raise ValueError("cycle_id must be printable non-empty text")
        base = (
            f"Fleet start after shutdown {cycle_id}. The fleet was shut down and is being started "
            "again. Consult your standing instructions, read your memory.md and state/current.md, "
            "end your away status on Callboard if you set one, and carry on with your work in "
            "flight. No new task is assigned by this notification."
        )
    else:
        base = PROMPTS[source]
    text = f"{marker} {base}" if marker else base
    if len(text.encode("utf-8")) > BOOTSTRAP_BYTE_LIMIT:
        raise ValueError("bootstrap text exceeds byte limit")
    return text


def capped_retry(until: int | None, now: int, default_seconds: int = DEFAULT_RETRY_SECONDS) -> int:
    candidate = until if until is not None and until > now else now + default_seconds
    return max(now + 1, min(now + MAX_RETRY_SECONDS, candidate))


def sandbox_request_deadline(
    now: int,
    tick_interval_secs: int = DEFAULT_TICK_INTERVAL_SECS,
    startup_seconds: int = DEFAULT_STARTUP_SECONDS,
) -> int:
    return now + 2 * max(1, tick_interval_secs) + startup_seconds


def effective_deadline(record: StartRecord, tick_interval_secs: int, now: int) -> int:
    if record.created_at > now + CLOCK_SKEW_SECONDS:
        return now
    if record.state == "requested" and record.sandboxed_request:
        return min(record.deadline, sandbox_request_deadline(record.created_at, tick_interval_secs))
    return min(record.deadline, record.created_at + DEFAULT_STARTUP_SECONDS)


def build_spawn_env(
    base_env: Mapping[str, str],
    harness: StartHarness,
    harness_home: Path,
    runtime_dir: Path,
    *,
    path: str | None = None,
) -> dict[str, str]:
    drop = PROTECTED_ENV_VARS - {
        "HOME",
        "PATH",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "BELLHOP_RUNTIME_DIR",
        "BELLHOP_HOOKLINESINKER",
    }
    env = {k: v for k, v in child_environment(base_env).items() if k not in drop}
    if path is not None:
        env["PATH"] = path
    env[HOME_KEYS[harness]] = str(harness_home)
    env["BELLHOP_RUNTIME_DIR"] = str(runtime_dir)
    return env


def default_sandbox_check(runtime_dir: Path, caller_env: Mapping[str, str] | None = None) -> bool:
    if caller_env is not None and any(caller_env.get(name) for name in SANDBOX_ENV_MARKERS):
        return True
    try:
        runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    except PermissionError:
        return True
    probe = runtime_dir / f".p-{secrets.token_hex(3)}"
    if len(os.fsencode(probe)) >= UNIX_PATH_BYTES:
        return False
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(probe))
    except PermissionError:
        return True
    except OSError:
        return False
    finally:
        sock.close()
        with suppress(OSError):
            probe.unlink(missing_ok=True)
    return False


@dataclass(frozen=True)
class Budget:
    monotonic_deadline: float
    wall_deadline: float
    clock: Callable[[], float]
    wall: Callable[[], float]

    def remaining(self) -> float:
        return max(
            0.0, min(self.monotonic_deadline - self.clock(), self.wall_deadline - self.wall())
        )

    def call_timeout(self, limit: float = BELLHOP_CALL_SECONDS) -> float:
        return min(limit, self.remaining())


@dataclass(frozen=True)
class WakeRequest:
    agent: str
    request_id: str
    deadline: int


def parse_wake_request(line: str, expected_agent: str) -> WakeRequest:
    try:
        data = json.loads(line)
    except ValueError as exc:
        raise ValueError(f"invalid wake request JSON: {exc}") from None
    if type(data) is not dict:
        raise ValueError("wake request must be a JSON object")
    if type(data.get("schema_version")) is not int or data["schema_version"] != SCHEMA_VERSION:
        raise ValueError("unsupported wake request schema_version")
    if data.get("agent") != expected_agent:
        raise ValueError("wake request agent does not match target")
    request_id = data.get("request_id")
    if (
        not isinstance(request_id, str)
        or not request_id.strip()
        or request_id != request_id.strip()
        or has_control_char(request_id)
        or len(request_id.encode("utf-8")) > REQUEST_ID_BYTE_LIMIT
    ):
        raise ValueError("invalid wake request_id")
    return WakeRequest(
        agent=expected_agent, request_id=request_id, deadline=parse_utc(data.get("deadline"))
    )


@dataclass(frozen=True)
class StartReply:
    outcome: ReplyOutcome
    attempt_id: str | None = None
    deadline: int | None = None
    session_id: str | None = None
    retry_at: int | None = None
    reason: str | None = None
    message: str | None = None

    def to_json(self, *, request_id: str | None = None, wake: bool = False) -> dict[str, object]:
        payload: dict[str, object] = {"schema_version": SCHEMA_VERSION, "outcome": self.outcome}
        if request_id is not None:
            payload["request_id"] = request_id
        if self.outcome == "started":
            payload["attempt_id"] = self.attempt_id
            payload["deadline"] = format_utc(self.deadline or 0)
        elif self.outcome == "already_running":
            payload["session_id"] = self.session_id
        elif self.outcome == "deferred":
            payload["retry_at"] = format_utc(self.retry_at or 0)
            if not wake:
                payload["reason"] = self.reason
                payload["message"] = self.message
                if self.attempt_id is not None:
                    payload["attempt_id"] = self.attempt_id
        else:
            payload["reason"] = self.reason
            payload["message"] = self.message or self.reason or "failed"
        return payload

    def exit_code(self, *, wake: bool = False) -> int:
        if wake or self.outcome in ("started", "already_running"):
            return 0
        return 75 if self.outcome == "deferred" else 1


def _started(attempt_id: str, deadline: int) -> StartReply:
    return StartReply("started", attempt_id=attempt_id, deadline=deadline)


def _running(session_id: str) -> StartReply:
    return StartReply("already_running", session_id=session_id)


def _deferred(
    retry_at: int, reason: str, message: str, *, attempt_id: str | None = None
) -> StartReply:
    return StartReply(
        "deferred", retry_at=retry_at, reason=reason, message=message, attempt_id=attempt_id
    )


def _failed(reason: str, message: str) -> StartReply:
    return StartReply("failed", reason=reason, message=message or reason)


@dataclass(frozen=True)
class PolicyHold:
    reason: str
    message: str
    retry_at: int | None = None
    permanent: bool = False


type PolicyDecision = PolicyHold | None


@dataclass(frozen=True)
class PolicyInput:
    target: StartTarget
    source: StartSource
    for_slot: str | None
    view: Snapshot | None
    now: int
    budget: Budget
    require_recipient: bool = False


@dataclass(frozen=True)
class BellhopReply:
    ok: bool
    payload: Mapping[str, object]
    error_code: str | None = None
    error_message: str = ""
    unreachable: bool = False


class BellhopClient(Protocol):
    def view(self, agent: str, timeout: float) -> Snapshot | str: ...
    def announce(
        self,
        agent: str,
        attempt_id: str,
        deadline: int,
        session_id: str | None,
        timeout: float,
    ) -> BellhopReply: ...
    def status(self, agent: str, attempt_id: str, timeout: float) -> BellhopReply: ...
    def complete(
        self, agent: str, attempt_id: str, session_id: str, timeout: float
    ) -> BellhopReply: ...
    def fail(self, agent: str, attempt_id: str, reason: str, timeout: float) -> BellhopReply: ...


@dataclass(frozen=True)
class OwnedHandle:
    server_pid: int
    server_started_at: int
    pane_pid: int
    socket: Path
    stop: Callable[[], None] | None = None


@dataclass(frozen=True)
class StartTarget:
    agent: str
    harness: StartHarness
    model: str
    effort: str
    cwd: Path
    prompt_path: Path
    launch_prefix: tuple[str, ...]
    runtime_dir: Path
    state_dir: Path
    env: Mapping[str, str]
    tick_interval_secs: int = DEFAULT_TICK_INTERVAL_SECS
    passed_env: Mapping[str, str] | None = None
    export_claude_relay: Callable[[Path, Mapping[str, str], float], Path] | None = None


@dataclass(frozen=True)
class Deps:
    bellhop: BellhopClient
    hls_sessions: Callable[[float], Mapping[str, object]]
    processes: Callable[[float], Mapping[int, Process]]
    policy: Callable[[PolicyInput], PolicyDecision]
    sandbox_check: Callable[[StartTarget, float], bool]
    open_terminal: Callable[[StartTarget, StartRecord, tuple[str, ...], Path, float], OwnedHandle]
    spawn_finisher: Callable[[StartTarget, StartRecord, OwnedHandle, float], Generation | None]
    stop_terminal: Callable[[StartTarget, StartRecord, float], StopResult]
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    new_attempt_id: Callable[[], str] = lambda: uuid4().hex
    new_session_id: Callable[[], str] = lambda: str(uuid4())
    self_pid: Callable[[], int] = os.getpid


@dataclass(frozen=True)
class _StartCtx:
    target: StartTarget
    deps: Deps
    budget: Budget

    def now(self) -> int:
        return int(self.deps.wall())


@dataclass(frozen=True)
class _StartSpec:
    source: StartSource
    wake_mode: bool
    request_id: str | None
    cause: str
    for_slot: str | None
    cycle_id: str | None
    wait: bool


def _budget(deps: Deps, wall_limit: float) -> Budget:
    return Budget(
        deps.clock() + max(0.0, wall_limit - deps.wall()),
        wall_limit,
        deps.clock,
        deps.wall,
    )


def _current_generation(deps: Deps, timeout: float) -> Generation | None:
    if timeout <= 0:
        return None
    pid = deps.self_pid()
    try:
        table = deps.processes(timeout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    proc = table.get(pid)
    return Generation(pid, int(proc.start.timestamp())) if proc is not None else None


def _attempt_dict(reply: BellhopReply) -> Mapping[str, object]:
    value = reply.payload.get("attempt")
    return value if isinstance(value, dict) else {}


def _write_bootstrap(state_dir: Path, agent: str, attempt_id: str, text: str) -> Path:
    path = starts_dir(state_dir) / agent / attempt_id / "bootstrap.txt"
    replace_file(path, text, durable=True)
    return path


def _remove_bootstrap(state_dir: Path, agent: str, attempt_id: str) -> None:
    folder = starts_dir(state_dir) / agent / attempt_id
    with suppress(OSError):
        (folder / "bootstrap.txt").unlink(missing_ok=True)
    with suppress(OSError):
        folder.rmdir()
    with suppress(OSError):
        folder.parent.rmdir()


def _save_settled(  # noqa: PLR0913
    target: StartTarget,
    record: StartRecord,
    now: int,
    *,
    state: Literal["live", "failed"],
    session_id: str | None = None,
    reason: str | None = None,
    message: str | None = None,
    sandboxed_request: bool = False,
) -> StartRecord:
    settled = transition_record(
        record,
        attempt_id=record.attempt_id,
        state=state,
        now=now,
        session_id=session_id,
        reason=reason,
        message=safe_message(message) if message is not None else None,
        clear_starter=True,
        sandboxed_request=sandboxed_request,
    )
    start_record.save(target.state_dir, settled)
    _remove_bootstrap(target.state_dir, target.agent, record.attempt_id)
    return settled


def _defer_unavailable(now: int, reason: str, message: str) -> StartReply:
    return _deferred(capped_retry(None, now, UNAVAILABLE_RETRY_SECONDS), reason, message)


def _reply_from_settled(
    settled: StartRecord | None, fallback: StartReply | None, now: int
) -> StartReply:
    if fallback is not None:
        return fallback
    if settled is not None and settled.state == "live" and settled.session_id is not None:
        return _running(settled.session_id)
    if settled is not None:
        return _failed(settled.reason or "failed", settled.message or settled.reason or "failed")
    return _defer_unavailable(now, "bellhop_unavailable", "start not settled")


def _stop_before_fail(
    ctx: _StartCtx, record: StartRecord, own_stop: Callable[[], None] | None
) -> StartReply | None:
    if own_stop is not None:
        try:
            own_stop()
        except (OSError, subprocess.SubprocessError) as exc:
            return _defer_unavailable(
                ctx.now(), "terminal_stop_unverified", str(exc) or type(exc).__name__
            )
        return None
    if record.socket is None and record.tmux_server is None:
        return None
    timeout = ctx.budget.call_timeout()
    problem: str | None = None
    if timeout <= 0:
        problem = "call deadline expired before stopping terminal"
    else:
        try:
            stopped = ctx.deps.stop_terminal(ctx.target, record, timeout)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            problem = str(exc) or type(exc).__name__
        else:
            if stopped == "unverified":
                problem = f"could not verify exit of terminal for attempt {record.attempt_id}"
    return _defer_unavailable(ctx.now(), "terminal_stop_unverified", problem) if problem else None


def _fail_in_bellhop(
    ctx: _StartCtx, record: StartRecord, reason: str, message: str, *, lock_save: bool = False
) -> tuple[StartRecord | None, StartReply] | tuple[str, str]:
    timeout = ctx.budget.call_timeout()
    if timeout <= 0:
        return None, _defer_unavailable(
            ctx.now(), "lock_busy", "call deadline expired while failing attempt"
        )
    try:
        reply = ctx.deps.bellhop.fail(ctx.target.agent, record.attempt_id, reason, timeout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return None, _defer_unavailable(
            ctx.now(), "bellhop_unavailable", str(exc) or type(exc).__name__
        )
    if reply.error_code == "attempt_settled":
        settled, status_reply = _mirror_status(
            ctx, record, lock_save=lock_save, allow_live_only=True, already_stopped=True
        )
        return settled, _reply_from_settled(settled, status_reply, ctx.now())
    if not reply.ok and reply.error_code not in ("attempt_expired", "attempt_unknown"):
        return None, _defer_unavailable(
            ctx.now(),
            "bellhop_unavailable",
            reply.error_message or "Bellhop could not fail attempt",
        )
    if reply.error_code == "attempt_expired":
        return "not_ready_timeout", reply.error_message or "not_ready_timeout"
    return reason, message


def _fail_attempt(  # noqa: PLR0913
    ctx: _StartCtx,
    record: StartRecord,
    detail: tuple[str, str],
    *,
    notify_bellhop: bool = True,
    own_stop: Callable[[], None] | None = None,
    lock_save: bool = False,
    already_stopped: bool = False,
) -> tuple[StartRecord | None, StartReply]:
    reason, message = detail
    if not already_stopped and (blocked := _stop_before_fail(ctx, record, own_stop)) is not None:
        return None, blocked
    code, msg = reason, message
    if notify_bellhop:
        checked = _fail_in_bellhop(ctx, record, reason, message, lock_save=lock_save)
        if not isinstance(checked[0], str):
            return checked
        code, msg = checked
    if lock_save:
        return _save_under_lock(ctx, record.attempt_id, state="failed", reason=code, message=msg)
    saved = _save_settled(ctx.target, record, ctx.now(), state="failed", reason=code, message=msg)
    return saved, _failed(code, msg)


def _save_under_lock(  # noqa: PLR0913
    ctx: _StartCtx,
    attempt_id: str,
    *,
    state: Literal["live", "failed"],
    session_id: str | None = None,
    reason: str | None = None,
    message: str | None = None,
) -> tuple[StartRecord | None, StartReply]:
    with start_record.start_lock(ctx.target.state_dir, ctx.target.agent, wait=LOCK_WAIT_SECONDS):
        current = start_record.load(ctx.target.state_dir, ctx.target.agent)
        if current is None or current.attempt_id != attempt_id:
            return None, _failed("superseded", f"attempt {attempt_id} is no longer current")
        saved = _save_settled(
            ctx.target,
            current,
            ctx.now(),
            state=state,
            session_id=session_id,
            reason=reason,
            message=message,
        )
    if state == "live" and session_id is not None:
        return saved, _running(session_id)
    return saved, _failed(reason or "failed", message or reason or "failed")


def _mirror_attempt_state(  # noqa: PLR0913
    ctx: _StartCtx,
    record: StartRecord,
    attempt: Mapping[str, object],
    *,
    lock_save: bool,
    allow_live_only: bool,
    already_stopped: bool = False,
) -> tuple[StartRecord | None, StartReply | None]:
    now = ctx.now()
    state = attempt.get("state")
    if state == "live" and isinstance(sid := attempt.get("session_id"), str) and sid:
        if lock_save:
            saved, reply = _save_under_lock(ctx, record.attempt_id, state="live", session_id=sid)
            return saved, reply
        return _save_settled(ctx.target, record, now, state="live", session_id=sid), None
    if allow_live_only and state != "failed":
        return None, _defer_unavailable(
            now, "bellhop_unavailable", "could not confirm settled attempt state"
        )
    expired = now >= effective_deadline(record, ctx.target.tick_interval_secs, now)
    if state == "failed":
        reason = "not_ready_timeout" if expired else "crashed"
        msg = str(attempt.get("reason") or "failed")
        saved, reply = _fail_attempt(
            ctx,
            record,
            (reason, msg),
            notify_bellhop=False,
            lock_save=lock_save,
            already_stopped=already_stopped,
        )
        return (saved, None) if saved is not None and not lock_save else (saved, reply)
    if state == "starting":
        reason = "not_ready_timeout" if expired else "crashed"
        saved, reply = _fail_attempt(
            ctx,
            record,
            (reason, f"settled previous start: {reason}"),
            notify_bellhop=True,
            lock_save=lock_save,
            already_stopped=already_stopped,
        )
        return (saved, None) if saved is not None and not lock_save else (saved, reply)
    return None, _defer_unavailable(
        now, "bellhop_unavailable", "Bellhop returned an unknown attempt state"
    )


def _mirror_status(
    ctx: _StartCtx,
    record: StartRecord,
    *,
    lock_save: bool = False,
    allow_live_only: bool = False,
    already_stopped: bool = False,
) -> tuple[StartRecord | None, StartReply | None]:
    now = ctx.now()
    timeout = ctx.budget.call_timeout()
    if timeout <= 0:
        return None, _defer_unavailable(
            now, "lock_busy", "call deadline expired while reading start status"
        )
    try:
        status = ctx.deps.bellhop.status(ctx.target.agent, record.attempt_id, timeout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return None, _defer_unavailable(now, "bellhop_unavailable", str(exc) or type(exc).__name__)
    if status.error_code == "attempt_unknown" and not allow_live_only:
        expired = now >= effective_deadline(record, ctx.target.tick_interval_secs, now)
        reason = "request_expired" if expired else "crashed"
        saved, reply = _fail_attempt(
            ctx,
            record,
            (reason, "attempt was not present in Bellhop"),
            notify_bellhop=False,
            lock_save=lock_save,
            already_stopped=already_stopped,
        )
        return (saved, None) if saved is not None and not lock_save else (saved, reply)
    if status.unreachable or not status.ok:
        return None, _defer_unavailable(
            now, "bellhop_unavailable", status.error_message or "Bellhop could not be reached"
        )
    return _mirror_attempt_state(
        ctx,
        record,
        _attempt_dict(status),
        lock_save=lock_save,
        allow_live_only=allow_live_only,
        already_stopped=already_stopped,
    )


def _active_reply(record: StartRecord, effective: int, now: int, *, wake: bool) -> StartReply:
    if wake and effective > now:
        return _started(record.attempt_id, effective)
    return _deferred(
        capped_retry(effective, now, ACTIVE_POLL_RETRY_SECONDS),
        "start_in_progress",
        f"start attempt {record.attempt_id} is running",
        attempt_id=record.attempt_id,
    )


def _settle_sandbox_record(
    target: StartTarget, existing: StartRecord, effective: int, now: int
) -> tuple[StartRecord, StartReply | None]:
    if now < effective:
        until = min(effective, now + max(1, target.tick_interval_secs))
        return existing, _deferred(
            capped_retry(until, now),
            "start_in_progress",
            f"sandboxed start request {existing.attempt_id} waits for the clock",
            attempt_id=existing.attempt_id,
        )
    saved = _save_settled(
        target,
        existing,
        now,
        state="failed",
        reason="request_expired",
        message="sandboxed request expired",
        sandboxed_request=True,
    )
    return saved, None


def settle_existing(
    target: StartTarget,
    existing: StartRecord,
    deps: Deps,
    budget: Budget,
    *,
    wake: bool,
) -> tuple[StartRecord | None, StartReply | None]:
    ctx = _StartCtx(target, deps, budget)
    now = ctx.now()
    if not is_active(existing):
        return existing, None
    effective = effective_deadline(existing, target.tick_interval_secs, now)
    if existing.state == "requested" and existing.sandboxed_request:
        return _settle_sandbox_record(target, existing, effective, now)
    if now < effective:
        table_timeout = budget.call_timeout()
        if table_timeout <= 0:
            return None, _defer_unavailable(
                now, "lock_busy", "call deadline expired before checking starter process"
            )
        try:
            table = deps.processes(table_timeout)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None, _defer_unavailable(
                now, "process_table_unavailable", "could not inspect starter process"
            )
        if not needs_settlement(existing, table, now):
            return existing, _active_reply(existing, effective, now, wake=wake)
    return _mirror_status(ctx, existing)


def _command_argv(
    ctx: _StartCtx, announced: StartRecord, bootstrap: str, bootstrap_file: Path | None
) -> tuple[str, ...]:
    target = ctx.target
    base = (*target.launch_prefix, target.model, target.effort, str(target.prompt_path))
    if target.harness == "claude":
        if announced.session_id is None:
            raise ValueError("missing Claude session_id")
        if target.export_claude_relay is None:
            raise ValueError("missing Claude MCP relay exporter")
        timeout = ctx.budget.call_timeout()
        if timeout <= 0:
            raise TimeoutError("call deadline expired before Claude MCP export")
        relay = target.export_claude_relay(
            starts_dir(target.state_dir) / f"{target.agent}.md", target.env, timeout
        )
        return (
            *base,
            "--session-id",
            announced.session_id,
            "--mcp-config",
            str(relay),
            "--",
            bootstrap,
        )
    if target.harness == "pi":
        if announced.session_id is None:
            raise ValueError("missing Pi session_id")
        return (*base, "--session-id", announced.session_id, bootstrap)
    if target.harness == "codex":
        if bootstrap_file is None:
            raise ValueError("missing Codex bootstrap prompt file")
        return (
            "bellhop",
            "codex-start",
            target.agent,
            "--attempt",
            announced.attempt_id,
            "--prompt-file",
            str(bootstrap_file),
        )
    return (*base, "--prompt-interactive", bootstrap)


def _policy_reply(hold: PolicyHold, now: int) -> StartReply:
    if hold.permanent:
        return _failed(hold.reason, hold.message or hold.reason)
    return _deferred(capped_retry(hold.retry_at, now), hold.reason, hold.message or hold.reason)


def _open_session(
    ctx: _StartCtx, existing: StartRecord | None, spec: _StartSpec
) -> tuple[StartReply, tuple[StartRecord, OwnedHandle] | None]:
    now = ctx.now()
    starter = _current_generation(ctx.deps, ctx.budget.call_timeout())
    if starter is None:
        return _defer_unavailable(
            now, "process_table_unavailable", "could not identify the starter process"
        ), None
    session_id = ctx.deps.new_session_id() if ctx.target.harness in ("claude", "pi") else None
    pre = begin_record(
        existing,
        StartRecord(
            agent=ctx.target.agent,
            attempt_id=ctx.deps.new_attempt_id(),
            state="requested",
            source=spec.source,
            harness=ctx.target.harness,
            created_at=now,
            deadline=now + DEFAULT_STARTUP_SECONDS,
            updated_at=now,
            request_id=spec.request_id,
            cause=spec.cause,
            session_id=session_id,
            starter=starter,
            for_wake=spec.wake_mode,
            sandboxed_request=False,
        ),
    )
    start_record.save(ctx.target.state_dir, pre)
    return _announce_and_launch(ctx, pre, cycle_id=spec.cycle_id, wake_mode=spec.wake_mode)


def _reject_non_starting_announce(
    ctx: _StartCtx, pre: StartRecord, attempt: Mapping[str, object]
) -> StartReply:
    if attempt.get("state") == "live" and isinstance(sid := attempt.get("session_id"), str) and sid:
        _save_settled(ctx.target, pre, ctx.now(), state="live", session_id=sid)
        return _running(sid)
    _saved, reply = _fail_attempt(
        ctx,
        pre,
        ("announce_failed", f"attempt {pre.attempt_id} was not a fresh starting reservation"),
        notify_bellhop=False,
    )
    return reply


def _announce_and_launch(
    ctx: _StartCtx, pre: StartRecord, *, cycle_id: str | None, wake_mode: bool
) -> tuple[StartReply, tuple[StartRecord, OwnedHandle] | None]:
    timeout = ctx.budget.call_timeout()
    if timeout <= 0:
        _saved, reply = _fail_attempt(
            ctx, pre, ("lock_busy", "call deadline expired"), notify_bellhop=False
        )
        return _defer_unavailable(
            ctx.now(), "lock_busy", reply.message or "call deadline expired"
        ), None
    announce = ctx.deps.bellhop.announce(
        ctx.target.agent, pre.attempt_id, pre.deadline, pre.session_id, timeout
    )
    if announce.unreachable:
        return _defer_unavailable(
            ctx.now(),
            "bellhop_unavailable",
            announce.error_message or "Bellhop unreachable during announce",
        ), None
    if not announce.ok:
        return _handle_announce_error(ctx, pre, announce, wake_mode=wake_mode), None
    attempt = _attempt_dict(announce)
    if announce.payload.get("replayed") is not False or attempt.get("state") != "starting":
        return _reject_non_starting_announce(ctx, pre, attempt), None
    marker = attempt.get("marker")
    if ctx.target.harness in ("codex", "antigravity") and (
        not isinstance(marker, str) or not marker
    ):
        _saved, reply = _fail_attempt(
            ctx, pre, ("announce_failed", "Bellhop returned no start marker")
        )
        return reply, None
    announced = transition_record(
        pre,
        attempt_id=pre.attempt_id,
        state="announced",
        now=ctx.now(),
        marker=marker if isinstance(marker, str) else None,
        sandboxed_request=False,
    )
    start_record.save(ctx.target.state_dir, announced)
    return _spawn_terminal(ctx, announced, cycle_id=cycle_id)


def _handle_announce_error(
    ctx: _StartCtx, pre: StartRecord, announce: BellhopReply, *, wake_mode: bool
) -> StartReply:
    now = ctx.now()
    code = announce.error_code or "announce_failed"
    message = announce.error_message or code
    _save_settled(
        ctx.target,
        pre,
        now,
        state="failed",
        reason="superseded"
        if code in ("already_running", "start_in_progress")
        else "announce_failed",
        message=message,
    )
    if (
        code == "already_running"
        and isinstance(sid := announce.payload.get("session_id"), str)
        and sid
    ):
        return _running(sid)
    if code == "start_in_progress":
        rival = _attempt_dict(announce)
        raw_rid = rival.get("attempt_id")
        rid: str | None = raw_rid if isinstance(raw_rid, str) and raw_rid else None
        rival_until = None
        if isinstance(raw_deadline := rival.get("deadline"), str):
            with suppress(ValueError):
                rival_until = parse_utc(raw_deadline)
        if wake_mode and rid and rival_until is not None and rival_until > now:
            return _started(rid, rival_until)
        return _deferred(
            capped_retry(rival_until, now, ACTIVE_POLL_RETRY_SECONDS),
            "start_in_progress",
            message,
            attempt_id=rid,
        )
    return _failed("announce_failed", message)


def _defer_after_fail(  # noqa: PLR0913
    ctx: _StartCtx,
    record: StartRecord,
    reason: str,
    message: str,
    *,
    own_stop: Callable[[], None] | None = None,
    already_stopped: bool = False,
) -> StartReply:
    _saved, reply = _fail_attempt(
        ctx, record, (reason, message), own_stop=own_stop, already_stopped=already_stopped
    )
    if reply.outcome in ("deferred", "already_running"):
        return reply
    return _defer_unavailable(ctx.now(), reason, reply.message or message)


def _open_and_save(
    ctx: _StartCtx,
    announced: StartRecord,
    argv: tuple[str, ...],
    sock: Path,
    timeout: float,
) -> tuple[StartReply, tuple[StartRecord, OwnedHandle] | None]:
    opening = transition_record(
        announced, attempt_id=announced.attempt_id, state="opening", now=ctx.now(), socket=str(sock)
    )
    start_record.save(ctx.target.state_dir, opening)
    try:
        handle = ctx.deps.open_terminal(ctx.target, opening, argv, sock, timeout)
    except TransientOpenError as exc:
        msg = str(exc) or exc.reason
        if not exc.stopped:
            return _defer_unavailable(ctx.now(), exc.reason, msg), None
        return _defer_after_fail(ctx, opening, exc.reason, msg, already_stopped=True), None
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _saved, reply = _fail_attempt(
            ctx, opening, ("spawn_failed", str(exc) or type(exc).__name__)
        )
        return reply, None
    opened = transition_record(
        opening,
        attempt_id=opening.attempt_id,
        state="opening",
        now=ctx.now(),
        tmux_server=Generation(handle.server_pid, handle.server_started_at),
    )
    try:
        start_record.save(ctx.target.state_dir, opened)
    except (OSError, ValueError) as exc:
        msg = str(exc) or type(exc).__name__
        return _defer_after_fail(
            ctx, opened, "storage_unavailable", msg, own_stop=handle.stop
        ), None
    return _started(opened.attempt_id, opened.deadline), (opened, handle)


def _spawn_terminal(
    ctx: _StartCtx, announced: StartRecord, *, cycle_id: str | None
) -> tuple[StartReply, tuple[StartRecord, OwnedHandle] | None]:
    try:
        prompt = bootstrap_text(announced.source, marker=announced.marker, cycle_id=cycle_id)
        bootstrap_file = (
            _write_bootstrap(ctx.target.state_dir, ctx.target.agent, announced.attempt_id, prompt)
            if ctx.target.harness == "codex"
            else None
        )
        argv = _command_argv(ctx, announced, prompt, bootstrap_file)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _saved, reply = _fail_attempt(
            ctx, announced, ("spawn_failed", str(exc) or type(exc).__name__)
        )
        return reply, None
    sock = ctx.target.runtime_dir / socket_name(
        ctx.target.harness, ctx.target.agent, announced.attempt_id
    )
    if len(os.fsencode(sock)) >= UNIX_PATH_BYTES:
        _saved, reply = _fail_attempt(
            ctx, announced, ("invalid_config", "runtime path too long for tmux socket")
        )
        return reply, None
    timeout = ctx.budget.call_timeout()
    if timeout <= 0:
        return _defer_after_fail(ctx, announced, "lock_busy", "call deadline expired"), None
    return _open_and_save(ctx, announced, argv, sock, timeout)


def _attach_finisher(
    ctx: _StartCtx, opened: StartRecord, handle: OwnedHandle, reply: StartReply
) -> StartReply:
    try:
        finisher = ctx.deps.spawn_finisher(ctx.target, opened, handle, ctx.budget.call_timeout())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _saved, failed = _fail_attempt(
            ctx,
            opened,
            ("spawn_failed", str(exc) or type(exc).__name__),
            own_stop=handle.stop,
        )
        return failed
    if finisher is None:
        return reply
    with_finisher = transition_record(
        opened,
        attempt_id=opened.attempt_id,
        state="opening",
        now=ctx.now(),
        starter=finisher,
    )
    start_record.save(ctx.target.state_dir, with_finisher)
    return reply


def _store_sandbox_request(
    ctx: _StartCtx, existing: StartRecord | None, spec: _StartSpec
) -> StartReply:
    now = ctx.now()
    attempt_id = ctx.deps.new_attempt_id()
    deadline = sandbox_request_deadline(now, ctx.target.tick_interval_secs)
    record = begin_record(
        existing,
        StartRecord(
            agent=ctx.target.agent,
            attempt_id=attempt_id,
            state="requested",
            source=spec.source,
            harness=ctx.target.harness,
            created_at=now,
            deadline=deadline,
            updated_at=now,
            request_id=spec.request_id,
            cause=spec.cause,
            for_wake=spec.wake_mode,
            sandboxed_request=True,
        ),
    )
    try:
        start_record.save(ctx.target.state_dir, record)
    except (OSError, ValueError) as exc:
        return _defer_unavailable(now, "sandbox_store_unavailable", str(exc) or type(exc).__name__)
    retry_at = capped_retry(now + max(1, ctx.target.tick_interval_secs), now)
    return _deferred(
        retry_at,
        "sandboxed_queued",
        f"sandboxed start request {attempt_id} waits for the clock",
        attempt_id=attempt_id,
    )


def _view_blocker(view: Snapshot | str, now: int) -> StartReply | None:
    if isinstance(view, str):
        return _defer_unavailable(now, "bellhop_unavailable", view)
    if view.live is not None:
        return _running(view.live)
    if view.blocked:
        return _defer_unavailable(now, "binding_unclear", view.blocked)
    return None


def _open_after_policy(
    ctx: _StartCtx, existing: StartRecord | None, spec: _StartSpec
) -> tuple[StartReply, tuple[StartRecord, OwnedHandle] | None]:
    if ctx.deps.sandbox_check(ctx.target, ctx.budget.call_timeout()):
        hold = ctx.deps.policy(
            PolicyInput(
                ctx.target,
                spec.source,
                spec.for_slot,
                None,
                ctx.now(),
                ctx.budget,
                require_recipient=True,
            )
        )
        if hold is not None:
            return _policy_reply(hold, ctx.now()), None
        return _store_sandbox_request(ctx, existing, spec), None
    view = ctx.deps.bellhop.view(ctx.target.agent, ctx.budget.call_timeout())
    if (blocked := _view_blocker(view, ctx.now())) is not None:
        return blocked, None
    assert not isinstance(view, str)  # noqa: S101
    hold = ctx.deps.policy(
        PolicyInput(ctx.target, spec.source, spec.for_slot, view, ctx.now(), ctx.budget)
    )
    if hold is not None:
        return _policy_reply(hold, ctx.now()), None
    return _open_session(ctx, existing, spec)


def _run_locked_start(
    ctx: _StartCtx, spec: _StartSpec
) -> tuple[StartReply, tuple[StartRecord, OwnedHandle] | None]:
    try:
        existing = start_record.load(ctx.target.state_dir, ctx.target.agent)
    except (OSError, ValueError, RecursionError) as exc:
        return _failed("record_unreadable", f"start record is unreadable: {exc}"), None
    if existing is not None and is_active(existing):
        existing, active_reply = settle_existing(
            ctx.target, existing, ctx.deps, ctx.budget, wake=spec.wake_mode
        )
        if active_reply is not None:
            return active_reply, None
    return _open_after_policy(ctx, existing, spec)


def start_permanent(  # noqa: PLR0913
    target: StartTarget,
    deps: Deps,
    *,
    source: StartSource = "manual",
    wake_request: WakeRequest | None = None,
    cause: str | None = None,
    for_slot: str | None = None,
    cycle_id: str | None = None,
    wait: bool = False,
) -> StartReply:
    wake_mode = wake_request is not None
    wall_limit = (
        wake_request.deadline - WAKE_REPLY_RESERVE_SECONDS
        if wake_request is not None
        else deps.wall() + DEFAULT_CALL_BUDGET_SECONDS
    )
    ctx = _StartCtx(target, deps, _budget(deps, wall_limit))
    effective_source: StartSource = "wake" if wake_mode else source
    effective_cause = cause if cause is not None else effective_source
    if (
        not effective_cause.strip()
        or has_control_char(effective_cause)
        or len(effective_cause.encode("utf-8")) > CAUSE_BYTE_LIMIT
    ):
        return _failed("invalid_request", "cause must be printable text under 512 bytes")
    spec = _StartSpec(
        source=effective_source,
        wake_mode=wake_mode,
        request_id=wake_request.request_id if wake_request is not None else None,
        cause=effective_cause,
        for_slot=for_slot,
        cycle_id=cycle_id,
        wait=wait,
    )
    if ctx.budget.remaining() <= 0:
        return _defer_unavailable(ctx.now(), "timeout", "wake request deadline has already passed")
    launched: tuple[StartRecord, OwnedHandle] | None = None
    try:
        lock_wait = min(LOCK_WAIT_SECONDS, ctx.budget.remaining())
        with start_record.start_lock(target.state_dir, target.agent, wait=lock_wait):
            reply, launched = _run_locked_start(ctx, spec)
            if launched is None:
                return reply
            if not wait:
                return _attach_finisher(ctx, launched[0], launched[1], reply)
    except StartBusyError:
        return _deferred(
            capped_retry(None, ctx.now(), BUSY_RETRY_SECONDS),
            "start_in_progress",
            f"another start holds the lock for {target.agent}",
        )
    opened, handle = launched
    return finish_attempt(target, opened.attempt_id, handle.pane_pid, handle.server_pid, deps)


def _session_in_terminal(
    hls_payload: Mapping[str, object],
    session_id: str,
    pane_pid: int,
    table: Mapping[int, Process],
) -> bool:
    sessions = hls_payload.get("sessions")
    if not isinstance(sessions, list):
        return False
    for row in sessions:
        if not isinstance(row, dict):
            continue
        session = row.get("session")
        proc = row.get("process")
        if not isinstance(session, dict) or session.get("id") != session_id:
            continue
        if not isinstance(proc, dict) or type(pid := proc.get("pid")) is not int:
            return False
        try:
            return pane_pid in ancestors(pid, table)
        except ValueError:
            return False
    return False


def _finish_ctx(target: StartTarget, deps: Deps) -> _StartCtx:
    return _StartCtx(target, deps, _budget(deps, deps.wall() + BELLHOP_CALL_SECONDS * 2))


def _check_before_stop(ctx: _StartCtx, record: StartRecord) -> StartReply | None:
    now = ctx.now()
    timeout = ctx.budget.call_timeout()
    if timeout <= 0:
        return _defer_unavailable(
            now, "lock_busy", "call deadline expired while reading start status"
        )
    try:
        status = ctx.deps.bellhop.status(ctx.target.agent, record.attempt_id, timeout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return _defer_unavailable(now, "bellhop_unavailable", str(exc) or type(exc).__name__)
    if not status.unreachable and status.error_code == "attempt_unknown":
        return None
    if status.unreachable or not status.ok:
        return _defer_unavailable(
            now, "bellhop_unavailable", status.error_message or "Bellhop could not be reached"
        )
    attempt = _attempt_dict(status)
    if attempt.get("state") == "starting":
        return None
    _settled, reply = _mirror_attempt_state(
        ctx, record, attempt, lock_save=True, allow_live_only=True
    )
    return reply or _defer_unavailable(ctx.now(), "bellhop_unavailable", "start not settled")


def _handle_complete_error(
    ctx: _StartCtx, record: StartRecord, reply: BellhopReply
) -> tuple[bool, StartReply | None]:
    if reply.unreachable or reply.error_code in RETRYABLE_COMPLETE_CODES:
        return False, None
    if reply.error_code == "attempt_settled":
        settled, status_reply = _mirror_status(ctx, record, lock_save=True, allow_live_only=True)
        if settled is not None or (
            status_reply is not None
            and status_reply.reason in ("superseded", "terminal_stop_unverified")
        ):
            return True, status_reply
        return False, None
    if reply.error_code == "attempt_expired":
        _saved, failed = _fail_attempt(
            ctx,
            record,
            ("not_ready_timeout", reply.error_message or "attempt passed its deadline"),
            notify_bellhop=False,
            lock_save=True,
        )
        return True, failed
    code = (
        "ambiguous_session"
        if reply.error_code == "start_ambiguous"
        else "wrong_session"
        if reply.error_code == "attempt_mismatch"
        else "complete_failed"
    )
    if (live := _check_before_stop(ctx, record)) is not None:
        return True, live
    _saved, outcome = _fail_attempt(
        ctx, record, (code, reply.error_message or code), notify_bellhop=True, lock_save=True
    )
    return True, outcome


def _complete_or_fail_once(
    target: StartTarget,
    record: StartRecord,
    attempt: tuple[str, int, Mapping[int, Process]],
    deps: Deps,
    remaining: float,
) -> tuple[bool, StartReply | None]:
    session_id, pane_pid, table = attempt
    call_timeout = max(0.5, min(BELLHOP_CALL_SECONDS, remaining))
    hls = deps.hls_sessions(call_timeout)
    if not _session_in_terminal(hls, session_id, pane_pid, table):
        return False, None
    reply = deps.bellhop.complete(target.agent, record.attempt_id, session_id, call_timeout)
    if reply.ok:
        _saved, live = _save_under_lock(
            _finish_ctx(target, deps), record.attempt_id, state="live", session_id=session_id
        )
        return True, live
    return _handle_complete_error(_finish_ctx(target, deps), record, reply)


def _lookup_session_id(
    target: StartTarget, record: StartRecord, deps: Deps, timeout: float
) -> tuple[str | None, StartReply | None]:
    status = deps.bellhop.status(target.agent, record.attempt_id, timeout)
    if status.unreachable or not status.ok:
        return None, None
    attempt = _attempt_dict(status)
    state = attempt.get("state")
    if state == "live" and isinstance(sid := attempt.get("session_id"), str) and sid:
        _saved, live = _save_under_lock(
            _finish_ctx(target, deps), record.attempt_id, state="live", session_id=sid
        )
        return None, live
    if state == "failed":
        msg = str(attempt.get("reason") or "attempt failed")
        _saved, failed = _fail_attempt(
            _finish_ctx(target, deps),
            record,
            ("crashed", msg),
            notify_bellhop=False,
            lock_save=True,
        )
        return None, failed
    sid = attempt.get("session_id")
    return (sid if isinstance(sid, str) and sid else None), None


def _settled_finish_reply(record: StartRecord) -> StartReply | None:
    if record.state == "live" and record.session_id is not None:
        return _running(record.session_id)
    if record.state == "failed":
        return _failed(record.reason or "failed", record.message or "failed")
    return None


def _poll_finish(
    target: StartTarget, record: StartRecord, pane_pid: int, server_pid: int, deps: Deps
) -> StartReply:
    attempt_id = record.attempt_id
    expected_session = record.session_id if record.harness in ("claude", "pi") else None
    server_gen = record.tmux_server
    deadline = effective_deadline(record, target.tick_interval_secs, int(deps.wall()))
    while deps.wall() < deadline:
        remaining = max(0.1, deadline - deps.wall())
        call_timeout = max(0.5, min(BELLHOP_CALL_SECONDS, remaining))
        try:
            table = deps.processes(call_timeout)
        except (OSError, ValueError, subprocess.SubprocessError):
            deps.sleep(min(POLL_SECONDS, remaining))
            continue
        if (server_gen is not None and not server_gen.live(table)) or (
            server_gen is None and server_pid not in table
        ):
            _saved, failed = _fail_attempt(
                _finish_ctx(target, deps),
                record,
                ("exited_before_ready", "private tmux server exited before session became ready"),
                notify_bellhop=True,
                lock_save=True,
            )
            return failed
        session_id = expected_session
        with suppress(OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            if session_id is None:
                session_id, settled_reply = _lookup_session_id(target, record, deps, call_timeout)
                if settled_reply is not None:
                    return settled_reply
            if session_id is not None:
                done, reply = _complete_or_fail_once(
                    target, record, (session_id, pane_pid, table), deps, remaining
                )
                if done and reply is not None:
                    return reply
        deps.sleep(min(POLL_SECONDS, max(0.0, deadline - deps.wall())))
    ctx = _finish_ctx(target, deps)
    if (already := _check_before_stop(ctx, record)) is not None:
        return already
    _saved, timed_out = _fail_attempt(
        ctx,
        record,
        ("not_ready_timeout", f"attempt {attempt_id} did not become ready before deadline"),
        notify_bellhop=True,
        lock_save=True,
    )
    return timed_out


def finish_attempt(
    target: StartTarget, attempt_id: str, pane_pid: int, server_pid: int, deps: Deps
) -> StartReply:
    record = start_record.load(target.state_dir, target.agent)
    if record is None or record.attempt_id != attempt_id:
        return _failed("superseded", f"attempt {attempt_id} is no longer current")
    if (already := _settled_finish_reply(record)) is not None:
        return already
    if record.state not in ("announced", "opening"):
        return _failed("invalid_state", f"attempt {attempt_id} is not ready to finish")
    return _poll_finish(target, record, pane_pid, server_pid, deps)


def _refuse_requested(ctx: _StartCtx, record: StartRecord, reason: str, message: str) -> StartReply:
    _save_settled(
        ctx.target,
        record,
        ctx.now(),
        state="failed",
        reason=reason,
        message=message,
        sandboxed_request=True,
    )
    return _failed(reason, message)


def _launch_fulfilled(ctx: _StartCtx, record: StartRecord, source: StartSource) -> StartReply:
    now = ctx.now()
    starter = _current_generation(ctx.deps, ctx.budget.call_timeout())
    if starter is None:
        return _defer_unavailable(
            now, "process_table_unavailable", "could not identify the clock process"
        )
    session_id = ctx.deps.new_session_id() if ctx.target.harness in ("claude", "pi") else None
    pre = begin_record(
        None,
        StartRecord(
            agent=ctx.target.agent,
            attempt_id=ctx.deps.new_attempt_id(),
            state="requested",
            source=source,
            harness=ctx.target.harness,
            created_at=now,
            deadline=now + DEFAULT_STARTUP_SECONDS,
            updated_at=now,
            request_id=record.request_id,
            cause="wake" if record.for_wake else "sandboxed-request",
            session_id=session_id,
            starter=starter,
            for_wake=record.for_wake,
            sandboxed_request=False,
        ),
    )
    start_record.save(ctx.target.state_dir, pre)
    reply, launched = _announce_and_launch(ctx, pre, cycle_id=None, wake_mode=record.for_wake)
    return reply if launched is None else _attach_finisher(ctx, launched[0], launched[1], reply)


def _fulfill_locked(ctx: _StartCtx, record: StartRecord) -> StartReply:
    now = ctx.now()
    if now >= effective_deadline(record, ctx.target.tick_interval_secs, now):
        return _refuse_requested(ctx, record, "request_expired", "sandboxed request expired")
    view = ctx.deps.bellhop.view(ctx.target.agent, ctx.budget.call_timeout())
    if (blocked := _view_blocker(view, now)) is not None:
        if blocked.outcome == "already_running" and blocked.session_id is not None:
            _save_settled(ctx.target, record, now, state="live", session_id=blocked.session_id)
        return blocked
    assert not isinstance(view, str)  # noqa: S101
    source: StartSource = "wake" if record.for_wake else "clock"
    hold = ctx.deps.policy(
        PolicyInput(ctx.target, source, None, view, now, ctx.budget, require_recipient=True)
    )
    if hold is not None:
        if hold.permanent:
            return _refuse_requested(ctx, record, hold.reason, hold.message or hold.reason)
        return _deferred(capped_retry(hold.retry_at, now), hold.reason, hold.message)
    return _launch_fulfilled(ctx, record, source)


def fulfill_requested(target: StartTarget, deps: Deps) -> StartReply | None:
    ctx = _StartCtx(target, deps, _budget(deps, deps.wall() + DEFAULT_CALL_BUDGET_SECONDS))
    try:
        with start_record.start_lock(target.state_dir, target.agent, wait=0.0):
            try:
                record = start_record.load(target.state_dir, target.agent)
            except (OSError, ValueError, RecursionError) as exc:
                return _failed("record_unreadable", f"start record is unreadable: {exc}")
            if record is None or record.state != "requested" or not record.sandboxed_request:
                return None
            return _fulfill_locked(ctx, record)
    except StartBusyError:
        return _deferred(
            capped_retry(None, ctx.now(), BUSY_RETRY_SECONDS),
            "start_in_progress",
            f"another start holds the lock for {target.agent}",
        )


def settle_agent(
    target: StartTarget, deps: Deps
) -> Literal["none", "settled", "active", "busy", "unreadable"]:
    budget = _budget(deps, deps.wall() + DEFAULT_CALL_BUDGET_SECONDS)
    try:
        with start_record.start_lock(target.state_dir, target.agent, wait=0.0):
            try:
                existing = start_record.load(target.state_dir, target.agent)
            except (OSError, ValueError, RecursionError):
                return "unreadable"
            if existing is None:
                return "none"
            if not is_active(existing):
                return "settled"
            updated, _reply = settle_existing(target, existing, deps, budget, wake=False)
            if updated is not None and not is_active(updated):
                return "settled"
            return "active"
    except StartBusyError:
        return "busy"


__all__ = [
    "DEFAULT_STARTUP_SECONDS",
    "DROP_CALLER_VARS",
    "MAX_RETRY_SECONDS",
    "PROTECTED_ENV_VARS",
    "SCHEMA_VERSION",
    "BellhopClient",
    "BellhopReply",
    "Budget",
    "Deps",
    "OwnedHandle",
    "PolicyDecision",
    "PolicyHold",
    "PolicyInput",
    "StartReply",
    "StartTarget",
    "StopResult",
    "WakeRequest",
    "bootstrap_text",
    "build_spawn_env",
    "capped_retry",
    "default_sandbox_check",
    "effective_deadline",
    "finish_attempt",
    "fulfill_requested",
    "parse_wake_request",
    "safe_message",
    "sandbox_request_deadline",
    "settle_agent",
    "settle_existing",
    "socket_name",
    "start_permanent",
]
