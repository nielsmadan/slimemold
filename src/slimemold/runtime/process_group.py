import contextlib
import ctypes
import errno
import os
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from slimemold.runtime.self_exit import Process, processes

_IOPOL_TYPE_DISK = 0
_IOPOL_SCOPE_PROCESS = 0
_IOPOL_THROTTLE = 3
_LIBSYSTEM = "/usr/lib/libSystem.B.dylib"


class ProcessReader(Protocol):
    def __call__(self, *, timeout: float = ...) -> dict[int, Process]: ...


@dataclass(frozen=True)
class CancelHandle:
    pgid: int
    expected_start: int | None
    groups: Mapping[int, Process] | None
    signal_leader: bool
    same_session_only: bool = False


def executable_identity(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def process_table(*, read_processes: ProcessReader = processes) -> dict[int, Process] | None:
    for timeout in (0.3, 0.6, 1.0):
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            if table := read_processes(timeout=timeout):
                return table
    return None


def descendant_groups(
    root: int, table: Mapping[int, Process], *, same_session_only: bool = False
) -> dict[int, Process]:
    root_sid: int | None = None
    if same_session_only:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            root_sid = os.getsid(root)
        if root_sid is None:
            root_sid = root

    parents: dict[int, list[int]] = {}
    for pid, proc in table.items():
        parents.setdefault(proc.parent, []).append(pid)
    groups: dict[int, Process] = {}
    seen = {root}
    pending = [pid for pid in parents.get(root, ()) if pid not in seen]
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        pending.extend(parents.get(pid, ()))
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if os.getpgid(pid) == pid and (not same_session_only or os.getsid(pid) == root_sid):
                groups[pid] = table[pid]
    return groups


def signal_group(pgid: int, sig: signal.Signals) -> None:
    if pgid <= 0:
        return
    # Darwin can return EPERM for a group containing only zombies.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def groups_alive(handle: CancelHandle) -> bool:
    groups: list[int] = []
    if handle.signal_leader:
        groups.append(handle.pgid)
    if handle.groups:
        groups.extend(handle.groups)
    for pgid in groups:
        if pgid <= 0:
            continue
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            return True
        return True
    return False


def _leader_matches(
    pgid: int,
    proc: Process,
    expected_start: int,
    same_session_only: bool,
) -> bool:
    if int(proc.start.timestamp()) != expected_start:
        return False
    if not same_session_only:
        return True
    try:
        sid = os.getsid(pgid)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return sid == pgid


def start_cancel(
    pgid: int,
    *,
    read_processes: ProcessReader = processes,
    same_session_only: bool = False,
    expected_start: int | None = None,
) -> CancelHandle:
    table = process_table(read_processes=read_processes)
    if table is None:
        if expected_start is not None:
            return CancelHandle(
                pgid=pgid,
                expected_start=expected_start,
                groups=None,
                signal_leader=False,
                same_session_only=same_session_only,
            )
        signal_group(pgid, signal.SIGTERM)
        return CancelHandle(
            pgid=pgid,
            expected_start=None,
            groups=None,
            signal_leader=True,
            same_session_only=same_session_only,
        )
    if expected_start is not None:
        proc = table.get(pgid)
        if proc is None or not _leader_matches(pgid, proc, expected_start, same_session_only):
            return CancelHandle(
                pgid=pgid,
                expected_start=expected_start,
                groups={},
                signal_leader=False,
                same_session_only=same_session_only,
            )
    groups = descendant_groups(pgid, table, same_session_only=same_session_only)
    for group in groups:
        signal_group(group, signal.SIGTERM)
    signal_group(pgid, signal.SIGTERM)
    return CancelHandle(
        pgid=pgid,
        expected_start=expected_start,
        groups=groups,
        signal_leader=True,
        same_session_only=same_session_only,
    )


def _kill_verified_leader(
    pgid: int,
    checked: Mapping[int, Process],
    expected_start: int | None,
    same_session_only: bool,
) -> None:
    if expected_start is None:
        signal_group(pgid, signal.SIGKILL)
        return
    current_leader = checked.get(pgid)
    if current_leader is None or _leader_matches(
        pgid, current_leader, expected_start, same_session_only
    ):
        signal_group(pgid, signal.SIGKILL)


def finish_cancel(
    pgid: int,
    handle: CancelHandle,
    *,
    read_processes: ProcessReader = processes,
    same_session_only: bool = False,
    expected_start: int | None = None,
) -> bool:
    if handle.pgid != pgid:
        raise ValueError(f"pgid {pgid} does not match CancelHandle {handle.pgid}")
    effective_expected = handle.expected_start if expected_start is None else expected_start
    effective_same_session = same_session_only or handle.same_session_only

    if not handle.signal_leader and not handle.groups:
        return handle.groups is not None

    if handle.groups is None:
        if handle.signal_leader and effective_expected is None:
            signal_group(pgid, signal.SIGKILL)
        return False

    if not handle.groups and effective_expected is None:
        if handle.signal_leader:
            signal_group(pgid, signal.SIGKILL)
        return True

    checked = process_table(read_processes=read_processes)
    if checked is None:
        if handle.signal_leader and effective_expected is None:
            signal_group(pgid, signal.SIGKILL)
        return False

    for group, previous in handle.groups.items():
        current = checked.get(group)
        # The group may outlive its leader, or the leader's PID may have been reused.
        if current is None or current.start == previous.start:
            signal_group(group, signal.SIGKILL)

    if handle.signal_leader:
        _kill_verified_leader(pgid, checked, effective_expected, effective_same_session)
    return True


def cancel_blocking(
    pgid: int,
    grace: float,
    *,
    read_processes: ProcessReader = processes,
    same_session_only: bool = False,
    expected_start: int | None = None,
) -> bool:
    handle = start_cancel(
        pgid,
        read_processes=read_processes,
        same_session_only=same_session_only,
        expected_start=expected_start,
    )
    if grace > 0 and (handle.signal_leader or handle.groups):
        time.sleep(grace)
    return finish_cancel(
        pgid,
        handle,
        read_processes=read_processes,
        same_session_only=same_session_only,
        expected_start=expected_start,
    )


def apply_low_priority(nice: int = 0, low_priority_io: bool = False) -> None:
    if nice < 0:
        raise ValueError("nice must be >= 0")
    if nice > 0 and os.getpriority(os.PRIO_PROCESS, 0) < nice:
        os.setpriority(os.PRIO_PROCESS, 0, nice)
    if low_priority_io and sys.platform == "darwin":
        setiopolicy = ctypes.CDLL(_LIBSYSTEM, use_errno=True).setiopolicy_np
        setiopolicy.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int)
        setiopolicy.restype = ctypes.c_int
        ctypes.set_errno(0)
        if setiopolicy(_IOPOL_TYPE_DISK, _IOPOL_SCOPE_PROCESS, _IOPOL_THROTTLE) != 0:
            err = ctypes.get_errno() or errno.EPERM
            raise OSError(err, os.strerror(err))
