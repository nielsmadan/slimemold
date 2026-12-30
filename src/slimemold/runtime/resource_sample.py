import ctypes
import errno
import os
import queue
import re
import resource
import struct
import sys
import threading
import time
from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from functools import cache
from typing import Literal, cast
from uuid import UUID

from slimemold.runtime.bounded_run import BoundedRunError, run_bounded

_PID_LIST_FDS = 1
_PID_TASK_ALL_INFO = 2
_PID_BSD_INFO = 3
_PID_BY_UID = 4
_CTL_KERN = 1
_KERN_PROC = 14
_KERN_PROC_PID = 1
_KINFO_PROC_SIZE = 648
_KINFO_STARTTIME_OFFSET = 0
_KINFO_PID_OFFSET = 40
_KINFO_UID_OFFSET = 420
_KINFO_PPID_OFFSET = 560
_FD_SOCKET = 2
_HOST_VM_INFO64 = 4
_MAX_PID = (1 << 31) - 1
_MAX_EXECUTABLE_PATH = 4_096
_MAX_PROCESS_SLOTS = 65_536
_MAX_DESCRIPTOR_SLOTS = 262_144
_PROCESS_BUDGET_SECONDS = 2
_MICROSECONDS = 1_000_000
_NANOSECONDS = 1_000_000_000
_PRESSURE = {1: "normal", 2: "warning", 4: "critical"}
_CORE_FOUNDATION = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_IMPORTANT_CAPACITY = "kCFURLVolumeAvailableCapacityForImportantUsageKey"
_CF_NUMBER_SINT64 = 4
_DISK_PROBE_SECONDS = 2.0
DEFAULT_DISK_PATH = "/"
_TOP_BINARY = "/usr/bin/top"
_MEMORY_TOP_LIMIT = 10
_MEMORY_TOP_TIMEOUT_SECONDS = 4.0
_MEMORY_TOP_MAX_BYTES = 65_536
_MEMORY_SIZE_PATTERN = re.compile(r"^(\d+(?:\.\d+)?)([BKMGT])[+-]?$", re.IGNORECASE)
_MEMORY_ROW_PATTERN = re.compile(r"^(\d+)[*+-]?\s+(.+?)\s+(\S+)\s+(\S+)$")
_MEMORY_UNITS = {
    "B": 1,
    "K": 1024,
    "M": 1024**2,
    "G": 1024**3,
    "T": 1024**4,
}


@dataclass(frozen=True, slots=True)
class ProcessReading:
    pid: int
    parent: int
    started_us: int
    cpu_ns: int
    rss_bytes: int
    name: str
    uid: int = -1
    executable: str | None = None


@dataclass(frozen=True, slots=True)
class MemoryProcessReading:
    pid: int
    name: str
    footprint_bytes: int
    compressed_bytes: int | None = None


type AvailableSource = Literal["macos_important", "statvfs"]


@dataclass(frozen=True, slots=True)
class DiskReading:
    path: str
    total_bytes: int
    free_bytes: int
    available_bytes: int
    available_source: AvailableSource
    available_known: bool = True


@dataclass(frozen=True, slots=True)
class Sample:
    boot: str
    at: int
    elapsed: float
    pressure: str
    processes: tuple[ProcessReading, ...]
    counters: dict[str, tuple[int, int]]
    issues: tuple[str, ...]
    compressed_bytes: int | None = None
    swap_used_bytes: int | None = None
    awake: float | None = None
    complete_uid: int | None = None
    memory_processes: tuple[MemoryProcessReading, ...] = ()
    disk: DiskReading | None = None


@dataclass(frozen=True, slots=True)
class DescriptorReading:
    open_fds: int
    sockets: int
    limit: int | None


class _FDInfo(ctypes.Structure):
    _fields_ = [("fd", ctypes.c_int32), ("kind", ctypes.c_uint32)]
    kind: int


