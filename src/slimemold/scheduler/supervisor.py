import contextlib
import os
import re
import selectors
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Literal

from slimemold.runtime import events, process_group
from slimemold.runtime.log_rotate import DEFAULT_BACKUPS, DEFAULT_MAX_BYTES, RotatingLog
from slimemold.runtime.self_exit import processes
from slimemold.scheduler.supervisor_state import (
    EXIT_DESCRIPTORS_CLOSED,
    RECENT_FAILURES_MAX,
    RECENT_FAILURES_WINDOW_SECS,
    SCHEMA_VERSION,
    ActiveChild,
    JobFailure,
    JobSnapshot,
    StartupError,
    SupervisorBusyError,
    SupervisorLock,
    SupervisorState,
    acquire_lane_lock,
    is_lane_locked,
    load_state,
    save_state,
    write_startup_error_locked,
)

SUPERVISOR_LOG = "tick.log"
_READ_CHUNK_BYTES = 16384
_MAX_READS_PER_TURN = 16
_MAX_EXIT_DRAIN_READS = 64
_MAX_LINE_BUFFER_BYTES = 65536
_MAX_STATUS_BYTES = 4096
_WAKEUP_DRAIN_BYTES = 64
_WAKEUP_SENTINEL = object()
_LANE_HELD = object()
_SECRET_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class StepSpec:
    name: str
    argv: tuple[str, ...]
    env: Mapping[str, str]
    timeout_secs: float
    log_name: str
    capture_output: bool = True
    when_exists: Path | None = None
    preserve_on_drain: bool = False
    use_injector_fds: bool = False
    secret_env_builder: (
        Callable[["StepSpec", int | None, int | None], tuple[tuple[str, ...], Mapping[str, str]]]
        | None
    ) = None


@dataclass(frozen=True)
class TimedLaneSpec:
    name: str
    interval_secs: float
    steps: tuple[StepSpec, ...]
    primary_step: str | None = None
    run_on_start: bool = True
    wait_for_lane: str | None = None
    wait_for_lane_limit_secs: float = 300.0
    trigger_on_pause_change: bool = False
    skip_while_paused: bool = False
    due_in: Callable[[], float] | None = None


@dataclass(frozen=True)
class AlwaysOnLaneSpec:
    name: str
    step: StepSpec
    backoff_initial: float = 1.0
    backoff_max: float = 30.0
    stable_secs: float = 30.0


@dataclass(frozen=True)
class SupervisorTiming:
    poll_secs: float = 1.0
    term_grace_secs: float = 5.0
    shutdown_grace_secs: float = 10.0
    drain_limit_secs: float = 300.0
    conflict_poll_secs: float = 60.0


@dataclass(frozen=True)
class ConfigCheckResult:
    status: Literal["unchanged", "reload", "plist_only", "error"]
    detail: str | None = None
    plist_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class SupervisorSpec:
    state_dir: Path
    log_dir: Path
    entrypoint: Path | None
    timed_lanes: tuple[TimedLaneSpec, ...]
    always_on_lanes: tuple[AlwaysOnLaneSpec, ...]
    pause_marker: Path | None = None
    config_path: Path | None = None
    config_check: Callable[[], ConfigCheckResult] | None = None
    log_max_bytes: int = DEFAULT_MAX_BYTES
    log_backups: int = DEFAULT_BACKUPS
    timing: SupervisorTiming = SupervisorTiming()
    conflict_check: Callable[[], str | None] | None = None
    runtime_conflict_check: Callable[[], str | None] | None = None
    paused_check: Callable[[], bool] | None = None


@dataclass
class _RunningChild:
    lane_name: str
    lane_kind: Literal["timed", "always_on"]
    step: StepSpec
    proc: subprocess.Popen[bytes]
    pid: int
    pgid: int
    started_at: int
    started_mono: float
    deadline_mono: float | None
    process_start: int | None
    pipe_fd: int | None
    owns_pipe_fd: bool = False
    status_fd: int | None = None
    has_status_pipe: bool = False
    line_buffer: bytearray = field(default_factory=bytearray)
    status_buffer: bytearray = field(default_factory=bytearray)
    state: Literal["running", "stopping_term", "stopping_kill"] = "running"
    cancel_reason: str | None = None
    kill_at_mono: float | None = None


@dataclass
class _TimedLaneState:
    spec: TimedLaneSpec
    next_due: float
    active: _RunningChild | None = None
    step_index: int = 0
    run_started_mono: float = 0.0
    run_started_at: int | None = None
    run_primary_exit: int | None = None
    run_primary_status: str | None = None
    run_primary_finished_at: int | None = None
    run_primary_duration_secs: float | None = None
    wait_started_at: float | None = None
    rerun_requested: bool = False


@dataclass
class _AlwaysOnLaneState:
    spec: AlwaysOnLaneSpec
    next_start: float
    backoff: float
    active: _RunningChild | None = None
    restarts: int = 0
    skipped_logged: bool = False


@dataclass(frozen=True)
class _PipeWatch:
    kind: Literal["log", "status"]
    child: _RunningChild


@dataclass(frozen=True)
class _StepOutcome:
    started_at: int | None
    finished_at: int
    exit_code: int | None
    status: str
    duration_secs: float | None = None
    restarts: int | None = None


def _prune_recent_failures(failures: Sequence[JobFailure], now: int) -> list[JobFailure]:
    cutoff = now - RECENT_FAILURES_WINDOW_SECS
    kept = [item for item in failures if item.finished_at >= cutoff]
    return kept[-RECENT_FAILURES_MAX:]


