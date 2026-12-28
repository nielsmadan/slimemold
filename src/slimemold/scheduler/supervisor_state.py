import contextlib
import errno
import fcntl
import json
import math
import os
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import NoReturn, Self, TypeGuard

from slimemold.runtime import files, process_group
from slimemold.runtime.self_exit import processes

SCHEMA_VERSION = 1
LOCK_FILENAME = "clock-supervisor.lock"
STATE_FILENAME = "clock-supervisor.json"
STATE_MAX_BYTES = 1024 * 1024
RECENT_FAILURES_WINDOW_SECS = 24 * 60 * 60
RECENT_FAILURES_MAX = 200
_LOCK_READ_BYTES = 64
_LOCK_RETRY_ATTEMPTS = 4
_LOCK_RETRY_SLEEP_SECS = 0.017
_CLEANUP_POLL_SECS = 0.05
_POST_KILL_WAIT_CAP_SECS = 1.0
_POST_KILL_WAIT_MIN_SECS = 0.2


class SupervisorBusyError(RuntimeError):
    def __init__(self, holder_pid: int | None = None) -> None:
        self.holder_pid = holder_pid
        detail = f" (pid {holder_pid})" if holder_pid is not None else ""
        super().__init__(f"clock supervisor already running{detail}")


@dataclass(frozen=True)
class ActiveChild:
    job: str
    step: str
    pid: int
    pgid: int
    started_at: int
    process_start: int | None


@dataclass(frozen=True)
class JobSnapshot:
    running: bool
    pid: int | None = None
    last_started_at: int | None = None
    last_finished_at: int | None = None
    last_duration_secs: float | None = None
    last_exit: int | None = None
    last_status: str | None = None
    restarts: int = 0


@dataclass(frozen=True)
class JobFailure:
    job: str
    started_at: int
    finished_at: int
    exit: int
    status: str


@dataclass(frozen=True)
class StartupError:
    at: int
    message: str


@dataclass(frozen=True)
class SupervisorState:
    schema_version: int
    pid: int
    started_at: int
    updated_at: int
    active: tuple[ActiveChild, ...]
    jobs: Mapping[str, JobSnapshot]
    startup_error: StartupError | None = None
    config_error: StartupError | None = None
    recent_failures: tuple[JobFailure, ...] = ()


def _invalid(message: str) -> NoReturn:
    raise ValueError(message)


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_int(data: Mapping[str, object], key: str) -> int:
    value = data.get(key)
    if not _is_int(value):
        _invalid(f"invalid supervisor state field {key!r}: expected int")
    return value


def _optional_int(data: Mapping[str, object], key: str) -> int | None:
    value = data.get(key)
    if value is None:
        return None
    if not _is_int(value):
        _invalid(f"invalid supervisor state field {key!r}: expected int or null")
    return value