class _BSDInfo(ctypes.Structure):
    _fields_ = [
        ("flags", ctypes.c_uint32),
        ("status", ctypes.c_uint32),
        ("exit_status", ctypes.c_uint32),
        ("pid", ctypes.c_uint32),
        ("parent", ctypes.c_uint32),
        ("uid", ctypes.c_uint32),
        ("gid", ctypes.c_uint32),
        ("real_uid", ctypes.c_uint32),
        ("real_gid", ctypes.c_uint32),
        ("saved_uid", ctypes.c_uint32),
        ("saved_gid", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32),
        ("command", ctypes.c_char * 16),
        ("registered_name", ctypes.c_char * 32),
        ("file_count", ctypes.c_uint32),
        ("group", ctypes.c_uint32),
        ("job_control_count", ctypes.c_uint32),
        ("tty_device", ctypes.c_uint32),
        ("tty_group", ctypes.c_uint32),
        ("nice", ctypes.c_int32),
        ("start_seconds", ctypes.c_uint64),
        ("start_microseconds", ctypes.c_uint64),
    ]
    pid: int
    parent: int
    uid: int
    command: bytes
    start_seconds: int
    start_microseconds: int


class _TaskInfo(ctypes.Structure):
    _fields_ = [
        ("virtual_size", ctypes.c_uint64),
        ("resident_size", ctypes.c_uint64),
        ("total_user", ctypes.c_uint64),
        ("total_system", ctypes.c_uint64),
        ("threads_user", ctypes.c_uint64),
        ("threads_system", ctypes.c_uint64),
        ("policy", ctypes.c_int32),
        ("faults", ctypes.c_int32),
        ("pageins", ctypes.c_int32),
        ("cow_faults", ctypes.c_int32),
        ("messages_sent", ctypes.c_int32),
        ("messages_received", ctypes.c_int32),
        ("mach_syscalls", ctypes.c_int32),
        ("unix_syscalls", ctypes.c_int32),
        ("context_switches", ctypes.c_int32),
        ("thread_count", ctypes.c_int32),
        ("running_thread_count", ctypes.c_int32),
        ("priority", ctypes.c_int32),
    ]
    resident_size: int
    total_user: int
    total_system: int


class _TaskAllInfo(ctypes.Structure):
    _fields_ = [("bsd", _BSDInfo), ("task", _TaskInfo)]
    bsd: _BSDInfo
    task: _TaskInfo


class _TimebaseInfo(ctypes.Structure):
    _fields_ = [("numerator", ctypes.c_uint32), ("denominator", ctypes.c_uint32)]
    numerator: int
    denominator: int


class _SwapUsage(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_uint64),
        ("available", ctypes.c_uint64),
        ("used", ctypes.c_uint64),
        ("page_size", ctypes.c_uint32),
        ("encrypted", ctypes.c_int32),
    ]
    used: int


class _VMStatisticsRev1(ctypes.Structure):
    _fields_ = [
        ("free", ctypes.c_uint32),
        ("active", ctypes.c_uint32),
        ("inactive", ctypes.c_uint32),
        ("wired", ctypes.c_uint32),
        ("zero_fill", ctypes.c_uint64),
        ("reactivations", ctypes.c_uint64),
        ("pageins", ctypes.c_uint64),
        ("pageouts", ctypes.c_uint64),
        ("faults", ctypes.c_uint64),
        ("cow_faults", ctypes.c_uint64),
        ("lookups", ctypes.c_uint64),
        ("hits", ctypes.c_uint64),
        ("purges", ctypes.c_uint64),
        ("purgeable", ctypes.c_uint32),
        ("speculative", ctypes.c_uint32),
        ("decompressions", ctypes.c_uint64),
        ("compressions", ctypes.c_uint64),
        ("swapins", ctypes.c_uint64),
        ("swapouts", ctypes.c_uint64),
        ("compressor_pages", ctypes.c_uint32),
        ("throttled", ctypes.c_uint32),
        ("external", ctypes.c_uint32),
        ("internal", ctypes.c_uint32),
        ("uncompressed_pages", ctypes.c_uint64),
    ]
    compressor_pages: int


