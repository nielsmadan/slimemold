import datetime
import shutil
import struct
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from slimemold.runtime import darwin_proc


def _pack_kinfo(
    ids: tuple[int, int, int],
    started: tuple[int, int],
    comm: bytes,
    *,
    stat: int = 2,
) -> bytes:
    pid, parent, group = ids
    raw = bytearray(darwin_proc.KINFO_PROC_SIZE)
    struct.pack_into("<qi", raw, darwin_proc.KINFO_STARTTIME_OFFSET, *started)
    raw[darwin_proc.KINFO_STAT_OFFSET] = stat
    struct.pack_into("<i", raw, darwin_proc.KINFO_PID_OFFSET, pid)
    struct.pack_into("<i", raw, darwin_proc.KINFO_PPID_OFFSET, parent)
    struct.pack_into("<i", raw, darwin_proc.KINFO_PGID_OFFSET, group)
    raw[darwin_proc.KINFO_COMM_OFFSET : darwin_proc.KINFO_COMM_OFFSET + len(comm)] = comm
    return bytes(raw)


def _pack_procargs2(exec_path: bytes, argv: Sequence[bytes], extra: Sequence[bytes] = ()) -> bytes:
    parts = [struct.pack("<i", len(argv)), exec_path, b"\0\0\0"]
    for item in (*argv, *extra):
        parts.extend((item, b"\0"))
    return b"".join(parts)


def test_parse_kinfo_proc_and_table() -> None:
    first = _pack_kinfo((10, 1, 10), (1798850468, 123456), b"python3\0ignored")
    second = _pack_kinfo((20, 10, 10), (1798850469, 0), b"a" * 16)
    assert darwin_proc.parse_kinfo_proc(first) == darwin_proc.ProcessInfo(
        10, 1, 10, 1798850468, "python3"
    )
    assert darwin_proc.parse_kinfo_table(first + second) == [
        darwin_proc.ProcessInfo(10, 1, 10, 1798850468, "python3"),
        darwin_proc.ProcessInfo(20, 10, 10, 1798850469, "a" * 16),
    ]


@pytest.mark.parametrize(
    "raw",
    [
        b"short",
        _pack_kinfo((-1, 1, 1), (1, 0), b"x"),
        _pack_kinfo((1, -1, 1), (1, 0), b"x"),
        _pack_kinfo((1, 1, -1), (1, 0), b"x"),
        _pack_kinfo((1, 1, 1), (-1, 0), b"x"),
        _pack_kinfo((1, 1, 1), (1, 1_000_000), b"x"),
    ],
)
def test_parse_kinfo_proc_rejects_invalid_entries(raw: bytes) -> None:
    with pytest.raises(OSError):
        darwin_proc.parse_kinfo_proc(raw)


def test_parse_kinfo_table_rejects_partial_entry() -> None:
    with pytest.raises(OSError):
        darwin_proc.parse_kinfo_table(b"\0" * (darwin_proc.KINFO_PROC_SIZE + 1))


def test_parse_procargs2_argv_stops_after_arguments() -> None:
    raw = _pack_procargs2(
        b"/usr/bin/python3",
        [b"/usr/bin/python3", b"-I", b"-m", b"example"],
        [b"TRAILING=value"],
    )
    assert darwin_proc.parse_procargs2_argv(raw) == ("/usr/bin/python3", "-I", "-m", "example")
    assert darwin_proc.parse_procargs2_argv(raw, limit=1) == ("/usr/bin/python3",)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        struct.pack("<i", 0) + b"/bin/x\0",
        struct.pack("<i", darwin_proc.MAX_ARGC + 1) + b"/bin/x\0",
        struct.pack("<i", 1) + b"/bin/x",
        struct.pack("<i", 2) + b"/bin/x\0only-one\0",
        struct.pack("<i", 1) + b"/bin/x\0\xff\0",
    ],
)
def test_parse_procargs2_argv_rejects_malformed_buffers(raw: bytes) -> None:
    with pytest.raises(ValueError):
        darwin_proc.parse_procargs2_argv(raw)


