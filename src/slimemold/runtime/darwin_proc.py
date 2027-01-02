import ctypes
import errno
import struct
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import cast

CTL_KERN = 1
KERN_PROC = 14
KERN_PROC_ALL = 0
KERN_PROC_PID = 1
KERN_PROCARGS2 = 49
KINFO_PROC_SIZE = 648
KINFO_STARTTIME_OFFSET = 0
KINFO_STAT_OFFSET = 36
KINFO_PID_OFFSET = 40
KINFO_COMM_OFFSET = 243
KINFO_COMM_SIZE = 16
KINFO_PPID_OFFSET = 560
KINFO_PGID_OFFSET = 564
SZOMB = 5
MAX_PID = (1 << 31) - 1
MAX_PATH = 4_096
MAX_BUFFER = 64 * 1024 * 1024
MAX_ARGC = 16_384
_MICROSECONDS = 1_000_000
_ARGC_BYTES = 4
_TABLE_HEADROOM = 64 * KINFO_PROC_SIZE
_ARGS_HEADROOM = 4_096
_MAX_RETRIES = 4


@dataclass(frozen=True, slots=True)
class ProcessInfo:
    pid: int
    parent: int
    group: int
    started_at: int
    comm: str
    zombie: bool = False


class _DarwinLibs:
    def __init__(self) -> None:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        sysctl = libc.sysctl
        sysctl.argtypes = (
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        )
        sysctl.restype = ctypes.c_int
        pidpath = libproc.proc_pidpath
        pidpath.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
        pidpath.restype = ctypes.c_int
        self.sysctl = cast(Callable[..., int], sysctl)
        self.pidpath = cast(Callable[..., int], pidpath)


@cache
def _libs() -> _DarwinLibs:
    return _DarwinLibs()


def _check_pid(pid: int) -> None:
    if not 0 < pid <= MAX_PID:
        raise ValueError(f"invalid process ID: {pid}")


def parse_kinfo_proc(raw: bytes) -> ProcessInfo:
    if len(raw) != KINFO_PROC_SIZE:
        raise OSError(errno.EIO, "invalid process entry size")
    started_sec, started_usec = struct.unpack_from("<qi", raw, KINFO_STARTTIME_OFFSET)
    zombie = raw[KINFO_STAT_OFFSET] == SZOMB
    (pid,) = struct.unpack_from("<i", raw, KINFO_PID_OFFSET)
    (parent,) = struct.unpack_from("<i", raw, KINFO_PPID_OFFSET)
    (group,) = struct.unpack_from("<i", raw, KINFO_PGID_OFFSET)
    if (
        pid < 0
        or parent < 0
        or group < 0
        or started_sec < 0
        or not 0 <= started_usec < _MICROSECONDS
    ):
        raise OSError(errno.EIO, "invalid process entry")
    comm_field = raw[KINFO_COMM_OFFSET : KINFO_COMM_OFFSET + KINFO_COMM_SIZE]
    comm = comm_field.split(b"\0", 1)[0].decode("utf-8", errors="replace")
    return ProcessInfo(pid, parent, group, started_sec, comm, zombie=zombie)


def parse_kinfo_table(raw: bytes) -> list[ProcessInfo]:
    if len(raw) % KINFO_PROC_SIZE != 0:
        raise OSError(errno.EIO, "invalid process table size")
    return [
        parse_kinfo_proc(raw[offset : offset + KINFO_PROC_SIZE])
        for offset in range(0, len(raw), KINFO_PROC_SIZE)
    ]


def parse_procargs2_argv(
    raw: bytes, *, errors: str = "strict", limit: int | None = None
) -> tuple[str, ...]:
    if len(raw) < _ARGC_BYTES:
        raise ValueError("process arguments buffer is too short")
    (argc,) = struct.unpack_from("<i", raw, 0)
    if not 0 < argc <= MAX_ARGC:
        raise ValueError("invalid argument count")
    exec_end = raw.find(b"\0", _ARGC_BYTES)
    if exec_end < _ARGC_BYTES:
        raise ValueError("missing executable path terminator")
    index = exec_end
    while index < len(raw) and raw[index] == 0:
        index += 1
    count = argc if limit is None else min(argc, max(limit, 0))
    args: list[str] = []
    for _ in range(count):
        end = raw.find(b"\0", index)
        if end < index:
            raise ValueError("truncated argument vector")
        try:
            args.append(raw[index:end].decode("utf-8", errors=errors))
        except UnicodeDecodeError:
            raise ValueError("invalid process argument encoding") from None
        index = end + 1
    return tuple(args)