@dataclass(frozen=True)
class _PidList:
    pids: tuple[int, ...]
    complete: bool


type _CType = type[
    ctypes.c_int
    | ctypes.c_long
    | ctypes.c_ubyte
    | ctypes.c_uint32
    | ctypes.c_uint64
    | ctypes.c_void_p
    | ctypes.c_char_p
    | ctypes.c_size_t
]


def _bind(
    library: ctypes.CDLL,
    name: str,
    argtypes: tuple[_CType, ...],
    restype: _CType = ctypes.c_int,
) -> Callable[..., int]:
    try:
        function = library[name]
    except AttributeError as exc:
        raise OSError(errno.ENOTSUP, f"{name} unavailable") from exc
    function.argtypes = argtypes
    function.restype = restype
    return cast(Callable[..., int], function)


class _Darwin:
    def __init__(self, library: ctypes.CDLL) -> None:
        self._library = library
        self._list_all = _bind(library, "proc_listallpids", (ctypes.c_void_p, ctypes.c_int))
        self._list_filtered = _bind(
            library,
            "proc_listpids",
            (ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int),
        )
        self._pid_info = _bind(
            library,
            "proc_pidinfo",
            (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int),
        )
        self._pid_path = _optional(
            lambda: _bind(library, "proc_pidpath", (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32))
        )
        self._sysctl = _bind(
            library,
            "sysctlbyname",
            (ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t),
        )
        self._sysctl_mib = _bind(
            library,
            "sysctl",
            (
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_size_t,
            ),
        )
        self._continuous = _bind(library, "mach_continuous_time", (), ctypes.c_uint64)
        self._absolute = _bind(library, "mach_absolute_time", (), ctypes.c_uint64)
        get_timebase = _bind(library, "mach_timebase_info", (ctypes.c_void_p,))
        timebase = _TimebaseInfo()
        if get_timebase(ctypes.byref(timebase)) != 0 or not (
            timebase.numerator and timebase.denominator
        ):
            raise OSError(errno.EIO, "Mach timebase unavailable")
        self._numerator = timebase.numerator
        self._denominator = timebase.denominator

    def _nanoseconds(self, ticks: int) -> int:
        return ticks * self._numerator // self._denominator

    def clocks(self) -> tuple[float, float]:
        awake = self._nanoseconds(self._absolute()) / _NANOSECONDS
        elapsed = self._nanoseconds(self._continuous()) / _NANOSECONDS
        return elapsed, awake

    def _read_sysctl(self, name: bytes, buffer: object, size: int) -> int:
        length = ctypes.c_size_t(size)
        if self._sysctl(name, buffer, ctypes.byref(length), None, 0) != 0:
            raise OSError(ctypes.get_errno() or errno.EIO, name.decode("ascii"))
        return length.value

    def boot(self) -> str:
        uuid = ctypes.create_string_buffer(37)
        size = self._read_sysctl(b"kern.bootsessionuuid", uuid, len(uuid))
        if size != len(uuid):
            raise OSError(errno.EIO, "invalid boot session UUID length")
        try:
            value = UUID(uuid.value.decode("ascii"))
        except ValueError as exc:
            raise OSError(errno.EIO, "invalid boot session UUID") from exc
        if value.int == 0:
            raise OSError(errno.EIO, "empty boot session UUID")
        return str(value)

    def counter(self, name: bytes) -> int:
        value = ctypes.c_int()
        size = self._read_sysctl(name, ctypes.byref(value), ctypes.sizeof(value))
        if size != ctypes.sizeof(value) or value.value < 0:
            raise OSError(errno.EIO, name.decode("ascii"))
        return value.value

    def swap_used(self) -> int:
        usage = _SwapUsage()
        size = self._read_sysctl(b"vm.swapusage", ctypes.byref(usage), ctypes.sizeof(usage))
        if size != ctypes.sizeof(usage):
            raise OSError(errno.EIO, "invalid swap usage size")
        return usage.used

    def compressed(self) -> int:
        library = self._library
        host_self = _bind(library, "mach_host_self", (), ctypes.c_uint32)
        statistics = _bind(
            library,
            "host_statistics64",
            (ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p),
        )
        page_size = _bind(library, "host_page_size", (ctypes.c_uint32, ctypes.c_void_p))
        deallocate = _bind(library, "mach_port_deallocate", (ctypes.c_uint32, ctypes.c_uint32))
        try:
            task = ctypes.c_uint32.in_dll(library, "mach_task_self_").value
        except ValueError as exc:
            raise OSError(errno.ENOTSUP, "Mach task port unavailable") from exc
        stats = _VMStatisticsRev1()
        word_count = ctypes.sizeof(stats) // ctypes.sizeof(ctypes.c_int)
        words = ctypes.c_uint32(word_count)
        page_bytes = ctypes.c_size_t()
        host = host_self()
        if not host:
            raise OSError(errno.EIO, "Mach host port unavailable")
        try:
            status = statistics(host, _HOST_VM_INFO64, ctypes.byref(stats), ctypes.byref(words))
            if status != 0 or words.value != word_count:
                raise OSError(errno.EIO, "Mach memory statistics unavailable")
            if page_size(host, ctypes.byref(page_bytes)) != 0 or not page_bytes.value:
                raise OSError(errno.EIO, "Mach page size unavailable")
            return stats.compressor_pages * page_bytes.value
        finally:
            deallocate(task, host)

    def _list_uid(self, uid: int, buffer: object, size: int) -> int:
        length = self._list_filtered(_PID_BY_UID, uid, buffer, size)
        if length < 0:
            return length
        count, remainder = divmod(length, ctypes.sizeof(ctypes.c_int))
        if remainder:
            raise OSError(errno.EIO, "invalid process list size")
        return count

    def pids(self, uid: int | None = None) -> _PidList:
        def list_pids(buffer: object, size: int) -> int:
            if uid is None:
                return self._list_all(buffer, size)
            return self._list_uid(uid, buffer, size)

        estimate = list_pids(None, 0)
        if estimate <= 0:
            raise OSError(ctypes.get_errno() or errno.EIO, "process list unavailable")
        capacity = min(estimate + 32, _MAX_PROCESS_SLOTS)
        while True:
            buffer = (ctypes.c_int * capacity)()
            count = list_pids(buffer, ctypes.sizeof(buffer))
            if not 0 < count <= capacity:
                raise OSError(ctypes.get_errno() or errno.EIO, "process list unavailable")
            if count < capacity or capacity == _MAX_PROCESS_SLOTS:
                pids = tuple(buffer[:count])
                unique_pids = tuple(dict.fromkeys(pid for pid in pids if pid >= 0))
                return _PidList(unique_pids, count < capacity and len(unique_pids) == count)
            capacity = min(capacity * 2, _MAX_PROCESS_SLOTS)

    def _executable(self, pid: int, bsd: _BSDInfo) -> str | None:
        if self._pid_path is None:
            return None
        path = ctypes.create_string_buffer(_MAX_EXECUTABLE_PATH)
        length = self._pid_path(pid, path, len(path))
        raw = path.value
        if not (0 < length == len(raw) < len(path) - 1 and raw.startswith(b"/")):
            return None
        try:
            basename = raw.rsplit(b"/", 1)[-1].decode("utf-8")
        except UnicodeDecodeError:
            return None
        if not basename.isprintable() or basename in ("", ".", ".."):
            return None
        current = _BSDInfo()
        size = self._pid_info(pid, _PID_BSD_INFO, 0, ctypes.byref(current), ctypes.sizeof(current))
        if (
            size != ctypes.sizeof(current)
            or current.pid != pid
            or current.start_seconds != bsd.start_seconds
            or current.start_microseconds != bsd.start_microseconds
            or current.uid != bsd.uid
            or current.command != bsd.command
        ):
            return None
        return basename

    def process(self, pid: int) -> ProcessReading:
        if not 0 < pid <= _MAX_PID:
            raise OSError(errno.EINVAL, "invalid process ID")
        data = _TaskAllInfo()
        ctypes.set_errno(0)
        count = self._pid_info(pid, _PID_TASK_ALL_INFO, 0, ctypes.byref(data), ctypes.sizeof(data))
        if count == 0:
            raise OSError(ctypes.get_errno() or errno.EIO, "process information unavailable")
        bsd = data.bsd
        if (
            count != ctypes.sizeof(data)
            or bsd.pid != pid
            or bsd.start_seconds == 0
            or bsd.start_microseconds >= _MICROSECONDS
        ):
            raise OSError(errno.EIO, "invalid process information")
        command = bsd.command.rsplit(b"/", 1)[-1].decode("utf-8", errors="replace")
        name = "".join(character if character.isprintable() else "?" for character in command)
        return ProcessReading(
            pid,
            bsd.parent,
            bsd.start_seconds * _MICROSECONDS + bsd.start_microseconds,
            self._nanoseconds(data.task.total_user + data.task.total_system),
            data.task.resident_size,
            name,
            bsd.uid,
            self._executable(pid, bsd),
        )

    def process_basic(self, pid: int) -> ProcessReading:
        if not 0 < pid <= _MAX_PID:
            raise OSError(errno.EINVAL, "invalid process ID")
        mib = (ctypes.c_int * 4)(_CTL_KERN, _KERN_PROC, _KERN_PROC_PID, pid)
        buf = (ctypes.c_char * _KINFO_PROC_SIZE)()
        size = ctypes.c_size_t(_KINFO_PROC_SIZE)
        ctypes.set_errno(0)
        if self._sysctl_mib(mib, 4, buf, ctypes.byref(size), None, 0) != 0:
            raise OSError(ctypes.get_errno() or errno.EIO, "process information unavailable")
        if size.value == 0:
            raise ProcessLookupError(errno.ESRCH, "process not found")
        if size.value != _KINFO_PROC_SIZE:
            raise OSError(errno.EIO, "invalid process information")
        raw = bytes(buf)
        started_sec, started_usec = struct.unpack_from("<qi", raw, _KINFO_STARTTIME_OFFSET)
        (found_pid,) = struct.unpack_from("<i", raw, _KINFO_PID_OFFSET)
        (uid,) = struct.unpack_from("<I", raw, _KINFO_UID_OFFSET)
        (parent,) = struct.unpack_from("<i", raw, _KINFO_PPID_OFFSET)
        if found_pid != pid or started_sec <= 0 or not 0 <= started_usec < _MICROSECONDS:
            raise OSError(errno.EIO, "invalid process information")
        return ProcessReading(
            pid,
            parent,
            started_sec * _MICROSECONDS + started_usec,
            0,
            0,
            "",
            uid,
        )

    def descriptors(self, pid: int) -> tuple[int, int]:
        entry_size = ctypes.sizeof(_FDInfo)
        ctypes.set_errno(0)
        size = self._pid_info(pid, _PID_LIST_FDS, 0, None, 0)
        estimate, remainder = divmod(size, entry_size)
        if estimate <= 0 or remainder:
            raise OSError(ctypes.get_errno() or errno.EIO, "descriptor list unavailable")
        capacity = min(estimate, _MAX_DESCRIPTOR_SLOTS)
        while True:
            buffer = (_FDInfo * capacity)()
            ctypes.set_errno(0)
            size = self._pid_info(pid, _PID_LIST_FDS, 0, buffer, ctypes.sizeof(buffer))
            if size == 0 and (error := ctypes.get_errno()):
                raise OSError(error, "descriptor list unavailable")
            count, remainder = divmod(size, entry_size)
            if not 0 <= count <= capacity or remainder:
                raise OSError(errno.EIO, "invalid descriptor list size")
            if count < capacity:
                return count, sum(buffer[index].kind == _FD_SOCKET for index in range(count))
            if capacity == _MAX_DESCRIPTOR_SLOTS:
                raise OSError(errno.EOVERFLOW, "descriptor list exceeds sampling capacity")
            capacity = min(capacity * 2, _MAX_DESCRIPTOR_SLOTS)

    def memory_processes(self) -> tuple[MemoryProcessReading, ...]:
        try:
            result = run_bounded(
                (
                    _TOP_BINARY,
                    "-l",
                    "1",
                    "-o",
                    "mem",
                    "-n",
                    str(_MEMORY_TOP_LIMIT),
                    "-stats",
                    "pid,command,mem,cmprs",
                ),
                env={"LC_ALL": "C"},
                timeout_seconds=_MEMORY_TOP_TIMEOUT_SECONDS,
                max_stdout_bytes=_MEMORY_TOP_MAX_BYTES,
                max_stderr_bytes=4_096,
            )
        except BoundedRunError as exc:
            raise OSError(errno.EIO, str(exc)) from exc
        if result.returncode != 0:
            raise OSError(errno.EIO, f"top exited with status {result.returncode}")
        return parse_top_memory(result.stdout.decode("utf-8", errors="replace"))