def _require_str(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        _invalid(f"invalid supervisor state field {key!r}: expected str")
    return value


def _optional_str(data: Mapping[str, object], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        _invalid(f"invalid supervisor state field {key!r}: expected str or null")
    return value


def _optional_nonneg_float(data: Mapping[str, object], key: str) -> float | None:
    value = data.get(key)
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        _invalid(f"invalid supervisor state field {key!r}: expected non-negative number or null")
    return float(value)


def _parse_active_child(raw: object) -> ActiveChild:
    if not isinstance(raw, dict):
        _invalid("invalid supervisor state active entry: expected object")
    return ActiveChild(
        job=_require_str(raw, "job"),
        step=_require_str(raw, "step"),
        pid=_require_int(raw, "pid"),
        pgid=_require_int(raw, "pgid"),
        started_at=_require_int(raw, "started_at"),
        process_start=_optional_int(raw, "process_start"),
    )


def _parse_job_snapshot(raw: object) -> JobSnapshot:
    if not isinstance(raw, dict):
        _invalid("invalid supervisor state job entry: expected object")
    running = raw.get("running")
    if not isinstance(running, bool):
        _invalid("invalid supervisor state field 'running': expected bool")
    restarts_raw = raw.get("restarts", 0)
    if not _is_int(restarts_raw):
        _invalid("invalid supervisor state field 'restarts': expected int")
    return JobSnapshot(
        running=running,
        pid=_optional_int(raw, "pid"),
        last_started_at=_optional_int(raw, "last_started_at"),
        last_finished_at=_optional_int(raw, "last_finished_at"),
        last_duration_secs=_optional_nonneg_float(raw, "last_duration_secs"),
        last_exit=_optional_int(raw, "last_exit"),
        last_status=_optional_str(raw, "last_status"),
        restarts=restarts_raw,
    )


def _parse_job_failure(raw: object) -> JobFailure:
    if not isinstance(raw, dict):
        _invalid("invalid supervisor state recent_failures entry: expected object")
    return JobFailure(
        job=_require_str(raw, "job"),
        started_at=_require_int(raw, "started_at"),
        finished_at=_require_int(raw, "finished_at"),
        exit=_require_int(raw, "exit"),
        status=_require_str(raw, "status"),
    )


def _parse_startup_error(raw: object, field_name: str = "startup_error") -> StartupError | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        _invalid(f"invalid supervisor state field {field_name!r}: expected object")
    return StartupError(
        at=_require_int(raw, "at"),
        message=_require_str(raw, "message"),
    )


def job_snapshot_to_dict(snap: JobSnapshot) -> dict[str, object]:
    return {
        "running": snap.running,
        "pid": snap.pid,
        "last_started_at": snap.last_started_at,
        "last_finished_at": snap.last_finished_at,
        "last_duration_secs": snap.last_duration_secs,
        "last_exit": snap.last_exit,
        "last_status": snap.last_status,
        "restarts": snap.restarts,
    }


def startup_error_to_dict(error: StartupError) -> dict[str, object]:
    return {
        "at": error.at,
        "message": error.message,
    }


def job_failure_to_dict(failure: JobFailure) -> dict[str, object]:
    return {
        "job": failure.job,
        "started_at": failure.started_at,
        "finished_at": failure.finished_at,
        "exit": failure.exit,
        "status": failure.status,
    }


def state_to_dict(state: SupervisorState) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": state.schema_version,
        "pid": state.pid,
        "started_at": state.started_at,
        "updated_at": state.updated_at,
        "active": [
            {
                "job": child.job,
                "step": child.step,
                "pid": child.pid,
                "pgid": child.pgid,
                "started_at": child.started_at,
                "process_start": child.process_start,
            }
            for child in state.active
        ],
        "jobs": {name: job_snapshot_to_dict(snap) for name, snap in state.jobs.items()},
        "recent_failures": [job_failure_to_dict(item) for item in state.recent_failures],
    }
    if state.startup_error is not None:
        payload["startup_error"] = startup_error_to_dict(state.startup_error)
    if state.config_error is not None:
        payload["config_error"] = startup_error_to_dict(state.config_error)
    return payload


def state_from_dict(raw: object) -> SupervisorState:
    if not isinstance(raw, dict):
        _invalid("invalid supervisor state: expected JSON object")
    version = _require_int(raw, "schema_version")
    if version != SCHEMA_VERSION:
        _invalid(f"unsupported supervisor state schema_version: {version}")
    active_raw = raw.get("active")
    if not isinstance(active_raw, list):
        _invalid("invalid supervisor state field 'active': expected list")
    jobs_raw = raw.get("jobs")
    if not isinstance(jobs_raw, dict):
        _invalid("invalid supervisor state field 'jobs': expected object")
    jobs: dict[str, JobSnapshot] = {}
    for name, value in jobs_raw.items():
        if not isinstance(name, str):
            _invalid("invalid supervisor state job key: expected str")
        jobs[name] = _parse_job_snapshot(value)
    recent_raw = raw.get("recent_failures", [])
    if not isinstance(recent_raw, list):
        _invalid("invalid supervisor state field 'recent_failures': expected list")
    return SupervisorState(
        schema_version=version,
        pid=_require_int(raw, "pid"),
        started_at=_require_int(raw, "started_at"),
        updated_at=_require_int(raw, "updated_at"),
        active=tuple(_parse_active_child(item) for item in active_raw),
        jobs=jobs,
        startup_error=_parse_startup_error(raw.get("startup_error"), "startup_error"),
        config_error=_parse_startup_error(raw.get("config_error"), "config_error"),
        recent_failures=tuple(_parse_job_failure(item) for item in recent_raw),
    )


def load_state(state_dir: Path) -> SupervisorState | None:
    path = state_dir / STATE_FILENAME
    try:
        raw = files.read_file(path, STATE_MAX_BYTES, private=True, follow=False)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR) or path.is_symlink():
            raise ValueError(f"refusing unusable supervisor state file: {path}") from exc
        raise ValueError(f"could not read supervisor state file: {path}") from exc
    if raw is None:
        return None
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"corrupt supervisor state file: {path}") from exc
    return state_from_dict(parsed)


