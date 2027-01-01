from __future__ import annotations

import errno
import json
import os
import secrets
import socket
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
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
CLEANUP_AND_REPLY_RESERVE_SECONDS = 5.0
MIN_OPEN_SECONDS = 5.0
BOOTSTRAP_BYTE_LIMIT = 8000
CAUSE_BYTE_LIMIT = 512
REQUEST_ID_BYTE_LIMIT = 256
MESSAGE_BYTE_LIMIT = 1024
CLOCK_SKEW_SECONDS = 5
SANDBOX_ENV_MARKERS = ("CLAUDE_CODE_SANDBOXED", "SLIMEMOLD_SPORE_SANDBOX_ATTEMPT")
DROP_CALLER_VARS = frozenset({"TERM", "TMUX", "TMUX_PANE"})
RETRYABLE_COMPLETE_CODES = frozenset({"start_not_ready", "hls_unavailable", "already_running"})
PERMANENT_BELLHOP_CODES = frozenset(
    {
        "attempt_mismatch",
        "binding_conflict",
        "caller_unknown",
        "invalid_config",
        "invalid_environment",
        "runtime_dir_unsafe",
        "start_ambiguous",
        "target_ambiguous",
        "target_not_found",
        "usage",
    }
)
UNIX_PATH_BYTES = 104

ReplyOutcome = Literal["started", "already_running", "deferred", "failed"]
StopResult = Literal["stopped", "gone", "unverified"]
TerminalState = Literal["alive", "gone", "unknown"]
BellhopState = Literal["starting", "live", "failed", "unknown_attempt", "unreachable", "unknown"]
ViewState = Literal["none", "live", "blocked", "unreachable"]
SettlementAction = Literal[
    "keep_active",
    "defer_unknown",
    "mirror_live",
    "verify_gone_and_fail",
    "stop_and_fail",
    "fail_after_bellhop_failed",
    "fail_without_stop",
]


def classify_bellhop_code(code: str | None) -> bool:
    return code in PERMANENT_BELLHOP_CODES


def classify_exception(
    exc: BaseException, *, permanent_reason: str, transient_reason: str
) -> tuple[bool, str]:
    if isinstance(exc, TransientOpenError):
        return False, exc.reason
    if isinstance(exc, (ValueError, RecursionError)):
        return True, permanent_reason
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return False, "timeout"
    return False, transient_reason


def is_complete_table(table: Mapping[int, Process], self_pid: int | None = None) -> bool:
    pid = os.getpid() if self_pid is None else self_pid
    return bool(table) and pid in table


def observe_terminal(
    record: StartRecord, table: Mapping[int, Process], self_pid: int | None = None
) -> TerminalState:
    if record.tmux_server is None:
        return "gone" if record.socket is None else "unknown"
    if not is_complete_table(table, self_pid):
        return "unknown"
    return "alive" if record.tmux_server.live(table) else "gone"


def observe_starter(
    record: StartRecord, table: Mapping[int, Process], self_pid: int | None = None
) -> TerminalState:
    if record.starter is None:
        return "gone"
    if not is_complete_table(table, self_pid):
        return "unknown"
    return "alive" if record.starter.live(table) else "gone"


def observe_bellhop(status: BellhopReply) -> BellhopState:
    if not status.unreachable and status.error_code == "attempt_unknown":
        return "unknown_attempt"
    if status.unreachable or not status.ok:
        return "unreachable"
    state = _attempt_dict(status).get("state")
    if state == "live" and isinstance(_attempt_dict(status).get("session_id"), str):
        return "live" if _attempt_dict(status).get("session_id") else "unknown"
    if state == "failed":
        return "failed"
    if state == "starting":
        return "starting"
    return "unknown"


def observe_view(view: Snapshot | str) -> ViewState:
    if isinstance(view, str):
        return "unreachable"
    if view.live is not None:
        return "live"
    if view.blocked:
        return "blocked"
    return "none"