def _parse_memory_size(token: str) -> int | None:
    match = _MEMORY_SIZE_PATTERN.fullmatch(token)
    if match is None:
        return None
    raw_value, unit = match.groups()
    scale = _MEMORY_UNITS[unit.upper()]
    if "." in raw_value:
        return round(float(raw_value) * scale)
    return int(raw_value) * scale


def parse_top_memory(output: str) -> tuple[MemoryProcessReading, ...]:
    lines = output.splitlines()
    header_index = next(
        (
            index
            for index, line in enumerate(lines)
            if line.split() == ["PID", "COMMAND", "MEM", "CMPRS"]
        ),
        None,
    )
    if header_index is None:
        raise OSError(errno.EIO, "top memory header unavailable")
    rows: list[MemoryProcessReading] = []
    for line in lines[header_index + 1 :]:
        stripped = line.strip()
        if not stripped:
            continue
        match = _MEMORY_ROW_PATTERN.fullmatch(stripped)
        if match is None:
            raise OSError(errno.EIO, "invalid top memory row")
        raw_pid, raw_name, raw_mem, raw_cmprs = match.groups()
        pid = int(raw_pid)
        if pid > _MAX_PID:
            raise OSError(errno.EIO, "invalid top process ID")
        footprint = _parse_memory_size(raw_mem)
        if footprint is None:
            raise OSError(errno.EIO, "invalid top memory size")
        compressed: int | None
        if raw_cmprs in ("-", "N/A"):
            compressed = None
        else:
            compressed = _parse_memory_size(raw_cmprs)
            if compressed is None:
                raise OSError(errno.EIO, "invalid top compressed memory size")
        name = "".join(character if character.isprintable() else "?" for character in raw_name)
        rows.append(MemoryProcessReading(pid, name, footprint, compressed))
        if len(rows) >= _MEMORY_TOP_LIMIT:
            break
    if not rows:
        raise OSError(errno.EIO, "top memory output has no processes")
    return tuple(rows)