def test_invalid_pid_is_refused() -> None:
    with pytest.raises(ValueError, match="invalid process ID"):
        darwin_proc.process_info(0)
    with pytest.raises(ValueError, match="invalid process ID"):
        darwin_proc.process_argv(-5)
    assert darwin_proc.executable_path(0) is None


def test_executable_name_falls_back_to_comm_for_pid_zero() -> None:
    info = darwin_proc.ProcessInfo(0, 0, 0, 1, "kernel_task")
    assert darwin_proc.executable_name(info) == "kernel_task"


def test_zombie_process_reports_defunct_name() -> None:
    raw = _pack_kinfo((42, 1, 42), (1798850468, 0), b"codex", stat=darwin_proc.SZOMB)
    info = darwin_proc.parse_kinfo_proc(raw)
    assert info.zombie is True
    assert darwin_proc.executable_name(info) == "<defunct>"


def test_invalid_utf8_argument_error_omits_argument_bytes() -> None:
    raw = struct.pack("<i", 1) + b"/bin/x\0opaque\xffbytes\0"
    with pytest.raises(ValueError, match=r"^invalid process argument encoding$") as exc_info:
        darwin_proc.parse_procargs2_argv(raw)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True


@pytest.mark.skipif(sys.platform != "darwin", reason="requires Darwin sysctl and libproc")
def test_darwin_process_reads_match_ps_for_own_process() -> None:
    script = "import time; time.sleep(15)"
    child = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.DEVNULL)
    try:
        ps = subprocess.run(
            ["/bin/ps", "-o", "pid=,ppid=,pgid=,lstart=", "-p", str(child.pid)],
            env={"LC_ALL": "C", "TZ": "UTC0"},
            capture_output=True,
            text=True,
            check=True,
            timeout=3,
        ).stdout.split()
        expected_pid, expected_ppid, expected_pgid = int(ps[0]), int(ps[1]), int(ps[2])
        expected_start = int(
            datetime.datetime.strptime(" ".join(ps[3:8]), "%a %b %d %H:%M:%S %Y")
            .replace(tzinfo=datetime.UTC)
            .timestamp()
        )
        expected_comm = subprocess.run(
            ["/bin/ps", "-o", "comm=", "-p", str(child.pid)],
            env={"LC_ALL": "C"},
            capture_output=True,
            text=True,
            check=True,
            timeout=3,
        ).stdout.strip()
        info = darwin_proc.process_info(child.pid)
        assert info.pid == expected_pid
        assert info.parent == expected_ppid
        assert info.group == expected_pgid
        assert info.started_at == expected_start
        table = {item.pid: item for item in darwin_proc.process_table()}
        assert table[child.pid] == info
        assert darwin_proc.executable_name(info) == expected_comm
        assert darwin_proc.process_argv(child.pid)[1:] == ("-c", script)
        path = darwin_proc.executable_path(child.pid)
        assert path is not None and Path(path).is_absolute()
    finally:
        child.terminate()
        child.wait(timeout=5)


@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("node") is None,
    reason="requires Node on Darwin",
)
def test_executable_name_preserves_retitled_process_name() -> None:
    dummy = subprocess.Popen(
        ["node", "-e", 'process.title = "pi"; setTimeout(() => {}, 15000)'],
        stdin=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5
        name = ""
        while time.monotonic() < deadline:
            name = darwin_proc.executable_name(darwin_proc.process_info(dummy.pid))
            if name == "pi":
                break
            time.sleep(0.05)
        assert name == "pi"
    finally:
        dummy.terminate()
        dummy.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires Darwin ctypes bindings")
def test_executable_path_returns_none_for_missing_process() -> None:
    assert darwin_proc.executable_path(darwin_proc.MAX_PID) is None
    with pytest.raises(ProcessLookupError):
        darwin_proc.process_info(darwin_proc.MAX_PID)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires Darwin sysctl")
def test_real_zombie_process_reports_defunct_name() -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 5
        info = darwin_proc.process_info(child.pid)
        while not info.zombie and time.monotonic() < deadline:
            time.sleep(0.02)
            info = darwin_proc.process_info(child.pid)
        assert info.zombie is True
        assert darwin_proc.executable_name(info) == "<defunct>"
    finally:
        child.wait(timeout=5)