def decide_settlement(  # noqa: PLR0911, PLR0913
    record: StartRecord,
    effective: int,
    now: int,
    *,
    terminal: TerminalState,
    starter: TerminalState,
    bellhop: BellhopState,
    view: ViewState,
) -> SettlementAction:
    if view == "live":
        return "mirror_live"
    if bellhop == "live":
        return "mirror_live"
    if bellhop in ("unreachable", "unknown"):
        return "defer_unknown"
    if record.tmux_server is None and record.socket is not None:
        return "defer_unknown"
    if now < effective:
        if record.tmux_server is not None and terminal in ("alive", "unknown"):
            return "keep_active"
        if record.tmux_server is None and starter in ("alive", "unknown"):
            return "keep_active"
    if record.tmux_server is not None:
        if terminal == "unknown":
            return "defer_unknown"
        if terminal == "gone":
            return "verify_gone_and_fail"
        if view in ("blocked", "unreachable"):
            return "defer_unknown"
        return "stop_and_fail" if now >= effective else "keep_active"
    if bellhop == "failed":
        return "fail_after_bellhop_failed"
    return "fail_without_stop"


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
    # Match the sandbox rule for private terminal sockets within the same path limit.
    probe = runtime_dir / f".p-{secrets.token_hex(5)}.tmux"
    if len(os.fsencode(probe)) >= UNIX_PATH_BYTES:
        return False
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(probe))
    except PermissionError:
        return True
    except OSError:
        return False
    else:
        with suppress(OSError):
            probe.unlink(missing_ok=True)
    finally:
        sock.close()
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

    def action_timeout(self, limit: float = BELLHOP_CALL_SECONDS, *, reserve: float = 0.0) -> float:
        return max(0.0, min(limit, self.remaining() - reserve))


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

    def to_json(
        self, *, request_id: str | None = None, wake: bool = False, now: int | None = None
    ) -> dict[str, object]:
        payload: dict[str, object] = {"schema_version": SCHEMA_VERSION, "outcome": self.outcome}
        if request_id is not None:
            payload["request_id"] = request_id
        if self.outcome == "started":
            if (
                self.session_id is None
                and now is not None
                and (self.deadline is None or self.deadline <= now)
            ):
                payload["outcome"] = "deferred"
                payload["retry_at"] = format_utc(capped_retry(None, now, ACTIVE_POLL_RETRY_SECONDS))
                if not wake:
                    payload["reason"] = "start_in_progress"
                    payload["message"] = "start deadline passed before reply"
                    if self.attempt_id is not None:
                        payload["attempt_id"] = self.attempt_id
                return payload
            payload["attempt_id"] = self.attempt_id
            payload["deadline"] = format_utc(self.deadline or 0)
            if self.session_id is not None and not wake:
                payload["session_id"] = self.session_id
        elif self.outcome == "already_running":
            payload["session_id"] = self.session_id
        elif self.outcome == "deferred":
            retry_at = (
                capped_retry(self.retry_at, now, BUSY_RETRY_SECONDS)
                if now is not None
                else (self.retry_at or 0)
            )
            payload["retry_at"] = format_utc(retry_at)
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
    open_terminal: Callable[
        [StartTarget, StartRecord, tuple[str, ...], Path, float, Callable[[Generation], None]],
        OwnedHandle,
    ]
    spawn_finisher: Callable[[StartTarget, StartRecord, OwnedHandle, float], Generation | None]
    stop_terminal: Callable[[StartTarget, StartRecord, float], StopResult]
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    new_attempt_id: Callable[[], str] = lambda: uuid4().hex
    new_session_id: Callable[[], str] = lambda: str(uuid4())
    self_pid: Callable[[], int] = os.getpid
    recheck_target: Callable[[], StartTarget | StartReply] | None = None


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
    if not record.sandboxed_request and not sandboxed_request:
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
    if record.socket is not None and record.tmux_server is None:
        return _defer_unavailable(
            ctx.now(),
            "terminal_stop_unverified",
            "cannot prove terminal ownership without recorded server generation",
        )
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


def _settle_action_reason(bellhop: BellhopState, expired: bool) -> str:
    if bellhop == "unknown_attempt":
        return "request_expired" if expired else "crashed"
    return "not_ready_timeout" if expired else "crashed"