@cache
def _darwin() -> _Darwin:
    if sys.platform != "darwin":
        raise OSError(errno.ENOTSUP, "resource sampling requires macOS")
    return _Darwin(ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True))


def _important_capacity(path: str) -> int | None:
    pointer = ctypes.c_void_p
    library = ctypes.CDLL(_CORE_FOUNDATION)
    create = _bind(
        library,
        "CFURLCreateFromFileSystemRepresentation",
        (pointer, ctypes.c_char_p, ctypes.c_long, ctypes.c_ubyte),
        pointer,
    )
    copy = _bind(
        library,
        "CFURLCopyResourcePropertyForKey",
        (pointer, pointer, pointer, pointer),
        ctypes.c_ubyte,
    )
    number = _bind(library, "CFNumberGetValue", (pointer, ctypes.c_long, pointer), ctypes.c_ubyte)
    release = _bind(library, "CFRelease", (pointer,))
    try:
        key = pointer.in_dll(library, _IMPORTANT_CAPACITY)
    except ValueError as exc:
        raise OSError(errno.ENOTSUP, f"{_IMPORTANT_CAPACITY} unavailable") from exc
    raw = os.fsencode(path)
    url = create(None, raw, len(raw), int(os.path.isdir(path)))
    if not url:
        return None
    try:
        found = pointer()
        if not copy(url, key, ctypes.byref(found), None) or not found.value:
            return None
        try:
            value = ctypes.c_int64()
            converted = number(found, _CF_NUMBER_SINT64, ctypes.byref(value))
            return value.value if converted else None
        finally:
            release(found)
    finally:
        release(url)