def _stat_pause_marker(path: Path | None) -> tuple[object, ...] | None:
    if path is None:
        return None
    try:
        st = os.lstat(path)
    except OSError:
        return (False,)
    return (True, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def _stat_dir_entry(directory: Path) -> tuple[object, ...]:
    try:
        pst = os.lstat(directory)
    except OSError:
        return (str(directory), False)
    target: str | None = None
    if os.path.islink(directory):
        with contextlib.suppress(OSError):
            target = os.readlink(directory)
    return (
        str(directory),
        True,
        pst.st_dev,
        pst.st_ino,
        pst.st_uid,
        pst.st_gid,
        pst.st_mode,
        pst.st_ctime_ns,
        target,
    )


def _stat_config_chain(path: Path | None) -> tuple[tuple[object, ...], ...] | None:
    if path is None:
        return None
    entries: list[tuple[object, ...]] = []
    try:
        st = os.lstat(path)
        entries.append(
            (
                True,
                st.st_dev,
                st.st_ino,
                st.st_mtime_ns,
                st.st_ctime_ns,
                st.st_size,
                st.st_uid,
                st.st_gid,
                st.st_mode,
                st.st_nlink,
            )
        )
    except OSError:
        entries.append((False,))
    seen_dirs: set[Path] = set()
    dir_chain: list[Path] = list(path.parents)
    resolved_parent = path.parent.resolve(strict=False)
    dir_chain.append(resolved_parent)
    dir_chain.extend(resolved_parent.parents)
    for directory in dir_chain:
        if directory in seen_dirs:
            continue
        seen_dirs.add(directory)
        entries.append(_stat_dir_entry(directory))
    return tuple(entries)


_UTF8_CONT_MASK = 0xC0
_UTF8_CONT_TAG = 0x80
_UTF8_ASCII_MASK = 0x80
_UTF8_LEAD_PREFIXES = (
    (0xE0, 0xC0, 2),
    (0xF0, 0xE0, 3),
    (0xF8, 0xF0, 4),
)
_UTF8_MAX_BYTES = 4


def _utf8_safe_prefix_len(buf: bytearray) -> int:
    length = len(buf)
    start = max(0, length - _UTF8_MAX_BYTES)
    for idx in range(length - 1, start - 1, -1):
        byte = buf[idx]
        if (byte & _UTF8_CONT_MASK) == _UTF8_CONT_TAG:
            continue
        if (byte & _UTF8_ASCII_MASK) == 0:
            return length
        for mask, tag, seq_len in _UTF8_LEAD_PREFIXES:
            if (byte & mask) == tag:
                return idx if length - idx < seq_len else length
        return length
    return length


def _exit_status(cancel_reason: str | None, returncode: int) -> str:
    if cancel_reason == "timeout":
        return "timeout"
    if cancel_reason is not None:
        return "cancelled"
    return "ok" if returncode == 0 else "failed"


def _validate_timing(timing: SupervisorTiming) -> None:
    if timing.poll_secs <= 0:
        raise ValueError("timing.poll_secs must be > 0")
    if timing.term_grace_secs < 0:
        raise ValueError("timing.term_grace_secs must be >= 0")
    if timing.shutdown_grace_secs < 0:
        raise ValueError("timing.shutdown_grace_secs must be >= 0")
    if timing.drain_limit_secs < 0:
        raise ValueError("timing.drain_limit_secs must be >= 0")
    if timing.conflict_poll_secs <= 0:
        raise ValueError("timing.conflict_poll_secs must be > 0")


def _register_step(step: StepSpec, owner: str, step_owners: dict[str, str]) -> None:
    if step.timeout_secs < 0:
        raise ValueError(f"step {step.name!r}: timeout_secs must be >= 0")
    if step.name in step_owners:
        raise ValueError(f"duplicate step name: {step.name}")
    step_owners[step.name] = owner


def _validate_spec(spec: SupervisorSpec) -> None:
    _validate_timing(spec.timing)
    lane_names: set[str] = set()
    step_owners: dict[str, str] = {}
    for timed in spec.timed_lanes:
        if timed.name in lane_names:
            raise ValueError(f"duplicate lane name: {timed.name}")
        if timed.interval_secs <= 0:
            raise ValueError(f"timed lane {timed.name!r}: interval_secs must be > 0")
        if timed.wait_for_lane_limit_secs < 0:
            raise ValueError(f"timed lane {timed.name!r}: wait_for_lane_limit_secs must be >= 0")
        lane_names.add(timed.name)
        for step in timed.steps:
            _register_step(step, timed.name, step_owners)
    for always in spec.always_on_lanes:
        if always.name in lane_names:
            raise ValueError(f"duplicate lane name: {always.name}")
        if always.backoff_initial <= 0:
            raise ValueError(f"always-on lane {always.name!r}: backoff_initial must be > 0")
        if always.backoff_max < always.backoff_initial:
            raise ValueError(
                f"always-on lane {always.name!r}: backoff_max must be >= backoff_initial"
            )
        if always.stable_secs < 0:
            raise ValueError(f"always-on lane {always.name!r}: stable_secs must be >= 0")
        lane_names.add(always.name)
        _register_step(always.step, always.name, step_owners)
    for step_name, owner in step_owners.items():
        if step_name in lane_names and owner != step_name:
            raise ValueError(f"step name {step_name!r} conflicts with lane name")


class _Supervisor:
    def __init__(
        self,
        spec: SupervisorSpec,
        *,
        read_processes: process_group.ProcessReader = processes,
        initial_recent_failures: Sequence[JobFailure] = (),
    ) -> None:
        self._spec = spec
        self._read_processes = read_processes
        self._logs: dict[str, RotatingLog] = {}
        self._reported_io_errors: set[str] = set()
        self._selector = selectors.DefaultSelector()
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self._selector.register(self._wake_r, selectors.EVENT_READ, _WAKEUP_SENTINEL)

        now_mono = time.monotonic()
        self._started_at = int(time.time())
        self._recent_failures = _prune_recent_failures(initial_recent_failures, self._started_at)
        self._timed = [
            _TimedLaneState(
                spec=lane,
                next_due=now_mono if lane.run_on_start else now_mono + lane.interval_secs,
            )
            for lane in spec.timed_lanes
        ]
        self._timed_by_name = {lane.spec.name: lane for lane in self._timed}
        self._always_on = [
            _AlwaysOnLaneState(
                spec=lane,
                next_start=now_mono,
                backoff=lane.backoff_initial,
            )
            for lane in spec.always_on_lanes
        ]
        self._jobs: dict[str, JobSnapshot] = self._initial_jobs()
        self._held_lanes: set[str] = set()
        self._installed_entrypoint = (
            process_group.executable_identity(spec.entrypoint)
            if spec.entrypoint is not None
            else None
        )
        self._pause_snapshot = _stat_pause_marker(spec.pause_marker)
        self._config_snapshot: tuple[tuple[object, ...], ...] | None = None
        self._config_error: StartupError | None = None
        self._conflict_error: StartupError | None = None
        self._conflict_lock = threading.Lock()
        self._wake_closed = False
        self._pending_conflict: tuple[bool, str | None] = (False, None)
        self._stop_conflict = threading.Event()
        self._conflict_thread: threading.Thread | None = None
        self._last_plist_notice: tuple[str, ...] | None = None
        self._drain_reason: str | None = None
        self._drain_deadline: float | None = None
        self._shutdown_deadline: float | None = None
        self._shutdown_forced = False
        self._received_signal: int | None = None
        self._state_dirty = False

    def _initial_jobs(self) -> dict[str, JobSnapshot]:
        jobs: dict[str, JobSnapshot] = {}
        for timed in self._spec.timed_lanes:
            jobs.setdefault(timed.name, JobSnapshot(running=False))
            for step in timed.steps:
                jobs.setdefault(step.name, JobSnapshot(running=False))
        for always in self._spec.always_on_lanes:
            jobs.setdefault(always.name, JobSnapshot(running=False))
            jobs.setdefault(always.step.name, JobSnapshot(running=False))
        return jobs

    def _log_for(self, log_name: str) -> RotatingLog:
        log = self._logs.get(log_name)
        if log is None:
            log = RotatingLog(
                self._spec.log_dir / log_name,
                max_bytes=self._spec.log_max_bytes,
                backups=self._spec.log_backups,
            )
            self._logs[log_name] = log
        return log

    def _report_io_error(self, key: str, exc: Exception) -> None:
        if key in self._reported_io_errors:
            return
        self._reported_io_errors.add(key)
        print(f"slimemold clock: {key} write failed: {exc}", file=sys.stderr)

    def _write_log_bytes(self, log_name: str, data: bytes) -> None:
        key = f"log:{log_name}"
        try:
            self._log_for(log_name).write(data)
        except (OSError, ValueError) as exc:
            self._report_io_error(key, exc)
        else:
            self._reported_io_errors.discard(key)

    def _write_log_line(self, log_name: str, line: str) -> None:
        key = f"log:{log_name}"
        try:
            self._log_for(log_name).write_line(line)
        except (OSError, ValueError) as exc:
            self._report_io_error(key, exc)
        else:
            self._reported_io_errors.discard(key)

    def _emit_event(
        self,
        event: Mapping[str, object],
        *,
        log_name: str = SUPERVISOR_LOG,
        also_supervisor_log: bool = False,
    ) -> None:
        rendered = events.render(event, time.time())
        self._write_log_line(log_name, rendered)
        if also_supervisor_log and log_name != SUPERVISOR_LOG:
            self._write_log_line(SUPERVISOR_LOG, rendered)

    def _all_active_children(self) -> list[_RunningChild]:
        children = [lane.active for lane in self._always_on if lane.active is not None]
        children.extend(lane.active for lane in self._timed if lane.active is not None)
        return children

    def _persist_state(self) -> None:
        now = int(time.time())
        self._recent_failures = _prune_recent_failures(self._recent_failures, now)
        active = tuple(
            ActiveChild(
                job=child.lane_name,
                step=child.step.name,
                pid=child.pid,
                pgid=child.pgid,
                started_at=child.started_at,
                process_start=child.process_start,
            )
            for child in self._all_active_children()
        )
        state = SupervisorState(
            schema_version=SCHEMA_VERSION,
            pid=os.getpid(),
            started_at=self._started_at,
            updated_at=now,
            active=active,
            jobs=dict(self._jobs),
            config_error=self._config_error,
            conflict_error=self._conflict_error,
            held_lanes=tuple(sorted(self._held_lanes)),
            recent_failures=tuple(self._recent_failures),
        )
        save_state(self._spec.state_dir, state)
        self._state_dirty = False

    def _persist_state_safe(self) -> None:
        try:
            self._persist_state()
        except (OSError, ValueError) as exc:
            self._report_io_error("state", exc)
        else:
            self._reported_io_errors.discard("state")

    def _close_child_pipe(self, child: _RunningChild) -> None:
        try:
            if child.line_buffer:
                data = bytes(child.line_buffer)
                if not data.endswith(b"\n"):
                    data += b"\n"
                child.line_buffer.clear()
                self._write_log_bytes(child.step.log_name, data)
        finally:
            if child.pipe_fd is not None:
                fd = child.pipe_fd
                child.pipe_fd = None
                with contextlib.suppress(KeyError, ValueError):
                    self._selector.unregister(fd)
                if child.owns_pipe_fd:
                    with contextlib.suppress(OSError):
                        os.close(fd)
            if child.proc.stdout is not None:
                with contextlib.suppress(OSError):
                    child.proc.stdout.close()

    def _close_status_pipe(self, child: _RunningChild) -> None:
        if child.status_fd is not None:
            fd = child.status_fd
            child.status_fd = None
            with contextlib.suppress(KeyError, ValueError):
                self._selector.unregister(fd)
            with contextlib.suppress(OSError):
                os.close(fd)

    def _drain_status_pipe(self, child: _RunningChild, *, max_reads: int) -> None:
        if child.status_fd is None:
            return
        for _ in range(max_reads):
            try:
                chunk = os.read(child.status_fd, _MAX_STATUS_BYTES)
            except BlockingIOError:
                break
            except OSError:
                self._close_status_pipe(child)
                return
            if not chunk:
                self._close_status_pipe(child)
                return
            remaining = _MAX_STATUS_BYTES - len(child.status_buffer)
            if remaining > 0:
                child.status_buffer.extend(chunk[:remaining])

    def _finalize_child_output(self, child: _RunningChild, returncode: int) -> bool:
        self._drain_child_pipe(child, max_reads=_MAX_EXIT_DRAIN_READS)
        self._close_child_pipe(child)
        self._drain_status_pipe(child, max_reads=_MAX_EXIT_DRAIN_READS)
        self._close_status_pipe(child)
        if not child.has_status_pipe:
            return True
        raw = child.status_buffer.decode("ascii", errors="ignore")
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if lines == ["OK"]:
            return True
        last = lines[-1] if lines else ""
        if last.startswith("MISSING:"):
            names = [
                name
                for name in last.removeprefix("MISSING:").split(",")
                if _SECRET_NAME_PATTERN.fullmatch(name) is not None
            ]
            self._emit_event(
                {
                    "event": "job-missing-secrets",
                    "job": child.lane_name,
                    "step": child.step.name,
                    "missing": names,
                    "exit": returncode,
                },
                log_name=child.step.log_name,
            )
            return False
        if last == "EXEC_ERROR":
            self._emit_event(
                {
                    "event": "job-exec-failed",
                    "job": child.lane_name,
                    "step": child.step.name,
                    "exit": returncode,
                },
                log_name=child.step.log_name,
            )
            return False
        event: dict[str, object] = {
            "event": "job-injector-failed",
            "job": child.lane_name,
            "step": child.step.name,
            "exit": returncode,
        }
        if not lines and returncode == EXIT_DESCRIPTORS_CLOSED:
            event["reason"] = "descriptors-closed"
        self._emit_event(event, log_name=child.step.log_name)
        return False

    def _flush_complete_lines(self, child: _RunningChild) -> None:
        buf = child.line_buffer
        last_nl = buf.rfind(b"\n")
        if last_nl >= 0:
            self._write_log_bytes(child.step.log_name, bytes(buf[: last_nl + 1]))
            del buf[: last_nl + 1]
        if len(buf) >= _MAX_LINE_BUFFER_BYTES:
            split_len = _utf8_safe_prefix_len(buf)
            chunk = bytes(buf[:split_len]) + b"\n"
            del buf[:split_len]
            self._write_log_bytes(child.step.log_name, chunk)

    def _drain_child_pipe(self, child: _RunningChild, *, max_reads: int) -> None:
        if child.pipe_fd is None:
            return
        for _ in range(max_reads):
            try:
                chunk = os.read(child.pipe_fd, _READ_CHUNK_BYTES)
            except BlockingIOError:
                break
            except OSError:
                self._close_child_pipe(child)
                return
            if not chunk:
                self._close_child_pipe(child)
                return
            child.line_buffer.extend(chunk)
            self._flush_complete_lines(child)

    def _drain_wakeup_pipe(self) -> None:
        while True:
            try:
                data = os.read(self._wake_r, _WAKEUP_DRAIN_BYTES)
            except BlockingIOError:
                return
            except OSError:
                return
            if not data:
                return

    def _mark_lane_held(self, lane_name: str) -> None:
        if lane_name not in self._held_lanes:
            self._held_lanes.add(lane_name)
            self._state_dirty = True
            self._emit_event({"event": "supervisor-lane-busy", "job": lane_name})

    def _clear_lane_held(self, lane_name: str, mono: float | None = None) -> None:
        if lane_name not in self._held_lanes:
            return
        self._held_lanes.discard(lane_name)
        self._state_dirty = True
        self._emit_event({"event": "supervisor-lane-cleared", "job": lane_name})
        if mono is not None:
            if lane_name in self._timed_by_name:
                self._timed_by_name[lane_name].next_due = mono
            for always in self._always_on:
                if always.spec.name == lane_name:
                    always.next_start = mono

    def _refresh_held_lanes(self, mono: float) -> None:
        for lane_name in list(self._held_lanes):
            try:
                locked = is_lane_locked(self._spec.state_dir, lane_name)
            except (OSError, ValueError):
                continue
            if not locked:
                self._clear_lane_held(lane_name, mono)

    def _open_step_popen(
        self,
        step: StepSpec,
        lock_fd: int,
    ) -> tuple[subprocess.Popen[bytes], int | None, int | None]:
        log_r: int | None = None
        log_w: int | None = None
        status_r: int | None = None
        status_w: int | None = None
        try:
            if step.use_injector_fds:
                status_r, status_w = os.pipe()
                if step.capture_output:
                    log_r, log_w = os.pipe()
                if step.secret_env_builder is None:
                    raise ValueError("use_injector_fds requires secret_env_builder")
                argv, env = step.secret_env_builder(step, log_w, status_w)
                stdout_target = subprocess.DEVNULL
                stderr_target = subprocess.DEVNULL
                pass_fds = tuple(fd for fd in (lock_fd, log_w, status_w) if fd is not None)
            else:
                argv, env = (
                    step.secret_env_builder(step, None, None)
                    if step.secret_env_builder is not None
                    else (step.argv, step.env)
                )
                stdout_target = subprocess.PIPE if step.capture_output else subprocess.DEVNULL
                stderr_target = subprocess.STDOUT if step.capture_output else subprocess.DEVNULL
                pass_fds = (lock_fd,)
            proc = subprocess.Popen(
                list(argv),
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=stdout_target,
                stderr=stderr_target,
                start_new_session=True,
                umask=0o077,
                close_fds=True,
                pass_fds=pass_fds,
            )
            return proc, log_r, status_r
        except BaseException:
            for fd in (log_r, status_r):
                if fd is not None:
                    with contextlib.suppress(OSError):
                        os.close(fd)
            raise
        finally:
            for fd in (log_w, status_w):
                if fd is not None:
                    with contextlib.suppress(OSError):
                        os.close(fd)

    def _register_spawned_child(
        self,
        lane_name: str,
        lane_kind: Literal["timed", "always_on"],
        step: StepSpec,
        mono: float,
        spawned: tuple[subprocess.Popen[bytes], int | None, int | None],
    ) -> _RunningChild:
        proc, log_r, status_r = spawned
        pipe_fd: int | None = None
        owns_pipe_fd = False
        if log_r is not None:
            pipe_fd = log_r
            owns_pipe_fd = True
            os.set_blocking(pipe_fd, False)
        elif step.capture_output:
            if proc.stdout is None:
                raise RuntimeError("subprocess stdout pipe missing")
            pipe_fd = proc.stdout.fileno()
            os.set_blocking(pipe_fd, False)
        if status_r is not None:
            os.set_blocking(status_r, False)
        table = process_group.process_table(read_processes=self._read_processes)
        entry = table.get(proc.pid) if table is not None else None
        process_start = int(entry.start.timestamp()) if entry is not None else None
        deadline = mono + step.timeout_secs if step.timeout_secs > 0 else None
        child = _RunningChild(
            lane_name=lane_name,
            lane_kind=lane_kind,
            step=step,
            proc=proc,
            pid=proc.pid,
            pgid=proc.pid,
            started_at=int(time.time()),
            started_mono=mono,
            deadline_mono=deadline,
            process_start=process_start,
            pipe_fd=pipe_fd,
            owns_pipe_fd=owns_pipe_fd,
            status_fd=status_r,
            has_status_pipe=status_r is not None,
        )
        if pipe_fd is not None:
            self._selector.register(pipe_fd, selectors.EVENT_READ, _PipeWatch("log", child))
        if status_r is not None:
            self._selector.register(status_r, selectors.EVENT_READ, _PipeWatch("status", child))
        return child

    def _abort_spawned_child(
        self, spawned: tuple[subprocess.Popen[bytes], int | None, int | None]
    ) -> None:
        proc, log_r, status_r = spawned
        if process_group.signal_unreaped_group(proc.pid, signal.SIGKILL):
            with contextlib.suppress(subprocess.TimeoutExpired, ChildProcessError):
                proc.wait(timeout=1.0)
        for fd in (log_r, status_r):
            if fd is not None:
                with contextlib.suppress(KeyError, ValueError):
                    self._selector.unregister(fd)
                with contextlib.suppress(OSError):
                    os.close(fd)
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()

    def _spawn_step(
        self,
        lane_name: str,
        lane_kind: Literal["timed", "always_on"],
        step: StepSpec,
        mono: float,
    ) -> _RunningChild | object | None:
        lock_fd: int | None = None
        try:
            lock_fd = acquire_lane_lock(self._spec.state_dir, lane_name)
            if lock_fd is None:
                self._mark_lane_held(lane_name)
                return _LANE_HELD
            self._clear_lane_held(lane_name)
            spawned = self._open_step_popen(step, lock_fd)
        except (OSError, ValueError, RuntimeError, LookupError) as exc:
            self._emit_event(
                {
                    "event": "job-start-failed",
                    "job": lane_name,
                    "step": step.name,
                    "error": f"{type(exc).__name__}: {events.printable(exc)}",
                },
                log_name=step.log_name,
            )
            return None
        finally:
            if lock_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(lock_fd)

        try:
            return self._register_spawned_child(lane_name, lane_kind, step, mono, spawned)
        except (OSError, ValueError, RuntimeError) as exc:
            self._abort_spawned_child(spawned)
            self._emit_event(
                {
                    "event": "job-start-failed",
                    "job": lane_name,
                    "step": step.name,
                    "error": f"{type(exc).__name__}: {events.printable(exc)}",
                },
                log_name=step.log_name,
            )
            return None

    def _begin_cancel(self, child: _RunningChild, reason: str, mono: float) -> None:
        if child.state != "running":
            return
        child.state = "stopping_term"
        child.cancel_reason = reason
        # Scan other descendant groups before signalling so fast exit/reparenting cannot hide them.
        others = process_group.other_descendant_groups(
            child.pid, read_processes=self._read_processes
        )
        # Signal only the group of our own still-unreaped child; report any other groups left alone.
        if not process_group.signal_unreaped_group(child.pid, signal.SIGTERM):
            child.state = "stopping_kill"
            child.kill_at_mono = None
            return
        if others:
            self._emit_event(
                {
                    "event": "job-other-groups-left",
                    "job": child.lane_name,
                    "step": child.step.name,
                    "pid": child.pid,
                    "groups": list(others),
                },
                log_name=child.step.log_name,
                also_supervisor_log=True,
            )
        child.kill_at_mono = mono + self._spec.timing.term_grace_secs
        if reason == "timeout":
            self._emit_event(
                {
                    "event": "job-timeout",
                    "job": child.lane_name,
                    "step": child.step.name,
                    "pid": child.pid,
                    "timeout_secs": child.step.timeout_secs,
                },
                log_name=child.step.log_name,
            )

    def _finish_child_cancel(self, child: _RunningChild, _mono: float) -> None:
        # Child is still unreaped, so child.pid cannot have been reused.
        process_group.signal_unreaped_group(child.pid, signal.SIGKILL)
        child.state = "stopping_kill"
        child.kill_at_mono = None

    def _enter_drain(self, reason: str, mono: float) -> None:
        if self._drain_reason is None:
            self._drain_reason = reason
            self._drain_deadline = mono + self._spec.timing.drain_limit_secs
            self._emit_event(
                {
                    "event": "supervisor-drain",
                    "reason": reason,
                    "drain_limit_secs": self._spec.timing.drain_limit_secs,
                }
            )
        elif reason == "signal" and self._drain_reason != "signal":
            self._drain_reason = reason

        for always in self._always_on:
            if always.active is not None and not always.active.step.preserve_on_drain:
                self._begin_cancel(always.active, f"drain-{self._drain_reason}", mono)
        for timed in self._timed:
            if timed.active is not None and not timed.active.step.preserve_on_drain:
                self._begin_cancel(timed.active, f"drain-{self._drain_reason}", mono)

    def _check_signals(self, mono: float) -> None:
        if self._received_signal is not None:
            self._received_signal = None
            self._enter_drain("signal", mono)

    def _check_entrypoint(self, mono: float) -> None:
        if self._spec.entrypoint is None or self._drain_reason is not None:
            return
        current = process_group.executable_identity(self._spec.entrypoint)
        if current is None:
            return
        if self._installed_entrypoint is not None and current != self._installed_entrypoint:
            self._enter_drain("upgrade", mono)
            return
        self._installed_entrypoint = current

    def _check_config(self, mono: float) -> None:
        if (
            self._spec.config_path is None
            or self._spec.config_check is None
            or self._drain_reason is not None
        ):
            return
        current = _stat_config_chain(self._spec.config_path)
        if current == self._config_snapshot:
            return
        self._config_snapshot = current
        try:
            result = self._spec.config_check()
        except (OSError, ValueError) as exc:
            result = ConfigCheckResult(status="error", detail=str(exc))
        if result.status == "unchanged":
            if self._config_error is not None:
                self._config_error = None
                self._state_dirty = True
                self._emit_event({"event": "supervisor-config-recovered"})
            self._last_plist_notice = None
            return
        if result.status == "plist_only":
            if self._config_error is not None:
                self._config_error = None
                self._state_dirty = True
                self._emit_event({"event": "supervisor-config-recovered"})
            if result.plist_fields != self._last_plist_notice:
                self._last_plist_notice = result.plist_fields
                self._emit_event(
                    {
                        "event": "supervisor-config-plist-reload-needed",
                        "fields": list(result.plist_fields),
                        "detail": result.detail
                        or "regenerate plist with slimemold clock plist and reload LaunchAgent",
                    }
                )
            return
        if result.status == "reload":
            if self._config_error is not None:
                self._config_error = None
                self._state_dirty = True
            if result.plist_fields:
                self._emit_event(
                    {
                        "event": "supervisor-config-plist-reload-needed",
                        "fields": list(result.plist_fields),
                        "detail": result.detail
                        or "regenerate plist with slimemold clock plist and reload LaunchAgent",
                    }
                )
            self._enter_drain("config-change", mono)
            return
        detail = result.detail or "invalid clock service config"
        prev_msg = self._config_error.message if self._config_error is not None else None
        self._config_error = StartupError(at=int(time.time()), message=detail)
        self._state_dirty = True
        if detail != prev_msg:
            self._emit_event({"event": "supervisor-config-error", "error": detail})

    def _check_pause_marker(self, mono: float) -> None:
        if self._spec.pause_marker is None or self._drain_reason is not None:
            return
        current = _stat_pause_marker(self._spec.pause_marker)
        if current == self._pause_snapshot:
            return
        self._pause_snapshot = current
        self._emit_event(
            {
                "event": "supervisor-pause-change",
                "present": bool(current and current[0]),
            }
        )
        for lane in self._timed:
            if not lane.spec.trigger_on_pause_change:
                continue
            if lane.active is None:
                lane.next_due = mono
            else:
                lane.rerun_requested = True

    def _record_step_started(
        self, lane_name: str, child: _RunningChild, *, restarts: int = 0
    ) -> None:
        prev_step = self._jobs.get(child.step.name, JobSnapshot(running=False))
        self._jobs[child.step.name] = JobSnapshot(
            running=True,
            pid=child.pid,
            last_started_at=child.started_at,
            last_finished_at=prev_step.last_finished_at,
            last_duration_secs=prev_step.last_duration_secs,
            last_exit=prev_step.last_exit,
            last_status=prev_step.last_status,
            restarts=restarts if child.step.name == lane_name else prev_step.restarts,
        )
        if lane_name != child.step.name:
            lane_step_names = (
                {s.name for s in self._timed_by_name[lane_name].spec.steps}
                if lane_name in self._timed_by_name
                else set()
            )
            if lane_name not in lane_step_names:
                prev_lane = self._jobs.get(lane_name, JobSnapshot(running=False))
                self._jobs[lane_name] = JobSnapshot(
                    running=True,
                    pid=child.pid,
                    last_started_at=child.started_at,
                    last_finished_at=prev_lane.last_finished_at,
                    last_duration_secs=prev_lane.last_duration_secs,
                    last_exit=prev_lane.last_exit,
                    last_status=prev_lane.last_status,
                    restarts=restarts,
                )
        self._state_dirty = True

    def _record_step_finished(
        self,
        step_name: str,
        outcome: _StepOutcome,
        *,
        record_failure: bool = True,
    ) -> None:
        prev = self._jobs.get(step_name, JobSnapshot(running=False))
        self._jobs[step_name] = JobSnapshot(
            running=False,
            pid=None,
            last_started_at=(
                prev.last_started_at if outcome.started_at is None else outcome.started_at
            ),
            last_finished_at=outcome.finished_at,
            last_duration_secs=outcome.duration_secs,
            last_exit=outcome.exit_code,
            last_status=outcome.status,
            restarts=prev.restarts if outcome.restarts is None else outcome.restarts,
        )
        is_failure = outcome.status in ("failed", "timeout", "start_failed", "drain_killed") or (
            outcome.status != "cancelled" and outcome.exit_code not in (None, 0)
        )
        if record_failure and is_failure:
            started_at = (
                outcome.started_at if outcome.started_at is not None else outcome.finished_at
            )
            exit_code = outcome.exit_code if outcome.exit_code not in (None, 0) else 1
            self._recent_failures.append(
                JobFailure(
                    job=step_name,
                    started_at=started_at,
                    finished_at=outcome.finished_at,
                    exit=exit_code,
                    status=outcome.status,
                )
            )
            self._recent_failures = _prune_recent_failures(
                self._recent_failures, outcome.finished_at
            )
        self._state_dirty = True

    def _finalize_timed_lane_snapshot(self, lane: _TimedLaneState, finished_at: int) -> None:
        step_names = {s.name for s in lane.spec.steps}
        if lane.spec.name in step_names:
            return
        self._record_step_finished(
            lane.spec.name,
            _StepOutcome(
                started_at=lane.run_started_at,
                finished_at=lane.run_primary_finished_at or finished_at,
                exit_code=lane.run_primary_exit,
                status=lane.run_primary_status or "skipped",
                duration_secs=lane.run_primary_duration_secs,
            ),
            record_failure=False,
        )

    def _finish_timed_lane_run(self, lane: _TimedLaneState, mono: float) -> None:
        now = int(time.time())
        self._finalize_timed_lane_snapshot(lane, now)
        lane.step_index = 0
        if lane.rerun_requested and self._drain_reason is None:
            lane.rerun_requested = False
            lane.next_due = mono
            return
        target = lane.run_started_mono + lane.spec.interval_secs
        lane.next_due = target if target > mono else mono + lane.spec.interval_secs

    def _advance_timed_lane(self, lane: _TimedLaneState, mono: float) -> None:
        while lane.step_index < len(lane.spec.steps):
            step = lane.spec.steps[lane.step_index]
            if step.when_exists is not None and not step.when_exists.exists():
                self._emit_event(
                    {
                        "event": "job-skipped",
                        "job": lane.spec.name,
                        "step": step.name,
                        "reason": "missing-when-exists",
                    },
                    log_name=step.log_name,
                )
                now = int(time.time())
                self._record_step_finished(
                    step.name,
                    _StepOutcome(
                        started_at=None,
                        finished_at=now,
                        exit_code=None,
                        status="skipped",
                    ),
                )
                if lane.spec.primary_step == step.name or (
                    lane.spec.primary_step is None and lane.run_primary_status is None
                ):
                    lane.run_primary_status = "skipped"
                    lane.run_primary_exit = None
                    lane.run_primary_finished_at = now
                    lane.run_primary_duration_secs = None
                lane.step_index += 1
                continue

            child = self._spawn_step(lane.spec.name, "timed", step, mono)
            if child is _LANE_HELD:
                lane.next_due = mono + self._spec.timing.poll_secs
                return
            if not isinstance(child, _RunningChild):
                now = int(time.time())
                self._record_step_finished(
                    step.name,
                    _StepOutcome(
                        started_at=now,
                        finished_at=now,
                        exit_code=None,
                        status="start_failed",
                        duration_secs=0.0,
                    ),
                )
                if lane.spec.primary_step == step.name or lane.spec.primary_step is None:
                    lane.run_primary_status = "start_failed"
                    lane.run_primary_exit = None
                    lane.run_primary_finished_at = now
                    lane.run_primary_duration_secs = 0.0
                lane.step_index += 1
                if self._drain_reason is not None or self._conflict_error is not None:
                    break
                continue

            lane.active = child
            self._record_step_started(lane.spec.name, child)
            self._persist_state_safe()
            return

        self._finish_timed_lane_run(lane, mono)

    def _all_steps_skipped(self, lane: _TimedLaneState) -> bool:
        return all(
            step.when_exists is not None and not step.when_exists.exists()
            for step in lane.spec.steps
        )

    def _lane_wait_blocks(self, lane: _TimedLaneState, mono: float) -> bool:
        wait_target_name = lane.spec.wait_for_lane
        if wait_target_name is None or self._all_steps_skipped(lane):
            lane.wait_started_at = None
            return False
        target = self._timed_by_name.get(wait_target_name)
        if target is None:
            lane.wait_started_at = None
            return False
        target_busy = target.active is not None or (
            wait_target_name not in self._held_lanes and mono >= target.next_due
        )
        if not target_busy:
            lane.wait_started_at = None
            return False
        if lane.wait_started_at is None:
            lane.wait_started_at = mono
        if mono - lane.wait_started_at >= lane.spec.wait_for_lane_limit_secs:
            log_name = lane.spec.steps[0].log_name if lane.spec.steps else SUPERVISOR_LOG
            self._emit_event(
                {
                    "event": "poll-wait-expired",
                    "job": lane.spec.name,
                    "waited_for": wait_target_name,
                    "wait_limit_secs": lane.spec.wait_for_lane_limit_secs,
                },
                log_name=log_name,
                also_supervisor_log=True,
            )
            lane.wait_started_at = None
            return False
        return True

    def _schedule_timed(self, mono: float) -> None:
        if self._drain_reason is not None or self._conflict_error is not None:
            return
        for lane in self._timed:
            if (
                lane.active is not None
                or mono < lane.next_due
                or lane.spec.name in self._held_lanes
            ):
                continue
            if lane.spec.due_in is not None and (wait := lane.spec.due_in()) > 0:
                lane.next_due = mono + min(wait, lane.spec.interval_secs)
                continue
            if (
                lane.spec.skip_while_paused
                and self._spec.paused_check is not None
                and self._spec.paused_check()
            ):
                log_name = lane.spec.steps[0].log_name if lane.spec.steps else SUPERVISOR_LOG
                now = int(time.time())
                self._emit_event(
                    {
                        "event": "job-paused",
                        "job": lane.spec.name,
                        "status": "paused",
                    },
                    log_name=log_name,
                )
                for step in lane.spec.steps:
                    self._record_step_finished(
                        step.name,
                        _StepOutcome(
                            started_at=None,
                            finished_at=now,
                            exit_code=None,
                            status="paused",
                        ),
                        record_failure=False,
                    )
                if lane.spec.name not in {s.name for s in lane.spec.steps}:
                    self._record_step_finished(
                        lane.spec.name,
                        _StepOutcome(
                            started_at=None,
                            finished_at=now,
                            exit_code=None,
                            status="paused",
                        ),
                        record_failure=False,
                    )
                lane.next_due = mono + lane.spec.interval_secs
                continue
            if self._lane_wait_blocks(lane, mono):
                continue
            lane.step_index = 0
            lane.run_started_mono = mono
            lane.run_started_at = int(time.time())
            lane.run_primary_exit = None
            lane.run_primary_status = None
            lane.run_primary_finished_at = None
            lane.run_primary_duration_secs = None
            self._advance_timed_lane(lane, mono)

    def _schedule_always_on(self, mono: float) -> None:
        if self._drain_reason is not None or self._conflict_error is not None:
            return
        for lane in self._always_on:
            if (
                lane.active is not None
                or mono < lane.next_start
                or lane.spec.name in self._held_lanes
            ):
                continue
            step = lane.spec.step
            if step.when_exists is not None and not step.when_exists.exists():
                if not lane.skipped_logged:
                    lane.skipped_logged = True
                    now = int(time.time())
                    outcome = _StepOutcome(
                        started_at=None,
                        finished_at=now,
                        exit_code=None,
                        status="skipped",
                        restarts=lane.restarts,
                    )
                    self._record_step_finished(lane.spec.name, outcome)
                    if step.name != lane.spec.name:
                        self._record_step_finished(step.name, outcome)
                lane.next_start = mono + self._spec.timing.poll_secs
                continue
            lane.skipped_logged = False
            child = self._spawn_step(lane.spec.name, "always_on", step, mono)
            if child is _LANE_HELD:
                lane.next_start = mono + self._spec.timing.poll_secs
                continue
            if not isinstance(child, _RunningChild):
                lane.restarts += 1
                delay = lane.backoff
                lane.backoff = min(lane.spec.backoff_max, delay * 2)
                lane.next_start = mono + delay
                now = int(time.time())
                outcome = _StepOutcome(
                    started_at=now,
                    finished_at=now,
                    exit_code=None,
                    status="start_failed",
                    restarts=lane.restarts,
                )
                self._record_step_finished(lane.spec.name, outcome)
                if step.name != lane.spec.name:
                    self._record_step_finished(step.name, outcome, record_failure=False)
                continue
            lane.active = child
            self._record_step_started(lane.spec.name, child, restarts=lane.restarts)
            self._persist_state_safe()

    def _handle_timed_exit(
        self, lane: _TimedLaneState, child: _RunningChild, returncode: int, mono: float
    ) -> None:
        output_ok = self._finalize_child_output(child, returncode)

        now = int(time.time())
        status = _exit_status(child.cancel_reason, returncode)
        if not output_ok and child.cancel_reason is None and status == "ok":
            status = "failed"
        duration = round(max(0.0, mono - child.started_mono), 3)
        self._record_step_finished(
            child.step.name,
            _StepOutcome(
                started_at=child.started_at,
                finished_at=now,
                exit_code=returncode,
                status=status,
                duration_secs=duration,
            ),
        )
        if lane.spec.primary_step == child.step.name or lane.spec.primary_step is None:
            lane.run_primary_exit = returncode
            lane.run_primary_status = status
            lane.run_primary_finished_at = now
            lane.run_primary_duration_secs = duration
        lane.active = None
        lane.step_index += 1
        if self._drain_reason is not None:
            self._finalize_timed_lane_snapshot(lane, now)
            return
        if self._conflict_error is not None:
            self._finish_timed_lane_run(lane, mono)
            return
        self._advance_timed_lane(lane, mono)

    def _handle_always_on_exit(
        self, lane: _AlwaysOnLaneState, child: _RunningChild, returncode: int, mono: float
    ) -> None:
        output_ok = self._finalize_child_output(child, returncode)

        now = int(time.time())
        status = _exit_status(child.cancel_reason, returncode)
        if not output_ok and child.cancel_reason is None and status == "ok":
            status = "failed"
        ran_for = mono - child.started_mono
        lane.active = None
        if self._drain_reason is None and self._conflict_error is None:
            lane.restarts += 1
            delay = lane.spec.backoff_initial if ran_for >= lane.spec.stable_secs else lane.backoff
            lane.backoff = min(lane.spec.backoff_max, delay * 2)
            lane.next_start = mono + delay
        outcome = _StepOutcome(
            started_at=child.started_at,
            finished_at=now,
            exit_code=returncode,
            status=status,
            duration_secs=round(max(0.0, ran_for), 3),
            restarts=lane.restarts,
        )
        self._record_step_finished(lane.spec.name, outcome)
        if lane.spec.step.name != lane.spec.name:
            self._record_step_finished(lane.spec.step.name, outcome, record_failure=False)

    def _child_exited_nowait(self, child: _RunningChild) -> bool:
        if child.proc.returncode is not None:
            return True
        try:
            return os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
        except ChildProcessError:
            return True

    def _try_reap_child(self, child: _RunningChild) -> int | None:
        if not self._child_exited_nowait(child):
            return None
        if child.state == "stopping_term":
            other_alive = process_group.other_group_members_alive(
                child.pgid, read_processes=self._read_processes
            )
            if other_alive is not False:
                return None
        return child.proc.wait()

    def _reap_children(self, mono: float) -> None:
        for always in self._always_on:
            child = always.active
            if child is not None:
                rc = self._try_reap_child(child)
                if rc is not None:
                    self._handle_always_on_exit(always, child, rc, mono)
        for timed in self._timed:
            child = timed.active
            if child is not None:
                rc = self._try_reap_child(child)
                if rc is not None:
                    self._handle_timed_exit(timed, child, rc, mono)

    def _advance_cancels(self, mono: float) -> None:
        for child in self._all_active_children():
            if child.state == "running":
                if child.deadline_mono is not None and mono >= child.deadline_mono:
                    self._begin_cancel(child, "timeout", mono)
                elif (
                    self._drain_reason is not None
                    and self._drain_deadline is not None
                    and mono >= self._drain_deadline
                ):
                    self._emit_event(
                        {
                            "event": "drain-limit-reached",
                            "job": child.lane_name,
                            "step": child.step.name,
                            "pid": child.pid,
                            "reason": self._drain_reason,
                            "drain_limit_secs": self._spec.timing.drain_limit_secs,
                        },
                        log_name=child.step.log_name,
                        also_supervisor_log=True,
                    )
                    self._begin_cancel(child, "drain-limit", mono)
            elif (
                child.state == "stopping_term"
                and child.kill_at_mono is not None
                and mono >= child.kill_at_mono
            ):
                self._finish_child_cancel(child, mono)

        self._check_shutdown_grace(mono)

    def _check_shutdown_grace(self, mono: float) -> None:
        if self._drain_reason is None:
            return
        active = self._all_active_children()
        if any(child.state == "running" for child in active):
            return
        if self._shutdown_deadline is None:
            self._shutdown_deadline = mono + self._spec.timing.shutdown_grace_secs
        if mono >= self._shutdown_deadline and active:
            self._force_shutdown_kill(active, mono)
            self._shutdown_forced = True

    def _force_shutdown_kill(self, active: list[_RunningChild], mono: float) -> None:
        for child in active:
            if child.proc.returncode is None and process_group.signal_unreaped_group(
                child.pid, signal.SIGKILL
            ):
                with contextlib.suppress(subprocess.TimeoutExpired, ChildProcessError):
                    child.proc.wait(timeout=0.5)
        now = int(time.time())
        for always in self._always_on:
            active_child = always.active
            if active_child is not None and active_child.proc.returncode is not None:
                with contextlib.suppress(OSError, ValueError):
                    self._finalize_child_output(active_child, active_child.proc.returncode)
                outcome = _StepOutcome(
                    started_at=active_child.started_at,
                    finished_at=now,
                    exit_code=active_child.proc.returncode,
                    status="drain_killed",
                    duration_secs=round(max(0.0, mono - active_child.started_mono), 3),
                    restarts=always.restarts,
                )
                self._record_step_finished(always.spec.name, outcome)
                if always.spec.step.name != always.spec.name:
                    self._record_step_finished(always.spec.step.name, outcome, record_failure=False)
                always.active = None
        for timed in self._timed:
            active_child = timed.active
            if active_child is not None and active_child.proc.returncode is not None:
                with contextlib.suppress(OSError, ValueError):
                    self._finalize_child_output(active_child, active_child.proc.returncode)
                duration = round(max(0.0, mono - active_child.started_mono), 3)
                outcome = _StepOutcome(
                    started_at=active_child.started_at,
                    finished_at=now,
                    exit_code=active_child.proc.returncode,
                    status="drain_killed",
                    duration_secs=duration,
                )
                self._record_step_finished(active_child.step.name, outcome)
                if (
                    timed.spec.primary_step == active_child.step.name
                    or timed.spec.primary_step is None
                ):
                    timed.run_primary_exit = active_child.proc.returncode
                    timed.run_primary_status = "drain_killed"
                    timed.run_primary_finished_at = now
                    timed.run_primary_duration_secs = duration
                self._finalize_timed_lane_snapshot(timed, now)
                timed.active = None
        self._shutdown_forced = True
        self._emit_event(
            {
                "event": "supervisor-shutdown-timeout",
                "reason": self._drain_reason,
                "shutdown_grace_secs": self._spec.timing.shutdown_grace_secs,
            }
        )

    def _conflict_worker(self) -> None:
        check = self._spec.runtime_conflict_check
        if check is None:
            return
        while not self._stop_conflict.wait(self._spec.timing.conflict_poll_secs):
            try:
                result = check()
            except (OSError, ValueError):
                continue
            with self._conflict_lock:
                self._pending_conflict = (True, result)
                if not self._wake_closed:
                    with contextlib.suppress(OSError):
                        os.write(self._wake_w, b"c")

    def _apply_conflict_state(self, mono: float) -> None:
        with self._conflict_lock:
            changed, message = self._pending_conflict
            self._pending_conflict = (False, None)
        if not changed:
            return
        if message is not None:
            prev_msg = self._conflict_error.message if self._conflict_error is not None else None
            self._conflict_error = StartupError(at=int(time.time()), message=message)
            self._state_dirty = True
            if message != prev_msg:
                self._emit_event({"event": "supervisor-conflict", "error": message})
            for always in self._always_on:
                if always.active is not None:
                    self._begin_cancel(always.active, "conflict", mono)
            return
        if self._conflict_error is not None:
            self._conflict_error = None
            self._state_dirty = True
            self._emit_event({"event": "supervisor-conflict-cleared"})
            for always in self._always_on:
                if always.active is None:
                    always.next_start = mono

    def _idle_wake_deadlines(self) -> list[float]:
        if self._conflict_error is not None:
            return []
        deadlines: list[float] = []
        for timed in self._timed:
            if timed.active is None and timed.spec.name not in self._held_lanes:
                if timed.wait_started_at is not None:
                    deadlines.append(timed.wait_started_at + timed.spec.wait_for_lane_limit_secs)
                else:
                    deadlines.append(timed.next_due)
        deadlines.extend(
            always.next_start
            for always in self._always_on
            if always.active is None and always.spec.name not in self._held_lanes
        )
        return deadlines

    def _next_timeout(self, mono: float) -> float:
        deadlines = [mono + self._spec.timing.poll_secs]
        active = self._all_active_children()
        for child in active:
            if child.state == "running" and child.deadline_mono is not None:
                deadlines.append(child.deadline_mono)
            elif child.state == "stopping_term" and child.kill_at_mono is not None:
                deadlines.append(child.kill_at_mono)
        if self._drain_reason is not None:
            if self._drain_deadline is not None and any(c.state == "running" for c in active):
                deadlines.append(self._drain_deadline)
            if self._shutdown_deadline is not None:
                deadlines.append(self._shutdown_deadline)
        else:
            deadlines.extend(self._idle_wake_deadlines())
        return max(0.0, min(deadlines) - mono)

    def _on_signal(self, signum: int, _frame: FrameType | None) -> None:
        self._received_signal = signum

    def _on_chld(self, _signum: int, _frame: FrameType | None) -> None:
        return

    def _run_loop(self) -> None:
        self._persist_state_safe()
        self._emit_event({"event": "supervisor-started", "pid": os.getpid()})
        while True:
            mono = time.monotonic()
            self._check_signals(mono)
            self._apply_conflict_state(mono)
            self._check_entrypoint(mono)
            self._check_config(mono)
            self._check_pause_marker(mono)
            self._refresh_held_lanes(mono)
            self._reap_children(mono)
            self._advance_cancels(mono)
            self._schedule_always_on(mono)
            self._schedule_timed(mono)
            if self._state_dirty:
                self._persist_state_safe()
            if self._drain_reason is not None and (
                self._shutdown_forced or not self._all_active_children()
            ):
                self._persist_state_safe()
                break
            timeout = self._next_timeout(time.monotonic())
            ready = self._selector.select(timeout)
            for key, _ in ready:
                if key.data is _WAKEUP_SENTINEL:
                    self._drain_wakeup_pipe()
                elif isinstance(key.data, _PipeWatch):
                    if key.data.kind == "log":
                        self._drain_child_pipe(key.data.child, max_reads=_MAX_READS_PER_TURN)
                    else:
                        self._drain_status_pipe(key.data.child, max_reads=_MAX_READS_PER_TURN)

    def run(self) -> int:
        in_main = threading.current_thread() is threading.main_thread()
        if in_main:
            prev_term = signal.signal(signal.SIGTERM, self._on_signal)
            prev_int = signal.signal(signal.SIGINT, self._on_signal)
            prev_chld = signal.signal(signal.SIGCHLD, self._on_chld)
            prev_wakeup = signal.set_wakeup_fd(self._wake_w, warn_on_full_buffer=False)
        if self._spec.runtime_conflict_check is not None:
            self._conflict_thread = threading.Thread(
                target=self._conflict_worker,
                name="clock-conflict-check",
                daemon=True,
            )
            self._conflict_thread.start()
        try:
            self._run_loop()
        finally:
            self._stop_conflict.set()
            if self._conflict_thread is not None:
                self._conflict_thread.join(timeout=2.0)
            if in_main:
                with contextlib.suppress(ValueError, OSError):
                    signal.set_wakeup_fd(prev_wakeup)
                signal.signal(signal.SIGCHLD, prev_chld)
                signal.signal(signal.SIGTERM, prev_term)
                signal.signal(signal.SIGINT, prev_int)
            remaining = self._all_active_children()
            if not self._shutdown_forced and remaining:
                self._force_shutdown_kill(remaining, time.monotonic())
            for child in self._all_active_children():
                with contextlib.suppress(OSError, ValueError):
                    self._close_child_pipe(child)
                    self._close_status_pipe(child)
                if child.state != "running":
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        child.proc.wait(timeout=0.05)
                else:
                    child.proc.poll()
            with contextlib.suppress(KeyError, ValueError):
                self._selector.unregister(self._wake_r)
            self._selector.close()
            with contextlib.suppress(OSError):
                os.close(self._wake_r)
            with self._conflict_lock:
                self._wake_closed = True
                with contextlib.suppress(OSError):
                    os.close(self._wake_w)
            with contextlib.suppress(OSError, ValueError):
                self._persist_state()
            with contextlib.suppress(OSError, ValueError):
                self._emit_event(
                    {
                        "event": "supervisor-stopped",
                        "pid": os.getpid(),
                        "reason": self._drain_reason or "stopped",
                    }
                )
        return 0


def run_supervisor(
    spec: SupervisorSpec,
    *,
    read_processes: process_group.ProcessReader = processes,
) -> int:
    _validate_spec(spec)
    lock = SupervisorLock(spec.state_dir)
    try:
        lock.acquire()
    except SupervisorBusyError as exc:
        print(f"slimemold clock: {exc}", file=sys.stderr)
        return 1

    try:
        if spec.conflict_check is not None:
            conflict = spec.conflict_check()
            if conflict is not None:
                now = int(time.time())
                with contextlib.suppress(OSError, ValueError):
                    log = RotatingLog(
                        spec.log_dir / SUPERVISOR_LOG,
                        max_bytes=spec.log_max_bytes,
                        backups=spec.log_backups,
                    )
                    log.write_line(
                        events.render({"event": "supervisor-conflict", "error": conflict}, now)
                    )
                print(f"slimemold clock: {conflict}", file=sys.stderr)
                write_startup_error_locked(spec.state_dir, conflict, now)
                return 1

        prior_failures: tuple[JobFailure, ...] = ()
        with contextlib.suppress(OSError, ValueError):
            prior_state = load_state(spec.state_dir)
            if prior_state is not None:
                prior_failures = prior_state.recent_failures

        supervisor = _Supervisor(
            spec,
            read_processes=read_processes,
            initial_recent_failures=prior_failures,
        )
        return supervisor.run()
    finally:
        lock.release()