def _observe_view(ctx: _StartCtx) -> tuple[ViewState, str | None, str, str]:
    timeout = ctx.budget.call_timeout()
    if timeout <= 0:
        return "unreachable", None, "lock_busy", "call deadline expired before checking live view"
    try:
        view = ctx.deps.bellhop.view(ctx.target.agent, timeout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return "unreachable", None, "bellhop_unavailable", str(exc) or type(exc).__name__
    state = observe_view(view)
    if isinstance(view, str):
        return state, None, "bellhop_unavailable", view
    if state == "live":
        return state, view.live, "", ""
    if state == "blocked":
        return state, None, "binding_unclear", view.blocked or "binding unclear"
    return state, None, "", ""


def _save_live_record(
    ctx: _StartCtx, record: StartRecord, session_id: str, *, lock_save: bool
) -> tuple[StartRecord | None, StartReply | None]:
    if lock_save:
        return _save_under_lock(ctx, record.attempt_id, state="live", session_id=session_id)
    return _save_settled(ctx.target, record, ctx.now(), state="live", session_id=session_id), None


def _view_guard_before_stop(
    ctx: _StartCtx, record: StartRecord, *, bellhop: BellhopState, lock_save: bool
) -> tuple[StartRecord | None, StartReply | None] | None:
    view_state, view_live, defer_reason, view_detail = _observe_view(ctx)
    now = ctx.now()
    effective = effective_deadline(record, ctx.target.tick_interval_secs, now)
    action = decide_settlement(
        record,
        effective,
        now,
        terminal="alive",
        starter="gone",
        bellhop=bellhop,
        view=view_state,
    )
    if action == "mirror_live" and view_live is not None:
        return _save_live_record(ctx, record, view_live, lock_save=lock_save)
    if action == "defer_unknown":
        return None, _defer_unavailable(
            now, defer_reason or "bellhop_unavailable", view_detail or "live view unavailable"
        )
    if action == "keep_active":
        return None, _deferred(
            capped_retry(effective, now, ACTIVE_POLL_RETRY_SECONDS),
            "start_in_progress",
            f"start attempt {record.attempt_id} has not reached its deadline",
        )
    return None


def _confirm_gone(
    ctx: _StartCtx,
    record: StartRecord,
    *,
    starter: bool = False,
) -> TerminalState:
    timeout = ctx.budget.call_timeout()
    if timeout <= 0:
        return "unknown"
    try:
        table = ctx.deps.processes(timeout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unknown"
    if starter:
        return observe_starter(record, table, ctx.deps.self_pid())
    return observe_terminal(record, table, ctx.deps.self_pid())


def _apply_settlement_action(  # noqa: PLR0913
    ctx: _StartCtx,
    record: StartRecord,
    status: BellhopReply,
    *,
    bellhop: BellhopState,
    obs_terminal: TerminalState,
    obs_starter: TerminalState,
    lock_save: bool,
    already_stopped: bool,
) -> tuple[StartRecord | None, StartReply | None]:
    now = ctx.now()
    effective = effective_deadline(record, ctx.target.tick_interval_secs, now)
    prelim = decide_settlement(
        record,
        effective,
        now,
        terminal=obs_terminal,
        starter=obs_starter,
        bellhop=bellhop,
        view="none",
    )
    view_state: ViewState = "none"
    view_live: str | None = None
    defer_reason = ""
    view_detail = ""
    if prelim == "stop_and_fail" and not already_stopped:
        view_state, view_live, defer_reason, view_detail = _observe_view(ctx)
        now = ctx.now()
        effective = effective_deadline(record, ctx.target.tick_interval_secs, now)
    action = decide_settlement(
        record,
        effective,
        now,
        terminal=obs_terminal,
        starter=obs_starter,
        bellhop=bellhop,
        view=view_state,
    )
    if action == "mirror_live":
        if view_live is not None:
            return _save_live_record(ctx, record, view_live, lock_save=lock_save)
        return _mirror_attempt_state(
            ctx,
            record,
            _attempt_dict(status),
            lock_save=lock_save,
            allow_live_only=False,
            already_stopped=already_stopped,
        )
    if action == "defer_unknown":
        reason = defer_reason or (
            "terminal_stop_unverified"
            if obs_terminal == "unknown"
            or (record.socket is not None and record.tmux_server is None)
            else "bellhop_unavailable"
        )
        return None, _defer_unavailable(
            now,
            reason,
            view_detail or "cannot settle start while ownership or process state is unknown",
        )
    if action == "keep_active":
        return record, _active_reply(record, effective, now, wake=False)
    if action == "verify_gone_and_fail" and _confirm_gone(ctx, record) != "gone":
        return None, _defer_unavailable(
            ctx.now(),
            "process_table_unavailable",
            "terminal did not confirm exited on second process check",
        )
    expired = now >= effective
    fail_reason = _settle_action_reason(bellhop, expired)
    attempt = _attempt_dict(status)
    msg = (
        str(attempt.get("reason") or "failed")
        if bellhop == "failed"
        else "attempt was not present in Bellhop"
        if bellhop == "unknown_attempt"
        else f"settled previous start: {fail_reason}"
    )
    saved, reply = _fail_attempt(
        ctx,
        record,
        (fail_reason, msg),
        notify_bellhop=(bellhop == "starting"),
        lock_save=lock_save,
        already_stopped=already_stopped or action in ("fail_without_stop", "verify_gone_and_fail"),
    )
    return (saved, None) if saved is not None and not lock_save else (saved, reply)


def _mirror_live_only(
    ctx: _StartCtx,
    record: StartRecord,
    status: BellhopReply,
    *,
    lock_save: bool,
    already_stopped: bool,
) -> tuple[StartRecord | None, StartReply | None]:
    bellhop = observe_bellhop(status)
    if bellhop not in ("live", "failed"):
        return None, _defer_unavailable(
            ctx.now(),
            "bellhop_unavailable",
            status.error_message or "could not confirm settled attempt state",
        )
    if bellhop == "failed" and not already_stopped and record.tmux_server is not None:
        guarded = _view_guard_before_stop(ctx, record, bellhop="failed", lock_save=lock_save)
        if guarded is not None:
            return guarded
    return _mirror_attempt_state(
        ctx,
        record,
        _attempt_dict(status),
        lock_save=lock_save,
        allow_live_only=True,
        already_stopped=already_stopped,
    )


def _mirror_status(  # noqa: PLR0913
    ctx: _StartCtx,
    record: StartRecord,
    *,
    lock_save: bool = False,
    allow_live_only: bool = False,
    already_stopped: bool = False,
    terminal: TerminalState | None = None,
    starter: TerminalState | None = None,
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
        return None, _defer_unavailable(
            ctx.now(), "bellhop_unavailable", str(exc) or type(exc).__name__
        )
    bellhop = observe_bellhop(status)
    if allow_live_only:
        return _mirror_live_only(
            ctx,
            record,
            status,
            lock_save=lock_save,
            already_stopped=already_stopped,
        )
    if bellhop in ("unreachable", "unknown"):
        return None, _defer_unavailable(
            ctx.now(), "bellhop_unavailable", status.error_message or "Bellhop could not be reached"
        )
    obs_terminal: TerminalState = (
        terminal
        if terminal is not None
        else ("gone" if record.tmux_server is None and record.socket is None else "unknown")
    )
    return _apply_settlement_action(
        ctx,
        record,
        status,
        bellhop=bellhop,
        obs_terminal=obs_terminal,
        obs_starter=starter if starter is not None else "unknown",
        lock_save=lock_save,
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


def _settle_with_process_check(
    ctx: _StartCtx, existing: StartRecord, effective: int, *, wake: bool
) -> tuple[StartRecord | None, StartReply | None]:
    table_timeout = ctx.budget.call_timeout()
    table: Mapping[int, Process] | None = None
    defer_reason = "process_table_unavailable"
    defer_msg = "process list is incomplete"
    if table_timeout <= 0:
        defer_reason = "lock_busy"
        defer_msg = "call deadline expired before checking process state"
    else:
        try:
            table = ctx.deps.processes(table_timeout)
        except (OSError, ValueError, subprocess.SubprocessError):
            defer_msg = "could not inspect process list"
    now = ctx.now()
    if table is None or not is_complete_table(table, ctx.deps.self_pid()):
        return None, _defer_unavailable(now, defer_reason, defer_msg)
    terminal = observe_terminal(existing, table, ctx.deps.self_pid())
    starter = observe_starter(existing, table, ctx.deps.self_pid())
    if now < effective and not needs_settlement(existing, table, now):
        return existing, _active_reply(existing, effective, now, wake=wake)
    if (
        now < effective
        and existing.tmux_server is None
        and existing.socket is None
        and starter == "gone"
    ):
        confirmed = _confirm_gone(ctx, existing, starter=True)
        now = ctx.now()
        if confirmed == "alive":
            return existing, _active_reply(existing, effective, now, wake=wake)
        if confirmed == "unknown":
            return None, _defer_unavailable(
                now,
                "process_table_unavailable",
                "starter did not confirm exited on second process check",
            )
    return _mirror_status(ctx, existing, terminal=terminal, starter=starter)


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
    if existing.state == "requested" and existing.sandboxed_request:
        saved = _save_settled(
            target,
            existing,
            now,
            state="failed",
            reason="request_expired",
            message="legacy sandboxed request settled",
            sandboxed_request=True,
        )
        return saved, None
    effective = effective_deadline(existing, target.tick_interval_secs, now)
    return _settle_with_process_check(ctx, existing, effective, wake=wake)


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
        timeout = ctx.budget.action_timeout(reserve=CLEANUP_AND_REPLY_RESERVE_SECONDS)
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
    starter = _current_generation(ctx.deps, ctx.budget.call_timeout())
    now = ctx.now()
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
    code = announce.error_code or "bellhop_unavailable"
    message = announce.error_message or code
    permanent = classify_bellhop_code(code)
    _save_settled(
        ctx.target,
        pre,
        now,
        state="failed",
        reason="announce_failed" if permanent else "superseded",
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
    if permanent:
        return _failed("announce_failed", message)
    return _defer_unavailable(now, "bellhop_unavailable", message)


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
    saved_opening: list[StartRecord] = []

    def record_server(server_gen: Generation) -> None:
        opening = transition_record(
            announced,
            attempt_id=announced.attempt_id,
            state="opening",
            now=ctx.now(),
            socket=str(sock),
            tmux_server=server_gen,
        )
        start_record.save(ctx.target.state_dir, opening)
        saved_opening.append(opening)

    try:
        handle = ctx.deps.open_terminal(ctx.target, announced, argv, sock, timeout, record_server)
    except TransientOpenError as exc:
        msg = str(exc) or exc.reason
        if not exc.stopped:
            return _defer_unavailable(ctx.now(), exc.reason, msg), None
        rec = saved_opening[0] if saved_opening else announced
        return _defer_after_fail(ctx, rec, exc.reason, msg, already_stopped=True), None
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        msg = str(exc) or type(exc).__name__
        permanent, reason = classify_exception(
            exc, permanent_reason="spawn_failed", transient_reason="spawn_unavailable"
        )
        rec = saved_opening[0] if saved_opening else announced
        if not permanent:
            return _defer_after_fail(ctx, rec, reason, msg), None
        _saved, reply = _fail_attempt(ctx, rec, (reason, msg))
        return reply, None
    if not saved_opening:
        raise RuntimeError("open_terminal did not record server generation")
    opened = saved_opening[0]
    now = ctx.now()
    if opened.deadline <= now:
        return _deferred(
            capped_retry(None, now, ACTIVE_POLL_RETRY_SECONDS),
            "start_in_progress",
            f"start attempt {opened.attempt_id} deadline passed while opening",
            attempt_id=opened.attempt_id,
        ), (opened, handle)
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
        msg = str(exc) or type(exc).__name__
        permanent, reason = classify_exception(
            exc, permanent_reason="spawn_failed", transient_reason="spawn_unavailable"
        )
        if not permanent:
            return _defer_after_fail(ctx, announced, reason, msg), None
        _saved, reply = _fail_attempt(ctx, announced, (reason, msg))
        return reply, None
    sock = ctx.target.runtime_dir / socket_name(
        ctx.target.harness, ctx.target.agent, announced.attempt_id
    )
    if len(os.fsencode(sock)) >= UNIX_PATH_BYTES:
        _saved, reply = _fail_attempt(
            ctx, announced, ("invalid_config", "runtime path too long for tmux socket")
        )
        return reply, None
    open_timeout = ctx.budget.action_timeout(reserve=CLEANUP_AND_REPLY_RESERVE_SECONDS)
    if open_timeout < MIN_OPEN_SECONDS:
        return _defer_after_fail(
            ctx,
            announced,
            "timeout",
            "insufficient call budget left to open terminal and reserve cleanup time",
        ), None
    return _open_and_save(ctx, announced, argv, sock, open_timeout)


def _attach_finisher(
    ctx: _StartCtx, opened: StartRecord, handle: OwnedHandle, reply: StartReply
) -> StartReply:
    timeout = ctx.budget.action_timeout(reserve=CLEANUP_AND_REPLY_RESERVE_SECONDS)
    if timeout <= 0:
        return _defer_after_fail(
            ctx,
            opened,
            "timeout",
            "call deadline expired before launching start finisher",
            own_stop=handle.stop,
        )
    try:
        finisher = ctx.deps.spawn_finisher(ctx.target, opened, handle, timeout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        msg = str(exc) or type(exc).__name__
        permanent, reason = classify_exception(
            exc, permanent_reason="spawn_failed", transient_reason="spawn_unavailable"
        )
        if not permanent:
            return _defer_after_fail(ctx, opened, reason, msg, own_stop=handle.stop)
        _saved, failed = _fail_attempt(ctx, opened, (reason, msg), own_stop=handle.stop)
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


def _store_sandbox_request(ctx: _StartCtx, spec: _StartSpec) -> StartReply:
    now = ctx.now()
    attempt_id = ctx.deps.new_attempt_id()
    deadline = sandbox_request_deadline(now, ctx.target.tick_interval_secs)
    record = StartRecord(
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
    )
    try:
        start_record.save_request(ctx.target.state_dir, record)
    except (OSError, ValueError) as exc:
        return _defer_unavailable(
            ctx.now(), "sandbox_store_unavailable", str(exc) or type(exc).__name__
        )
    now = ctx.now()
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
        return _store_sandbox_request(ctx, spec), None
    view = ctx.deps.bellhop.view(ctx.target.agent, ctx.budget.call_timeout())
    now = ctx.now()
    if (blocked := _view_blocker(view, now)) is not None:
        return blocked, None
    assert not isinstance(view, str)  # noqa: S101
    hold = ctx.deps.policy(
        PolicyInput(ctx.target, spec.source, spec.for_slot, view, now, ctx.budget)
    )
    if hold is not None:
        return _policy_reply(hold, ctx.now()), None
    return _open_session(ctx, existing, spec)


def _target_identity(target: StartTarget) -> tuple[object, ...]:
    return (
        target.agent,
        target.harness,
        target.model,
        target.effort,
        target.cwd,
        target.prompt_path,
        target.launch_prefix,
        target.runtime_dir,
        target.state_dir,
        dict(target.env),
        dict(target.passed_env) if target.passed_env is not None else None,
    )


def _check_target_unchanged(ctx: _StartCtx) -> StartReply | None:
    if ctx.deps.recheck_target is None:
        return None
    fresh = ctx.deps.recheck_target()
    if isinstance(fresh, StartReply):
        return fresh
    if _target_identity(fresh) != _target_identity(ctx.target):
        return _deferred(
            capped_retry(None, ctx.now(), BUSY_RETRY_SECONDS),
            "config_out_of_sync",
            "the entry changed; asked again",
        )
    return None


def _run_locked_start(
    ctx: _StartCtx, spec: _StartSpec
) -> tuple[StartReply, tuple[StartRecord, OwnedHandle] | None]:
    if (changed := _check_target_unchanged(ctx)) is not None:
        return changed, None
    try:
        existing = start_record.load(ctx.target.state_dir, ctx.target.agent)
    except (OSError, ValueError, RecursionError) as exc:
        permanent, reason = classify_exception(
            exc, permanent_reason="record_unreadable", transient_reason="storage_unavailable"
        )
        msg = f"start record is unreadable: {exc}"
        if permanent and not spec.wake_mode:
            return _failed(reason, msg), None
        retry = DEFAULT_RETRY_SECONDS if permanent else UNAVAILABLE_RETRY_SECONDS
        return _deferred(capped_retry(None, ctx.now(), retry), reason, msg), None
    if existing is not None and is_active(existing):
        existing, active_reply = settle_existing(
            ctx.target, existing, ctx.deps, ctx.budget, wake=spec.wake_mode
        )
        if active_reply is not None:
            return active_reply, None
    return _open_after_policy(ctx, existing, spec)


def _read_request_id(state_dir: Path, agent: str) -> str | None:
    with suppress(OSError, ValueError, RecursionError):
        req = start_record.load_request(state_dir, agent)
        return req.attempt_id if req is not None else None
    return None


def _remove_request_quietly(state_dir: Path, agent: str) -> None:
    with suppress(OSError, ValueError):
        start_record.remove_request(state_dir, agent)


def _retire_request_if_same(target: StartTarget, expected_attempt_id: str) -> None:
    with (
        suppress(StartBusyError, OSError, ValueError, RecursionError),
        start_record.start_lock(target.state_dir, target.agent, wait=LOCK_WAIT_SECONDS),
    ):
        current = start_record.load_request(target.state_dir, target.agent)
        if current is not None and current.attempt_id == expected_attempt_id:
            start_record.remove_request(target.state_dir, target.agent)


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
    budget_seconds: float = DEFAULT_CALL_BUDGET_SECONDS,
) -> StartReply:
    wake_mode = wake_request is not None
    span = max(0.0, min(DEFAULT_CALL_BUDGET_SECONDS, budget_seconds))
    wall_limit = (
        wake_request.deadline - WAKE_REPLY_RESERVE_SECONDS
        if wake_request is not None
        else deps.wall() + span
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
    prior_request_id: str | None = None
    launched: tuple[StartRecord, OwnedHandle] | None = None
    try:
        lock_wait = min(LOCK_WAIT_SECONDS, ctx.budget.remaining())
        with start_record.start_lock(target.state_dir, target.agent, wait=lock_wait):
            reply, launched = _run_locked_start(ctx, spec)
            if launched is None:
                if reply.outcome == "already_running":
                    _remove_request_quietly(target.state_dir, target.agent)
                return reply
            if not wait:
                final = _attach_finisher(ctx, launched[0], launched[1], reply)
                if final.outcome in ("started", "already_running"):
                    _remove_request_quietly(target.state_dir, target.agent)
                return final
            prior_request_id = _read_request_id(target.state_dir, target.agent)
    except StartBusyError:
        return _deferred(
            capped_retry(None, ctx.now(), BUSY_RETRY_SECONDS),
            "start_in_progress",
            f"another start holds the lock for {target.agent}",
        )
    opened, handle = launched
    finished = finish_attempt(target, opened.attempt_id, handle.pane_pid, handle.server_pid, deps)
    if finished.outcome in ("started", "already_running") and prior_request_id is not None:
        _retire_request_if_same(target, prior_request_id)
    return (
        StartReply(
            "started",
            attempt_id=opened.attempt_id,
            deadline=opened.deadline,
            session_id=finished.session_id,
        )
        if finished.outcome == "already_running" and finished.session_id is not None
        else finished
    )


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


def _check_before_stop(
    ctx: _StartCtx,
    record: StartRecord,
    *,
    already_stopped: bool = False,
    last_error: tuple[str, str] | None = None,
) -> StartReply | None:
    now = ctx.now()
    timeout = ctx.budget.call_timeout()
    if timeout <= 0:
        return _defer_unavailable(
            now, "lock_busy", "call deadline expired while reading start status"
        )
    try:
        status = ctx.deps.bellhop.status(ctx.target.agent, record.attempt_id, timeout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return _defer_unavailable(ctx.now(), "bellhop_unavailable", str(exc) or type(exc).__name__)
    bellhop = observe_bellhop(status)
    if bellhop in ("unreachable", "unknown"):
        return _defer_unavailable(
            ctx.now(), "bellhop_unavailable", status.error_message or "Bellhop could not be reached"
        )
    if not already_stopped and record.tmux_server is not None and bellhop != "live":
        guarded = _view_guard_before_stop(ctx, record, bellhop=bellhop, lock_save=True)
        if guarded is not None:
            return guarded[1]
    if bellhop in ("unknown_attempt", "starting"):
        return None
    reply: StartReply | None
    if bellhop == "failed" and last_error is not None and last_error[0] != "not_ready_timeout":
        _settled, reply = _fail_attempt(
            ctx,
            record,
            last_error,
            notify_bellhop=False,
            lock_save=True,
            already_stopped=already_stopped,
        )
    else:
        _settled, reply = _mirror_attempt_state(
            ctx,
            record,
            _attempt_dict(status),
            lock_save=True,
            allow_live_only=True,
            already_stopped=already_stopped,
        )
    return reply or _defer_unavailable(ctx.now(), "bellhop_unavailable", "start not settled")


def _handle_attempt_settled(ctx: _StartCtx, record: StartRecord) -> tuple[bool, StartReply | None]:
    timeout = ctx.budget.call_timeout()
    if timeout <= 0:
        return False, None
    try:
        status = ctx.deps.bellhop.status(ctx.target.agent, record.attempt_id, timeout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, None
    bellhop = observe_bellhop(status)
    if bellhop == "live" and isinstance(sid := _attempt_dict(status).get("session_id"), str):
        _saved, live = _save_live_record(ctx, record, sid, lock_save=True)
        return True, live
    if bellhop == "failed":
        return False, _failed("crashed", str(_attempt_dict(status).get("reason") or "failed"))
    return False, None


def _handle_complete_error(
    ctx: _StartCtx, record: StartRecord, reply: BellhopReply
) -> tuple[bool, StartReply | None]:
    if reply.unreachable or reply.error_code in RETRYABLE_COMPLETE_CODES:
        return False, None
    if reply.error_code == "attempt_settled":
        return _handle_attempt_settled(ctx, record)
    if reply.error_code == "attempt_expired":
        return False, _failed(
            "not_ready_timeout", reply.error_message or "attempt passed its deadline"
        )
    if not classify_bellhop_code(reply.error_code):
        return False, None
    code = (
        "ambiguous_session"
        if reply.error_code == "start_ambiguous"
        else "wrong_session"
        if reply.error_code == "attempt_mismatch"
        else "complete_failed"
    )
    return False, _failed(code, reply.error_message or code)


def _complete_or_fail_once(
    target: StartTarget,
    record: StartRecord,
    attempt: tuple[str, int, Mapping[int, Process]],
    deps: Deps,
    deadline: float,
) -> tuple[bool, StartReply | None]:
    session_id, pane_pid, table = attempt
    remaining = deadline - deps.wall()
    if remaining <= 0:
        return False, None
    hls = deps.hls_sessions(min(BELLHOP_CALL_SECONDS, remaining))
    if not _session_in_terminal(hls, session_id, pane_pid, table):
        return False, None
    remaining = deadline - deps.wall()
    if remaining <= 0:
        return False, None
    reply = deps.bellhop.complete(
        target.agent, record.attempt_id, session_id, min(BELLHOP_CALL_SECONDS, remaining)
    )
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
        return None, _failed("crashed", msg)
    sid = attempt.get("session_id")
    return (sid if isinstance(sid, str) and sid else None), None


def _settled_finish_reply(record: StartRecord) -> StartReply | None:
    if record.state == "live" and record.session_id is not None:
        return _running(record.session_id)
    if record.state == "failed":
        return _failed(record.reason or "failed", record.message or "failed")
    return None


def _poll_exited_terminal(
    target: StartTarget, record: StartRecord, deps: Deps, deadline: float
) -> StartReply | None:
    left = deadline - deps.wall()
    try:
        confirm = deps.processes(min(BELLHOP_CALL_SECONDS, left)) if left > 0 else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if observe_terminal(record, confirm, deps.self_pid()) != "gone":
        return None
    ctx = _finish_ctx(target, deps)
    if (already := _check_before_stop(ctx, record, already_stopped=True)) is not None:
        return already
    _saved, failed = _fail_attempt(
        ctx,
        record,
        ("exited_before_ready", "private tmux server exited before session became ready"),
        notify_bellhop=True,
        lock_save=True,
        already_stopped=True,
    )
    return failed


def _poll_attempt_once(  # noqa: PLR0913
    target: StartTarget,
    record: StartRecord,
    *,
    expected_session: str | None,
    pane_pid: int,
    table: Mapping[int, Process],
    deps: Deps,
    deadline: float,
) -> tuple[StartReply | None, tuple[str, str] | None]:
    session_id = expected_session
    error: tuple[str, str] | None = None
    with suppress(OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        if session_id is None and (left := deadline - deps.wall()) > 0:
            session_id, lookup_reply = _lookup_session_id(
                target, record, deps, min(BELLHOP_CALL_SECONDS, left)
            )
            if lookup_reply is not None:
                if lookup_reply.outcome == "already_running" or lookup_reply.reason == "superseded":
                    return lookup_reply, None
                error = (
                    lookup_reply.reason or "crashed",
                    lookup_reply.message or "attempt failed",
                )
        if session_id is not None and is_complete_table(table, deps.self_pid()):
            done, reply = _complete_or_fail_once(
                target, record, (session_id, pane_pid, table), deps, deadline
            )
            if reply is not None:
                if done and (reply.outcome != "failed" or reply.reason == "superseded"):
                    return reply, None
                if reply.outcome == "failed":
                    return (
                        None,
                        (reply.reason or "complete_failed", reply.message or "complete_failed"),
                    )
    return None, error


def _poll_finish(
    target: StartTarget, record: StartRecord, pane_pid: int, server_pid: int, deps: Deps
) -> StartReply:
    del server_pid
    attempt_id = record.attempt_id
    expected_session = record.session_id if record.harness in ("claude", "pi") else None
    deadline = effective_deadline(record, target.tick_interval_secs, int(deps.wall()))
    self_pid = deps.self_pid()
    last_error: tuple[str, str] | None = None
    while (remaining := deadline - deps.wall()) > 0:
        try:
            table = deps.processes(min(BELLHOP_CALL_SECONDS, remaining))
        except (OSError, ValueError, subprocess.SubprocessError):
            deps.sleep(min(POLL_SECONDS, max(0.0, deadline - deps.wall())))
            continue
        if observe_terminal(record, table, self_pid) == "gone" and record.tmux_server is not None:
            exited = _poll_exited_terminal(target, record, deps, deadline)
            if exited is not None:
                return exited
        done_reply, step_error = _poll_attempt_once(
            target,
            record,
            expected_session=expected_session,
            pane_pid=pane_pid,
            table=table,
            deps=deps,
            deadline=deadline,
        )
        if done_reply is not None:
            return done_reply
        if step_error is not None and (
            last_error is None
            or last_error[0] == "not_ready_timeout"
            or step_error[0] != "not_ready_timeout"
        ):
            last_error = step_error
        deps.sleep(min(POLL_SECONDS, max(0.0, deadline - deps.wall())))
    ctx = _finish_ctx(target, deps)
    if (already := _check_before_stop(ctx, record, last_error=last_error)) is not None:
        return already
    reason, msg = last_error or (
        "not_ready_timeout",
        f"attempt {attempt_id} did not become ready before deadline",
    )
    _saved, timed_out = _fail_attempt(
        ctx, record, (reason, msg), notify_bellhop=True, lock_save=True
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


def _expire_request(ctx: _StartCtx) -> StartReply:
    with suppress(OSError, ValueError):
        start_record.remove_request(ctx.target.state_dir, ctx.target.agent)
    return _failed("request_expired", "sandboxed request expired")


def _touch_request(state_dir: Path, record: StartRecord, now: int) -> None:
    if now > record.updated_at:
        with suppress(OSError, ValueError):
            start_record.save_request(state_dir, replace(record, updated_at=now))


def _launch_fulfilled(ctx: _StartCtx, record: StartRecord) -> StartReply:
    starter = _current_generation(ctx.deps, ctx.budget.call_timeout())
    now = ctx.now()
    if starter is None:
        _touch_request(ctx.target.state_dir, record, now)
        return _defer_unavailable(
            now, "process_table_unavailable", "could not identify the clock process"
        )
    if now >= effective_deadline(record, ctx.target.tick_interval_secs, now):
        return _expire_request(ctx)
    open_timeout = ctx.budget.action_timeout(reserve=CLEANUP_AND_REPLY_RESERVE_SECONDS)
    if open_timeout < MIN_OPEN_SECONDS:
        _touch_request(ctx.target.state_dir, record, now)
        return _defer_unavailable(
            now,
            "timeout",
            "insufficient call budget left to open terminal and reserve cleanup time",
        )
    session_id = ctx.deps.new_session_id() if ctx.target.harness in ("claude", "pi") else None
    pre = begin_record(
        None,
        StartRecord(
            agent=ctx.target.agent,
            attempt_id=ctx.deps.new_attempt_id(),
            state="requested",
            source="wake",
            harness=ctx.target.harness,
            created_at=now,
            deadline=now + DEFAULT_STARTUP_SECONDS,
            updated_at=now,
            request_id=None,
            cause="sandboxed-request",
            session_id=session_id,
            starter=starter,
            for_wake=True,
            sandboxed_request=False,
        ),
    )
    start_record.save(ctx.target.state_dir, pre)
    reply, launched = _announce_and_launch(ctx, pre, cycle_id=None, wake_mode=True)
    final = reply if launched is None else _attach_finisher(ctx, launched[0], launched[1], reply)
    if final.outcome in ("started", "already_running", "failed"):
        _remove_request_quietly(ctx.target.state_dir, ctx.target.agent)
    else:
        _touch_request(ctx.target.state_dir, record, ctx.now())
    return final


def _settle_before_fulfill(ctx: _StartCtx) -> StartReply | None:
    try:
        existing = start_record.load(ctx.target.state_dir, ctx.target.agent)
    except (OSError, ValueError, RecursionError) as exc:
        permanent, reason = classify_exception(
            exc, permanent_reason="record_unreadable", transient_reason="storage_unavailable"
        )
        msg = f"start record is unreadable: {exc}"
        return _deferred(
            capped_retry(
                None, ctx.now(), DEFAULT_RETRY_SECONDS if permanent else UNAVAILABLE_RETRY_SECONDS
            ),
            reason,
            msg,
        )
    if existing is None or not is_active(existing):
        return None
    _updated, active_reply = settle_existing(ctx.target, existing, ctx.deps, ctx.budget, wake=False)
    return active_reply


def _fulfill_after_view(
    ctx: _StartCtx, record: StartRecord, effective: int, view: Snapshot | str
) -> StartReply:
    now = ctx.now()
    if now >= effective:
        return _expire_request(ctx)
    if (blocked := _view_blocker(view, now)) is not None:
        if blocked.outcome == "already_running":
            _remove_request_quietly(ctx.target.state_dir, ctx.target.agent)
        else:
            _touch_request(ctx.target.state_dir, record, now)
        return blocked
    assert not isinstance(view, str)  # noqa: S101
    hold = ctx.deps.policy(
        PolicyInput(ctx.target, "wake", None, view, now, ctx.budget, require_recipient=True)
    )
    now = ctx.now()
    if now >= effective:
        return _expire_request(ctx)
    if hold is not None:
        if hold.permanent:
            _remove_request_quietly(ctx.target.state_dir, ctx.target.agent)
            return _failed(hold.reason, hold.message or hold.reason)
        _touch_request(ctx.target.state_dir, record, now)
        return _deferred(capped_retry(hold.retry_at, now), hold.reason, hold.message)
    return _launch_fulfilled(ctx, record)


def _fulfill_locked(ctx: _StartCtx, record: StartRecord) -> StartReply | None:
    now = ctx.now()
    effective = effective_deadline(record, ctx.target.tick_interval_secs, now)
    if now >= effective:
        return _expire_request(ctx)
    if (changed := _check_target_unchanged(ctx)) is not None:
        _touch_request(ctx.target.state_dir, record, ctx.now())
        return changed
    if (active := _settle_before_fulfill(ctx)) is not None:
        _touch_request(ctx.target.state_dir, record, ctx.now())
        return active
    with suppress(OSError, ValueError, RecursionError):
        existing = start_record.load(ctx.target.state_dir, ctx.target.agent)
        if (
            existing is not None
            and existing.state == "live"
            and existing.created_at >= record.created_at
        ):
            _remove_request_quietly(ctx.target.state_dir, ctx.target.agent)
            return None
    now = ctx.now()
    if now >= effective:
        return _expire_request(ctx)
    view_timeout = min(ctx.budget.call_timeout(), max(0.0, float(effective - now)))
    view = ctx.deps.bellhop.view(ctx.target.agent, view_timeout)
    return _fulfill_after_view(ctx, record, effective, view)


def fulfill_requested(
    target: StartTarget, deps: Deps, *, budget_seconds: float = DEFAULT_CALL_BUDGET_SECONDS
) -> StartReply | None:
    span = max(0.0, min(DEFAULT_CALL_BUDGET_SECONDS, budget_seconds))
    ctx = _StartCtx(target, deps, _budget(deps, deps.wall() + span))
    try:
        with start_record.start_lock(target.state_dir, target.agent, wait=0.0):
            try:
                record = start_record.load_request(target.state_dir, target.agent)
            except (OSError, ValueError, RecursionError) as exc:
                removable = isinstance(exc, (ValueError, RecursionError)) or (
                    isinstance(exc, OSError) and exc.errno == errno.ELOOP
                )
                if (
                    removable
                    and not start_record.starts_dir(target.state_dir).is_symlink()
                    and not start_record.requests_dir(target.state_dir).is_symlink()
                ):
                    with suppress(OSError, ValueError):
                        start_record.remove_request(target.state_dir, target.agent)
                return _deferred(
                    capped_retry(None, ctx.now(), DEFAULT_RETRY_SECONDS),
                    "request_unreadable",
                    f"start request is unreadable: {exc}",
                )
            if record is None:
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
    "ACTIVE_POLL_RETRY_SECONDS",
    "CLEANUP_AND_REPLY_RESERVE_SECONDS",
    "DEFAULT_CALL_BUDGET_SECONDS",
    "DEFAULT_STARTUP_SECONDS",
    "DROP_CALLER_VARS",
    "MAX_RETRY_SECONDS",
    "PERMANENT_BELLHOP_CODES",
    "PROTECTED_ENV_VARS",
    "SCHEMA_VERSION",
    "WAKE_REPLY_RESERVE_SECONDS",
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
    "classify_bellhop_code",
    "classify_exception",
    "decide_settlement",
    "default_sandbox_check",
    "effective_deadline",
    "finish_attempt",
    "fulfill_requested",
    "is_complete_table",
    "observe_bellhop",
    "observe_starter",
    "observe_terminal",
    "observe_view",
    "parse_wake_request",
    "safe_message",
    "sandbox_request_deadline",
    "settle_agent",
    "settle_existing",
    "socket_name",
    "start_permanent",
]