def _within[T](seconds: float, probe: Callable[[], T]) -> T:
    # A signal handler cannot interrupt a blocked native call, so the caller stops waiting instead.
    results: queue.SimpleQueue[T | OSError] = queue.SimpleQueue()

    def work() -> None:
        try:
            results.put(probe())
        except OSError as exc:
            results.put(exc)

    threading.Thread(target=work, daemon=True).start()
    try:
        result = results.get(timeout=seconds)
    except queue.Empty as exc:
        raise TimeoutError(errno.ETIMEDOUT, "disk probe exceeded its deadline") from exc
    if isinstance(result, OSError):
        raise result
    return result


def _volume(path: str) -> tuple[str, int, int]:
    resolved = os.path.realpath(path)
    usage = os.statvfs(resolved)
    return resolved, usage.f_blocks * usage.f_frsize, usage.f_bavail * usage.f_frsize


def read_disk(path: str = DEFAULT_DISK_PATH) -> DiskReading:
    resolved, total, free = _within(_DISK_PROBE_SECONDS, lambda: _volume(path))
    if total <= 0:
        raise OSError(errno.EIO, "volume reports no capacity", path)
    if sys.platform != "darwin":
        return DiskReading(path, total, free, free, "statvfs")
    important = _optional(
        lambda: _within(_DISK_PROBE_SECONDS, lambda: _important_capacity(resolved))
    )
    if not important or important > total:
        return DiskReading(path, total, free, free, "statvfs", available_known=False)
    if important < free:
        return DiskReading(path, total, free, free, "statvfs")
    return DiskReading(path, total, free, important, "macos_important")


