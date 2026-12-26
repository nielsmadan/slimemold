import ctypes
import errno
import os
import signal
import sys
from dataclasses import dataclass
from functools import cache
from typing import Literal

from slimemold.runtime import resource_sample

type CheckResult = Literal["live", "gone", "unavailable"]
type SignalResult = Literal["sent", "gone", "unavailable", "failed"]

_TASK_AUDIT_TOKEN = 15
_AUDIT_TOKEN_WORDS = 8
_UINT32_MAX = (1 << 32) - 1
_PID_MAX = (1 << 31) - 1


@dataclass(frozen=True)
class Lifetime:
    boot: str
    pid: int
    started_us: int
    uid: int
    version: int


class _AuditToken(ctypes.Structure):
    _fields_ = [("words", ctypes.c_uint32 * _AUDIT_TOKEN_WORDS)]


@dataclass(frozen=True)
class _KernelIdentity:
    token: _AuditToken
    pid: int
    euid: int
    ruid: int
    version: int


@cache
def _system() -> tuple[ctypes.CDLL, int]:
    if sys.platform != "darwin":
        raise OSError("Mach task audit tokens require macOS")
    library = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    library.task_name_for_pid.argtypes = [
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    library.task_name_for_pid.restype = ctypes.c_int
    library.task_info.argtypes = [
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(_AuditToken),
        ctypes.POINTER(ctypes.c_uint32),
    ]
    library.task_info.restype = ctypes.c_int
    library.mach_port_deallocate.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    library.mach_port_deallocate.restype = ctypes.c_int
    return library, ctypes.c_uint32.in_dll(library, "mach_task_self_").value


@cache
def _bsm() -> ctypes.CDLL:
    library = ctypes.CDLL("/usr/lib/libbsm.0.dylib")
    library.audit_token_to_pid.argtypes = [_AuditToken]
    library.audit_token_to_pid.restype = ctypes.c_int
    library.audit_token_to_euid.argtypes = [_AuditToken]
    library.audit_token_to_euid.restype = ctypes.c_uint32
    library.audit_token_to_ruid.argtypes = [_AuditToken]
    library.audit_token_to_ruid.restype = ctypes.c_uint32
    library.audit_token_to_pidversion.argtypes = [_AuditToken]
    library.audit_token_to_pidversion.restype = ctypes.c_int
    return library


def _read_audit_token(pid: int) -> _AuditToken | None:
    library, self_port = _system()
    port = ctypes.c_uint32()
    result = library.task_name_for_pid(self_port, pid, ctypes.byref(port))
    if result != 0 or port.value in (0, _UINT32_MAX):
        return None
    token = _AuditToken()
    count = ctypes.c_uint32(_AUDIT_TOKEN_WORDS)
    try:
        result = library.task_info(
            port, _TASK_AUDIT_TOKEN, ctypes.byref(token), ctypes.byref(count)
        )
    finally:
        library.mach_port_deallocate(self_port, port)
    return token if result == 0 and count.value == _AUDIT_TOKEN_WORDS else None


def _token_for_pid(pid: int) -> _KernelIdentity | None:
    try:
        token = _read_audit_token(pid)
        if token is None:
            return None
        bsm = _bsm()
        return _KernelIdentity(
            token,
            bsm.audit_token_to_pid(token),
            bsm.audit_token_to_euid(token),
            bsm.audit_token_to_ruid(token),
            ctypes.c_uint32(bsm.audit_token_to_pidversion(token)).value,
        )
    except (AttributeError, OSError, ValueError):
        return None


def _same_boot(boot: str) -> bool:
    try:
        return bool(boot) and resource_sample.boot_identity() == boot
    except OSError:
        return False


def _check_process(pid: int, started_us: int, uid: int) -> CheckResult:
    try:
        process = resource_sample.read_process(pid)
    except OSError as error:
        return "gone" if error.errno == errno.ESRCH else "unavailable"
    if process.pid != pid or process.started_us <= 0:
        return "unavailable"
    if process.started_us != started_us:
        return "gone"
    return "live" if process.uid == uid else "unavailable"


def _inspect(
    boot: str, pid: int, started_us: int, uid: int
) -> tuple[CheckResult, _KernelIdentity | None]:
    if (
        not all(type(value) is int for value in (pid, started_us, uid))
        or not 1 < pid <= _PID_MAX
        or started_us <= 0
        or not uid == os.getuid() == os.geteuid()
        or not _same_boot(boot)
    ):
        return "unavailable", None
    status = _check_process(pid, started_us, uid)
    if status != "live":
        return status, None
    observed = _token_for_pid(pid)
    status = _check_process(pid, started_us, uid)
    if status != "live":
        return status, None
    if (
        observed is None
        or observed.pid != pid
        or not observed.euid == observed.ruid == uid
        or not 0 < observed.version <= _UINT32_MAX
    ):
        return "unavailable", None
    return "live", observed


def _inspect_recorded(lifetime: Lifetime) -> tuple[CheckResult, _KernelIdentity | None]:
    if type(lifetime.version) is not int or not 0 < lifetime.version <= _UINT32_MAX:
        return "unavailable", None
    status, observed = _inspect(lifetime.boot, lifetime.pid, lifetime.started_us, lifetime.uid)
    if observed is not None and observed.version != lifetime.version:
        return "unavailable", None
    return status, observed


def observe(pid: int, *, boot: str, started_us: int, uid: int) -> Lifetime | None:
    _, observed = _inspect(boot, pid, started_us, uid)
    return Lifetime(boot, pid, started_us, uid, observed.version) if observed is not None else None


def check(lifetime: Lifetime) -> CheckResult:
    status, _ = _inspect_recorded(lifetime)
    return status


def _send(token: _AuditToken, signum: int) -> int:
    library, _ = _system()
    send = library.proc_signal_with_audittoken
    send.argtypes = [ctypes.POINTER(_AuditToken), ctypes.c_int]
    send.restype = ctypes.c_int
    return int(send(ctypes.byref(token), signum))


def signal_lifetime(lifetime: Lifetime, signum: int) -> SignalResult:
    if (
        not isinstance(signum, int)
        or signum not in (signal.SIGTERM, signal.SIGKILL)
        or lifetime.pid == os.getpid()
    ):
        return "unavailable"
    status, observed = _inspect_recorded(lifetime)
    if observed is None:
        return "gone" if status == "gone" else "unavailable"
    try:
        result = _send(observed.token, signum)
    except (AttributeError, OSError, ValueError):
        return "unavailable"
    if result == 0:
        return "sent"
    if result == errno.ESRCH:
        # An exec can invalidate the token while preserving the process start time.
        status = _check_process(lifetime.pid, lifetime.started_us, lifetime.uid)
        return "gone" if status == "gone" else "unavailable"
    return "failed"