def save_state(state_dir: Path, state: SupervisorState) -> None:
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = state_dir / STATE_FILENAME
    payload = json.dumps(state_to_dict(state), indent=2, sort_keys=True) + "\n"
    files.replace_file(path, payload, durable=True)


def _read_holder_pid(fd: int) -> int | None:
    try:
        raw = os.pread(fd, _LOCK_READ_BYTES, 0).decode("ascii", errors="ignore").strip()
    except OSError:
        return None
    if not raw:
        return None
    first = raw.splitlines()[0].strip()
    try:
        pid = int(first)
    except ValueError:
        return None
    return pid if pid > 0 else None


def probe_lock(state_dir: Path) -> tuple[bool, int | None]:
    lock_path = state_dir / LOCK_FILENAME
    try:
        dir_fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        if exc.errno == errno.ELOOP or state_dir.is_symlink():
            raise ValueError(f"refusing symlink state directory: {state_dir}") from exc
        raise
    try:
        try:
            fd = os.open(
                LOCK_FILENAME,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=dir_fd,
            )
        except FileNotFoundError:
            return False, None
        except OSError as exc:
            if exc.errno == errno.ELOOP or lock_path.is_symlink():
                raise ValueError(f"refusing symlink lock file: {lock_path}") from exc
            raise
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"not a regular lock file: {lock_path}")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True, _read_holder_pid(fd)
        return False, None
    finally:
        os.close(fd)


class SupervisorLock:
    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / LOCK_FILENAME
        self._fd: int | None = None

    def _open_lock_fd(self) -> int:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            dir_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            if exc.errno == errno.ELOOP or self.path.parent.is_symlink():
                raise ValueError(f"refusing symlink state directory: {self.path.parent}") from exc
            raise
        try:
            dir_info = os.fstat(dir_fd)
            if dir_info.st_uid != os.getuid():
                raise ValueError(f"state directory not owned by current user: {self.path.parent}")
            try:
                return os.open(
                    LOCK_FILENAME,
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o600,
                    dir_fd=dir_fd,
                )
            except OSError as exc:
                if exc.errno == errno.ELOOP or self.path.is_symlink():
                    raise ValueError(f"refusing symlink lock file: {self.path}") from exc
                raise
        finally:
            os.close(dir_fd)

    def acquire(self) -> None:
        if self._fd is not None:
            return
        fd = self._open_lock_fd()
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"not a regular lock file: {self.path}")
            if info.st_uid != os.getuid():
                raise ValueError(f"lock file not owned by current user: {self.path}")
            if info.st_nlink != 1:
                raise ValueError(f"lock file must have one hard link: {self.path}")
            for attempt in range(_LOCK_RETRY_ATTEMPTS):
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if attempt + 1 >= _LOCK_RETRY_ATTEMPTS:
                        holder = _read_holder_pid(fd)
                        raise SupervisorBusyError(holder) from exc
                    time.sleep(_LOCK_RETRY_SLEEP_SECS)
            os.fchmod(fd, 0o600)
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is not None:
            # Never unlink the lock path on release; unlinking breaks flock inode agreement.
            os.close(fd)

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


def write_startup_error_locked(state_dir: Path, message: str, now: int) -> None:
    existing: SupervisorState | None = None
    try:
        existing = load_state(state_dir)
    except ValueError:
        if (state_dir / STATE_FILENAME).is_symlink():
            raise
    updated = SupervisorState(
        schema_version=SCHEMA_VERSION,
        pid=os.getpid(),
        started_at=existing.started_at if existing is not None else now,
        updated_at=now,
        active=existing.active if existing is not None else (),
        jobs=dict(existing.jobs) if existing is not None else {},
        startup_error=StartupError(at=now, message=message),
        recent_failures=existing.recent_failures if existing is not None else (),
    )
    save_state(state_dir, updated)