def boot_identity() -> str:
    return _darwin().boot()


def boot_clocks() -> tuple[float, float]:
    return _darwin().clocks()


def read_process(pid: int) -> ProcessReading:
    return _darwin().process(pid)


def read_process_identity(pid: int) -> ProcessReading:
    try:
        return read_process(pid)
    except PermissionError:
        return _darwin().process_basic(pid)


def _optional[T](probe: Callable[[], T]) -> T | None:
    try:
        return probe()
    except OSError:
        return None


def _descriptor_limit(native: _Darwin, pid: int) -> int | None:
    if pid != os.getpid():
        return None
    kernel_ceiling = _optional(lambda: native.counter(b"kern.maxfilesperproc"))
    limits = _optional(lambda: resource.getrlimit(resource.RLIMIT_NOFILE))
    if not kernel_ceiling or limits is None:
        return None
    soft_limit, _ = limits
    return (
        kernel_ceiling if soft_limit == resource.RLIM_INFINITY else min(soft_limit, kernel_ceiling)
    )


def inspect_descriptors(boot: str, pid: int, started_us: int) -> DescriptorReading:
    native = _darwin()
    if native.boot() != boot or native.process(pid).started_us != started_us:
        raise OSError(errno.ESTALE, "process lifetime changed")
    open_fds, sockets = native.descriptors(pid)
    limit = _descriptor_limit(native, pid)
    if native.process(pid).started_us != started_us:
        raise OSError(errno.ESTALE, "process lifetime changed")
    return DescriptorReading(open_fds, sockets, limit)