def _sysctl_read(mib: object, count: int, headroom: int, label: str) -> bytes:
    sysctl = _libs().sysctl
    size = ctypes.c_size_t(0)
    ctypes.set_errno(0)
    if sysctl(mib, count, None, ctypes.byref(size), None, 0) != 0:
        raise OSError(ctypes.get_errno() or errno.EIO, label)
    if size.value <= 0:
        raise OSError(errno.EIO, label)
    if size.value > MAX_BUFFER:
        raise OSError(errno.E2BIG, label)
    capacity = min(size.value + headroom, MAX_BUFFER)
    for attempt in range(_MAX_RETRIES):
        buffer = (ctypes.c_char * capacity)()
        actual = ctypes.c_size_t(capacity)
        ctypes.set_errno(0)
        if sysctl(mib, count, buffer, ctypes.byref(actual), None, 0) == 0:
            if actual.value <= 0:
                raise OSError(errno.EIO, label)
            try:
                return ctypes.string_at(buffer, actual.value)
            finally:
                del buffer
        err = ctypes.get_errno()
        if err != errno.ENOMEM or capacity == MAX_BUFFER or attempt == _MAX_RETRIES - 1:
            raise OSError(err or errno.EIO, label)
        capacity = min(capacity * 2, MAX_BUFFER)
    raise OSError(errno.ENOMEM, label)


def process_info(pid: int) -> ProcessInfo:
    _check_pid(pid)
    mib = (ctypes.c_int * 4)(CTL_KERN, KERN_PROC, KERN_PROC_PID, pid)
    buffer = (ctypes.c_char * KINFO_PROC_SIZE)()
    size = ctypes.c_size_t(KINFO_PROC_SIZE)
    ctypes.set_errno(0)
    if _libs().sysctl(mib, 4, buffer, ctypes.byref(size), None, 0) != 0:
        raise OSError(ctypes.get_errno() or errno.EIO, "process information unavailable")
    if size.value == 0:
        raise ProcessLookupError(errno.ESRCH, "process not found")
    return parse_kinfo_proc(ctypes.string_at(buffer, size.value))


def process_table() -> list[ProcessInfo]:
    mib = (ctypes.c_int * 3)(CTL_KERN, KERN_PROC, KERN_PROC_ALL)
    return parse_kinfo_table(_sysctl_read(mib, 3, _TABLE_HEADROOM, "process list unavailable"))


def executable_path(pid: int) -> str | None:
    if not 0 < pid <= MAX_PID:
        return None
    buffer = ctypes.create_string_buffer(MAX_PATH)
    length = int(_libs().pidpath(pid, buffer, len(buffer)))
    raw = buffer.value
    if not (0 < length == len(raw) < len(buffer) - 1 and raw.startswith(b"/")):
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def process_argv(pid: int, *, errors: str = "strict", limit: int | None = None) -> tuple[str, ...]:
    _check_pid(pid)
    mib = (ctypes.c_int * 3)(CTL_KERN, KERN_PROCARGS2, pid)
    raw = _sysctl_read(mib, 3, _ARGS_HEADROOM, "process arguments unavailable")
    try:
        return parse_procargs2_argv(raw, errors=errors, limit=limit)
    finally:
        del raw


def executable_name(info: ProcessInfo) -> str:
    if info.zombie:
        return "<defunct>"
    if info.pid <= 0:
        return info.comm
    try:
        argv = process_argv(info.pid, errors="replace", limit=1)
    except (OSError, ValueError):
        argv = ()
    if argv and argv[0]:
        return argv[0]
    return executable_path(info.pid) or info.comm
