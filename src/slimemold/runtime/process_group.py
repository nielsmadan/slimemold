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
from pathlib import Path
from typing import Protocol

from slimemold.runtime.self_exit import Process, processes

_IOPOL_TYPE_DISK = 0
_IOPOL_SCOPE_PROCESS = 0
_IOPOL_THROTTLE = 3
_LIBSYSTEM = "/usr/lib/libSystem.B.dylib"


class ProcessReader(Protocol):
    def __call__(self, *, timeout: float = ...) -> dict[int, Process]: ...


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


def signal_unreaped_group(pid: int, sig: signal.Signals) -> bool:
    if pid <= 0:
        return False
    try:
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
    except ChildProcessError:
        return False
    signal_group(pid, sig)
    return True


def other_descendant_groups(
    root: int, *, read_processes: ProcessReader = processes
) -> tuple[int, ...] | None:
    table = process_table(read_processes=read_processes)
    if table is None:
        return None
    return tuple(sorted(descendant_groups(root, table)))


def other_group_members_alive(
    pgid: int, *, read_processes: ProcessReader = processes
) -> bool | None:
    if pgid <= 0:
        return False
    table = process_table(read_processes=read_processes)
    if table is None:
        return None
    for pid in table:
        if pid <= 0 or pid == pgid:
            continue
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if os.getpgid(pid) == pgid:
                return True
    return False


def cancel_blocking(
    pgid: int,
    grace: float,
    *,
    read_processes: ProcessReader = processes,
) -> bool:
    table = process_table(read_processes=read_processes)
    if table is None:
        signal_group(pgid, signal.SIGTERM)
        if grace > 0:
            time.sleep(grace)
        signal_group(pgid, signal.SIGKILL)
        return False
    groups = descendant_groups(pgid, table)
    for group in groups:
        signal_group(group, signal.SIGTERM)
    signal_group(pgid, signal.SIGTERM)
    if grace > 0:
        time.sleep(grace)
    if not groups:
        signal_group(pgid, signal.SIGKILL)
        return True
    checked = process_table(read_processes=read_processes)
    if checked is None:
        signal_group(pgid, signal.SIGKILL)
        return False
    for group, previous in groups.items():
        current = checked.get(group)
        if current is None or current.start == previous.start:
            signal_group(group, signal.SIGKILL)
    signal_group(pgid, signal.SIGKILL)
    return True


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