def _processes(
    native: _Darwin, whole: _PidList | None, local: _PidList | None
) -> tuple[dict[int, ProcessReading], set[int]]:
    whole_pids = whole.pids if whole is not None else ()
    local_pids = local.pids if local is not None else ()
    pids = dict.fromkeys(pid for pid in (*local_pids, *whole_pids) if pid > 0)
    deadline = time.monotonic() + _PROCESS_BUDGET_SECONDS
    observed: dict[int, ProcessReading] = {}
    vanished: set[int] = set()
    for pid in pids:
        if time.monotonic() >= deadline:
            break
        try:
            observed[pid] = native.process(pid)
        except OSError as exc:
            if exc.errno == errno.ESRCH:
                vanished.add(pid)
            continue
    return observed, vanished


def _covers_uid(
    local: _PidList | None,
    observed: Mapping[int, ProcessReading],
    vanished: AbstractSet[int],
    uid: int,
    own_pid: int,
) -> bool:
    return (
        local is not None
        and local.complete
        and own_pid in local.pids
        and own_pid in observed
        and all(
            (pid in observed and observed[pid].uid == uid) or pid in vanished for pid in local.pids
        )
    )


def _counter_pair(observed: int | None, ceiling: int | None) -> tuple[int, int] | None:
    if observed is None or ceiling is None or ceiling <= 0:
        return None
    return observed, ceiling


def _disk_sample(path: str) -> tuple[DiskReading | None, tuple[str, ...]]:
    disk = _optional(lambda: read_disk(path))
    if disk is None:
        return None, ("disk_unavailable",)
    return disk, () if disk.available_known else ("disk_available_unknown",)


def collect(disk_path: str | None = None) -> Sample:
    native = _darwin()
    at = int(time.time())
    elapsed, awake = native.clocks()
    boot = native.boot()
    uid = os.geteuid()
    issues = ["sockets_unavailable", "process_descriptors_unavailable"]

    local = _optional(lambda: native.pids(uid))
    whole = _optional(native.pids)
    observed, vanished = _processes(native, whole, local)
    if whole is None:
        issues.append("process_inventory_unavailable")
    elif not whole.complete or any(pid > 0 and pid not in observed for pid in whole.pids):
        issues.append("process_inventory_partial")
    complete_uid = uid if _covers_uid(local, observed, vanished, uid, os.getpid()) else None
    if local is None:
        issues.append("local_inventory_unavailable")
    elif complete_uid is None:
        issues.append("local_inventory_partial")

    def read_counter(name: bytes) -> int | None:
        return _optional(lambda: native.counter(name))

    pairs = {
        "process_slots": _counter_pair(
            len(whole.pids) if whole is not None and whole.complete else None,
            read_counter(b"kern.maxproc"),
        ),
        "file_entries": _counter_pair(
            read_counter(b"kern.num_files"), read_counter(b"kern.maxfiles")
        ),
    }
    counters = {name: pair for name, pair in pairs.items() if pair is not None}
    issues.extend(f"{name}_unavailable" for name, pair in pairs.items() if pair is None)
    pressure = _PRESSURE.get(read_counter(b"kern.memorystatus_vm_pressure_level") or 0, "unknown")
    if pressure == "unknown":
        issues.append("pressure_unavailable")
    compressed_bytes = _optional(native.compressed)
    if compressed_bytes is None:
        issues.append("compression_unavailable")
    swap_used_bytes = _optional(native.swap_used)
    if swap_used_bytes is None:
        issues.append("swap_unavailable")
    memory_processes: tuple[MemoryProcessReading, ...] = ()
    if pressure in ("warning", "critical"):
        observed_memory = _optional(native.memory_processes)
        if observed_memory is None:
            issues.append("memory_processes_unavailable")
        else:
            memory_processes = observed_memory
    disk, disk_issues = _disk_sample(disk_path) if disk_path is not None else (None, ())
    issues.extend(disk_issues)
    return Sample(
        boot,
        at,
        elapsed,
        pressure,
        tuple(observed.values()),
        counters,
        tuple(issues),
        compressed_bytes=compressed_bytes,
        swap_used_bytes=swap_used_bytes,
        awake=awake,
        complete_uid=complete_uid,
        memory_processes=memory_processes,
        disk=disk,
    )