def record_startup_error(state_dir: Path, message: str, now: int) -> None:
    lock = SupervisorLock(state_dir)
    try:
        lock.acquire()
    except SupervisorBusyError:
        return
    try:
        write_startup_error_locked(state_dir, message, now)
    finally:
        lock.release()


def _wait_groups_exit(
    pending: list[tuple[ActiveChild, process_group.CancelHandle]],
    limit_secs: float,
) -> None:
    if limit_secs <= 0:
        return
    deadline = time.monotonic() + limit_secs
    while any(process_group.groups_alive(handle) for _, handle in pending):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(_CLEANUP_POLL_SECS, remaining))


def _kill_remaining_orphans(
    pending: list[tuple[ActiveChild, process_group.CancelHandle]],
    term_grace_secs: float,
    *,
    read_processes: process_group.ProcessReader,
) -> list[ActiveChild]:
    still_alive: list[tuple[ActiveChild, process_group.CancelHandle]] = []
    unresolved: list[tuple[ActiveChild, process_group.CancelHandle]] = []
    for child, handle in pending:
        if not process_group.groups_alive(handle):
            continue
        still_alive.append((child, handle))
        killed = False
        with contextlib.suppress(ValueError):
            killed = process_group.finish_cancel(
                child.pgid,
                handle,
                read_processes=read_processes,
                same_session_only=True,
                expected_start=child.process_start,
            )
        if not killed:
            unresolved.append((child, handle))
    if still_alive:
        post_kill_wait = min(
            _POST_KILL_WAIT_CAP_SECS, max(_POST_KILL_WAIT_MIN_SECS, term_grace_secs)
        )
        _wait_groups_exit(still_alive, post_kill_wait)
    return [child for child, handle in unresolved if process_group.groups_alive(handle)]


def _emit_orphan_event(
    log: Callable[[dict[str, object]], None] | None,
    event: str,
    child: ActiveChild,
    *,
    reason: str | None = None,
) -> None:
    if log is None:
        return
    payload: dict[str, object] = {
        "event": event,
        "job": child.job,
        "step": child.step,
        "pid": child.pid,
        "pgid": child.pgid,
    }
    if reason is not None:
        payload["reason"] = reason
    log(payload)


def cleanup_orphans(
    state_dir: Path,
    *,
    term_grace_secs: float = 5.0,
    log: Callable[[dict[str, object]], None] | None = None,
    read_processes: process_group.ProcessReader = processes,
) -> int:
    try:
        previous = load_state(state_dir)
    except ValueError as exc:
        if (state_dir / STATE_FILENAME).is_symlink():
            raise
        if log is not None:
            log({"event": "supervisor-state-corrupt", "error": str(exc)})
        return 0
    if previous is None or not previous.active:
        return 0

    pending: list[tuple[ActiveChild, process_group.CancelHandle]] = []
    unresolved: list[ActiveChild] = []
    for child in previous.active:
        if child.process_start is None or child.pid <= 0 or child.pgid <= 0:
            _emit_orphan_event(log, "supervisor-orphan-skipped", child, reason="unverified")
            continue
        handle = process_group.start_cancel(
            child.pgid,
            read_processes=read_processes,
            same_session_only=True,
            expected_start=child.process_start,
        )
        if not handle.signal_leader:
            if handle.groups is None:
                unresolved.append(child)
                _emit_orphan_event(
                    log,
                    "supervisor-orphan-skipped",
                    child,
                    reason="process-table-unavailable",
                )
            continue
        pending.append((child, handle))
        _emit_orphan_event(log, "supervisor-orphan-cancel", child)

    if pending:
        _wait_groups_exit(pending, term_grace_secs)
        for child in _kill_remaining_orphans(
            pending, term_grace_secs, read_processes=read_processes
        ):
            unresolved.append(child)
            _emit_orphan_event(
                log,
                "supervisor-orphan-skipped",
                child,
                reason="process-table-unavailable",
            )

    if unresolved:
        raise RuntimeError("cannot verify orphaned supervisor children: process table unavailable")

    return len(pending)
