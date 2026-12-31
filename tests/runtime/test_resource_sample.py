import ctypes
import errno
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from slimemold.runtime import resource_sample as sampling
from slimemold.runtime.bounded_run import BoundedResult, BoundedTimeoutError

BOOT = "e074406b-4861-40cb-977d-11e2036e46ca"
RECORDED_TOP = (
    "Processes: 412 total, 3 running, 409 sleeping, 2100 threads\n"
    "2026/05/01 12:00:00\n"
    "Load Avg: 3.12, 2.85, 2.40\n"
    "CPU usage: 12.0% user, 4.0% sys, 84.0% idle\n"
    "PhysMem: 60G used (5G wired, 4G compressor), 4G unused.\n"
    "\n"
    "PID    COMMAND          MEM   CMPRS\n"
    "0      kernel_task      77G   0B   \n"
    "446    WindowServer     1536M 256M+\n"
    "9102*  Google Chrome He 512M+ 128M-\n"
    "9400-  Software Update  256K  -    \n"
    "9501   helper\x1bname     1.5G  N/A  \n"
)


DISK = sampling.DiskReading("/", 1_000, 100, 400, "macos_important")


@pytest.fixture
def native(monkeypatch: pytest.MonkeyPatch) -> Mock:
    native = Mock(spec=sampling._Darwin)
    native.boot.return_value = BOOT
    native.clocks.return_value = (1_234.75, 976.25)
    native.compressed.return_value = 32_768
    native.swap_used.return_value = 0
    native.memory_processes.return_value = ()
    monkeypatch.setattr(sampling, "_darwin", lambda: native)
    monkeypatch.setattr(sampling, "read_disk", lambda path: replace(DISK, path=path))
    return native


def test_native_process_uses_birth_microseconds_and_cumulative_mach_ticks() -> None:
    native = object.__new__(sampling._Darwin)
    native._numerator = 125
    native._denominator = 3
    native._pid_path = None

    def pid_info(pid: int, flavor: int, arg: int, dst: int, size: int) -> int:
        assert (pid, flavor, arg, size) == (624, 2, 0, 232)
        payload = bytearray(size)
        struct.pack_into("=III", payload, 12, 624, 42, 501)
        struct.pack_into("=16s32s", payload, 48, b"suite\x1b\xff", b"unused registered name")
        struct.pack_into("=QQ", payload, 120, 1_800_000_000, 703_589)
        struct.pack_into("=QQQQQQ", payload, 136, 99_999, 44_032, 110, 40, 8, 2)
        ctypes.memmove(dst, bytes(payload), size)
        return size

    native._pid_info = pid_info
    assert native.process(624) == sampling.ProcessReading(
        624, 42, 1_800_000_000_703_589, 6_250, 44_032, "suite?\ufffd", 501
    )


def executable_fixture(path: bytes, *, changed_start: bool = False) -> sampling._Darwin:
    native = object.__new__(sampling._Darwin)
    native._numerator = native._denominator = 1
    command = path.rsplit(b"/", 1)[-1][:16]

    def pid_info(pid: int, flavor: int, arg: int, dst: int, size: int) -> int:
        assert (pid, arg) == (624, 0)
        assert (flavor, size) in {(2, 232), (3, 136)}
        payload = bytearray(size)
        struct.pack_into("=III", payload, 12, 624, 42, 501)
        struct.pack_into("=16s", payload, 48, command)
        struct.pack_into(
            "=QQ", payload, 120, 1_800_000_000, 703_589 + (flavor == 3 and changed_start)
        )
        if flavor == 2:
            struct.pack_into("=QQQQ", payload, 136, 99_999, 44_032, 110, 40)
        ctypes.memmove(dst, bytes(payload), size)
        return size

    def pid_path(pid: int, dst: int, size: int) -> int:
        assert pid == 624
        data = path[: size - 1]
        ctypes.memmove(dst, data, len(data))
        return len(data)

    native._pid_info = pid_info
    native._pid_path = pid_path
    return native


@pytest.mark.parametrize("name", ["qemu-system-aarch64", "qemu-system-x86_64"])
def test_native_process_reads_full_executable_basename(name: str) -> None:
    native = executable_fixture(f"/example/share/{name}".encode())
    process = native.process(624)

    assert process.name == name[:16]
    assert process.executable == name


def test_native_process_keeps_original_reading_when_executable_races_pid_reuse() -> None:
    native = executable_fixture(b"/example/share/workload", changed_start=True)

    assert native.process(624) == sampling.ProcessReading(
        624, 42, 1_800_000_000_703_589, 150, 44_032, "workload", 501
    )


@pytest.mark.parametrize("path", [b"", b"runner", b"/runner\xff", b"/" + b"a" * 4_095])
def test_unusable_executable_paths_withhold_name_evidence(path: bytes) -> None:
    process = executable_fixture(path).process(624)

    assert process.started_us == 1_800_000_000_703_589
    assert process.cpu_ns == 150
    assert process.executable is None


@pytest.mark.parametrize(
    ("returned", "reported", "expected"),
    [(0, errno.ESRCH, errno.ESRCH), (0, 0, errno.EIO), (16, errno.ESRCH, errno.EIO)],
)
def test_native_pid_failure_distinguishes_gone_from_unusable(
    returned: int, reported: int, expected: int
) -> None:
    native = object.__new__(sampling._Darwin)

    def pid_info(*_arguments: object) -> int:
        if reported:
            ctypes.set_errno(reported)
        return returned

    native._pid_info = pid_info
    ctypes.set_errno(errno.ESRCH)
    with pytest.raises(OSError) as exc:
        native.process(624)

    assert exc.value.errno == expected


def test_native_uid_listing_converts_bytes_to_pids() -> None:
    native = object.__new__(sampling._Darwin)

    def list_pids(flavor: int, uid: int, dst: ctypes.Array[ctypes.c_int] | None, size: int) -> int:
        assert (flavor, uid) == (4, 501)
        if dst is None:
            assert size == 0
            return 320
        dst[0], dst[1] = 100, 200
        return 2 * ctypes.sizeof(ctypes.c_int)

    native._list_filtered = list_pids
    assert native.pids(501) == sampling._PidList((100, 200), True)


def test_collect_reports_host_gaps_with_complete_local_coverage(
    native: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: 1_800_000_001.2)
    uid, pid = os.geteuid(), os.getpid()
    own = sampling.ProcessReading(pid, 1, 200, 300, 400, "worker", uid)
    reader = sampling.ProcessReading(pid + 1, pid, 250, 8_000, 4_096, "suite", uid)
    native.pids.side_effect = [
        sampling._PidList((own.pid, reader.pid), True),
        sampling._PidList((0, own.pid, reader.pid, pid + 2, pid + 3), True),
    ]
    native.process.side_effect = [
        own,
        reader,
        PermissionError(errno.EPERM, "protected"),
        ProcessLookupError(errno.ESRCH, "exited"),
    ]
    native.counter.side_effect = {
        b"kern.maxproc": 600,
        b"kern.num_files": 55,
        b"kern.maxfiles": 200,
        b"kern.memorystatus_vm_pressure_level": 4,
    }.__getitem__

    sample = sampling.collect("/")

    assert sample == sampling.Sample(
        BOOT,
        1_800_000_001,
        1_234.75,
        "critical",
        (own, reader),
        {"process_slots": (5, 600), "file_entries": (55, 200)},
        ("sockets_unavailable", "process_descriptors_unavailable", "process_inventory_partial"),
        32_768,
        0,
        976.25,
        uid,
        disk=DISK,
    )


def test_collect_keeps_host_limits_when_local_process_is_unavailable(native: Mock) -> None:
    uid, pid = os.geteuid(), os.getpid()
    own = sampling.ProcessReading(pid, 1, 200, 300, 400, "worker", uid)
    native.pids.return_value = sampling._PidList((pid, pid + 1), True)
    native.process.side_effect = [own, PermissionError(errno.EPERM, "protected")]
    native.counter.side_effect = [100, 55, 200, 2]

    sample = sampling.collect()

    assert sample.processes == (own,)
    assert sample.pressure == "warning"
    assert sample.complete_uid is None
    assert set(sample.issues) == {
        "process_inventory_partial",
        "local_inventory_partial",
        "sockets_unavailable",
        "process_descriptors_unavailable",
    }
    assert sample.counters == {"process_slots": (2, 100), "file_entries": (55, 200)}


def test_truncated_host_list_retains_processes_but_has_no_slot_ratio(native: Mock) -> None:
    uid, pid = os.geteuid(), os.getpid()
    own = sampling.ProcessReading(pid, 1, 200, 300, 400, "worker", uid)
    native.pids.side_effect = [
        sampling._PidList((pid,), True),
        sampling._PidList((pid,), False),
    ]
    native.process.return_value = own
    native.counter.side_effect = [100, 55, 200, 1]

    sample = sampling.collect()

    assert sample.processes == (own,)
    assert sample.pressure == "normal"
    assert sample.complete_uid == uid
    assert "process_slots_unavailable" in sample.issues
    assert "process_inventory_partial" in sample.issues
    assert sample.counters == {"file_entries": (55, 200)}


def test_collect_keeps_local_inventory_and_swap_when_host_probes_fail(native: Mock) -> None:
    uid, pid = os.geteuid(), os.getpid()
    own = sampling.ProcessReading(pid, 1, 200, 300, 400, "worker", uid)
    failure = OSError(errno.ENOTSUP, "unavailable")
    native.pids.side_effect = [sampling._PidList((pid,), True), failure]
    native.process.return_value = own
    native.counter.side_effect = [450, failure, 200, 99]
    native.compressed.side_effect = failure

    sample = sampling.collect()

    assert sample.processes == (own,)
    assert sample.complete_uid == uid
    assert sample.counters == {}
    assert sample.pressure == "unknown"
    assert sample.compressed_bytes is None
    assert sample.swap_used_bytes == 0
    assert set(sample.issues) == {
        "process_inventory_unavailable",
        "process_slots_unavailable",
        "file_entries_unavailable",
        "pressure_unavailable",
        "compression_unavailable",
        "sockets_unavailable",
        "process_descriptors_unavailable",
    }


def test_native_descriptors_count_socket_descriptors() -> None:
    native = object.__new__(sampling._Darwin)

    def pid_info(pid: int, flavor: int, arg: int, dst: int | None, size: int) -> int:
        assert (pid, flavor, arg) == (624, 1, 0)
        if dst is None:
            assert size == 0
            return 80
        payload = struct.pack("=iIiIiI", 7, 2, 8, 1, 20, 2)
        ctypes.memmove(dst, payload, len(payload))
        return len(payload)

    native._pid_info = pid_info
    assert native.descriptors(624) == (3, 2)


def test_descriptor_reading_uses_stable_lifetime_and_keeps_unknown_limit(native: Mock) -> None:
    pid = os.getpid() + 1
    reading = sampling.ProcessReading(
        pid, 1, 1_800_000_000_654_321, 300, 400, "suite", os.geteuid()
    )
    native.process.return_value = reading
    native.descriptors.return_value = (30, 2)

    assert sampling.inspect_descriptors(
        BOOT, pid, reading.started_us
    ) == sampling.DescriptorReading(30, 2, None)
    assert native.process.call_count == 2
    native.descriptors.assert_called_once_with(pid)


def test_descriptor_reading_rejects_reuse_during_observation(native: Mock) -> None:
    pid = os.getpid() + 1
    reading = sampling.ProcessReading(
        pid, 1, 1_800_000_000_654_321, 300, 400, "suite", os.geteuid()
    )
    native.process.side_effect = [reading, replace(reading, started_us=reading.started_us + 1)]
    native.descriptors.return_value = (30, 2)

    with pytest.raises(OSError) as exc:
        sampling.inspect_descriptors(BOOT, pid, reading.started_us)

    assert exc.value.errno == errno.ESTALE


@pytest.mark.skipif(sys.platform != "darwin", reason="requires native macOS process APIs")
def test_native_collector_observes_an_owned_live_process_and_its_sockets() -> None:
    with subprocess.Popen(["/bin/sleep", "30"]) as child:
        try:
            snapshot = sampling.collect()
            observed = next(process for process in snapshot.processes if process.pid == child.pid)
            assert observed.executable == "sleep"
        finally:
            child.terminate()
    pid = os.getpid()
    current = next(process for process in snapshot.processes if process.pid == pid)
    assert current.uid == os.geteuid()
    assert current.parent == os.getppid()
    assert current.rss_bytes > 0
    assert sampling.boot_identity() == snapshot.boot
    assert snapshot.awake is not None and 0 < snapshot.awake <= snapshot.elapsed

    reading = sampling.inspect_descriptors(snapshot.boot, pid, current.started_us)
    with socket.socket() as first, socket.socket() as second:
        assert first.fileno() != second.fileno()
        with_sockets = sampling.inspect_descriptors(snapshot.boot, pid, current.started_us)

    assert with_sockets.open_fds >= reading.open_fds + 2
    assert with_sockets.sockets >= reading.sockets + 2


def test_vanished_local_pid_keeps_local_inventory_complete(native: Mock) -> None:
    uid, pid = os.geteuid(), os.getpid()
    own = sampling.ProcessReading(pid, 1, 200, 300, 400, "worker", uid)
    native.pids.side_effect = [
        sampling._PidList((pid, pid + 1), True),
        sampling._PidList((pid, pid + 1), True),
    ]
    native.process.side_effect = [own, ProcessLookupError(errno.ESRCH, "exited")]
    native.counter.side_effect = [100, 55, 200, 1]

    sample = sampling.collect()

    assert sample.processes == (own,)
    assert sample.complete_uid == uid
    assert "local_inventory_partial" not in sample.issues


def test_timeout_or_uid_change_keeps_local_inventory_partial(
    native: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    uid, pid = os.geteuid(), os.getpid()
    own = sampling.ProcessReading(pid, 1, 200, 300, 400, "worker", uid)
    native.pids.return_value = sampling._PidList((pid, pid + 1), True)
    native.process.side_effect = [
        own,
        sampling.ProcessReading(pid + 1, 1, 200, 0, 0, "other", uid + 1),
    ]
    native.counter.side_effect = [100, 55, 200, 1]

    reassigned = sampling.collect()
    assert reassigned.complete_uid is None
    assert "local_inventory_partial" in reassigned.issues

    ticks = iter([0.0, 0.0, float(sampling._PROCESS_BUDGET_SECONDS)])
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks))
    native.process.side_effect = [own]
    native.counter.side_effect = [100, 55, 200, 1]

    timed_out = sampling.collect()
    assert timed_out.complete_uid is None
    assert "local_inventory_partial" in timed_out.issues


def test_parse_top_memory_reads_sizes_deltas_and_spaced_names() -> None:
    parsed = sampling.parse_top_memory(RECORDED_TOP)

    assert parsed == (
        sampling.MemoryProcessReading(0, "kernel_task", 77 * 1024**3, 0),
        sampling.MemoryProcessReading(446, "WindowServer", 1536 * 1024**2, 256 * 1024**2),
        sampling.MemoryProcessReading(9102, "Google Chrome He", 512 * 1024**2, 128 * 1024**2),
        sampling.MemoryProcessReading(9400, "Software Update", 256 * 1024, None),
        sampling.MemoryProcessReading(9501, "helper?name", round(1.5 * 1024**3), None),
    )


@pytest.mark.parametrize(
    "output",
    [
        "",
        "Processes: 1 total\n",
        "PID    COMMAND          MEM   CMPRS\n",
        "PID    COMMAND          MEM   CMPRS\nnot-a-pid foo 10M 0B\n",
        "PID    COMMAND          MEM   CMPRS\n12 foo invalid 0B\n",
        "PID    COMMAND          MEM   CMPRS\n12 foo 10M invalid\n",
    ],
)
def test_parse_top_memory_rejects_malformed_or_empty_output(output: str) -> None:
    with pytest.raises(OSError):
        sampling.parse_top_memory(output)


def test_native_memory_processes_uses_bounded_top_and_handles_timeout_and_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = object.__new__(sampling._Darwin)
    calls: list[tuple[tuple[str, ...], dict[str, str], float]] = []

    def fake_run(
        argv: tuple[str, ...],
        *,
        env: dict[str, str],
        timeout_seconds: float,
        max_stdout_bytes: int,
        max_stderr_bytes: int,
    ) -> BoundedResult:
        calls.append((tuple(argv), dict(env), timeout_seconds))
        assert max_stdout_bytes > 0 and max_stderr_bytes > 0
        return BoundedResult(0, RECORDED_TOP.encode("utf-8"), b"")

    monkeypatch.setattr(sampling, "run_bounded", fake_run)
    rows = native.memory_processes()
    assert rows[0] == sampling.MemoryProcessReading(0, "kernel_task", 77 * 1024**3, 0)
    assert calls == [
        (
            ("/usr/bin/top", "-l", "1", "-o", "mem", "-n", "10", "-stats", "pid,command,mem,cmprs"),
            {"LC_ALL": "C"},
            sampling._MEMORY_TOP_TIMEOUT_SECONDS,
        )
    ]

    monkeypatch.setattr(
        sampling, "run_bounded", lambda *_args, **_kwargs: BoundedResult(1, b"", b"denied")
    )
    with pytest.raises(OSError, match="status 1"):
        native.memory_processes()

    def timed_out(*_args: object, **_kwargs: object) -> BoundedResult:
        raise BoundedTimeoutError("process timed out")

    monkeypatch.setattr(sampling, "run_bounded", timed_out)
    with pytest.raises(OSError, match="timed out"):
        native.memory_processes()


@pytest.mark.parametrize(("level", "expected"), [(2, "warning"), (4, "critical")])
def test_collect_includes_top_memory_processes_only_under_pressure(
    native: Mock, level: int, expected: str
) -> None:
    uid, pid = os.geteuid(), os.getpid()
    own = sampling.ProcessReading(pid, 1, 200, 300, 400, "worker", uid)
    parsed = sampling.parse_top_memory(RECORDED_TOP)
    native.pids.return_value = sampling._PidList((pid,), True)
    native.process.return_value = own
    native.counter.side_effect = [100, 55, 200, level]
    native.memory_processes.return_value = parsed

    sample = sampling.collect()

    assert sample.pressure == expected
    assert sample.memory_processes == parsed
    assert "memory_processes_unavailable" not in sample.issues
    native.memory_processes.assert_called_once_with()


def test_collect_skips_top_memory_processes_at_normal_pressure(native: Mock) -> None:
    uid, pid = os.geteuid(), os.getpid()
    own = sampling.ProcessReading(pid, 1, 200, 300, 400, "worker", uid)
    native.pids.return_value = sampling._PidList((pid,), True)
    native.process.return_value = own
    native.counter.side_effect = [100, 55, 200, 1]

    sample = sampling.collect()

    assert sample.pressure == "normal"
    assert sample.memory_processes == ()
    assert "memory_processes_unavailable" not in sample.issues
    native.memory_processes.assert_not_called()


def test_collect_keeps_ordinary_reading_when_top_memory_fails(native: Mock) -> None:
    uid, pid = os.geteuid(), os.getpid()
    own = sampling.ProcessReading(pid, 1, 200, 300, 400, "worker", uid)
    native.pids.return_value = sampling._PidList((pid,), True)
    native.process.return_value = own
    native.counter.side_effect = [100, 55, 200, 2]
    native.memory_processes.side_effect = OSError(errno.EIO, "process timed out")

    sample = sampling.collect()

    assert sample.pressure == "warning"
    assert sample.processes == (own,)
    assert sample.counters == {"process_slots": (1, 100), "file_entries": (55, 200)}
    assert sample.memory_processes == ()
    assert "memory_processes_unavailable" in sample.issues


def test_collect_reads_the_requested_volume(native: Mock) -> None:
    native.pids.return_value = sampling._PidList((), True)
    native.counter.return_value = 1
    disk = sampling.collect("/example").disk
    assert disk == replace(DISK, path="/example")


def test_collect_reports_an_unknown_available_figure(
    native: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    native.pids.return_value = sampling._PidList((), True)
    native.counter.return_value = 1
    monkeypatch.setattr(sampling, "read_disk", lambda _path: replace(DISK, available_known=False))
    assert "disk_available_unknown" in sampling.collect("/example").issues


def test_collect_keeps_the_reading_when_the_disk_probe_fails(
    native: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    native.pids.return_value = sampling._PidList((), True)
    native.counter.return_value = 1
    monkeypatch.setattr(sampling, "read_disk", Mock(side_effect=OSError(errno.EIO, "failed")))
    sample = sampling.collect("/")
    assert sample.disk is None
    assert "disk_unavailable" in sample.issues
    assert sample.pressure == "normal"


def volume(monkeypatch: pytest.MonkeyPatch, platform: str, important: int | None) -> None:
    usage = Mock(f_blocks=1_000, f_bavail=100, f_bfree=150, f_frsize=4_096)
    monkeypatch.setattr(os, "statvfs", {"/example": usage}.__getitem__)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sampling, "_important_capacity", {"/example": important}.__getitem__)


@pytest.mark.parametrize(
    ("platform", "important", "available", "source", "known"),
    [
        pytest.param("darwin", 900_000, 900_000, "macos_important", True, id="purgeable-space"),
        pytest.param("darwin", 409_600, 409_600, "macos_important", True, id="nothing-purgeable"),
        pytest.param("darwin", 409_599, 409_600, "statvfs", True, id="below-free"),
        pytest.param("darwin", 0, 409_600, "statvfs", False, id="no-answer-from-the-service"),
        pytest.param("darwin", None, 409_600, "statvfs", False, id="no-value"),
        pytest.param("darwin", 4_096_001, 409_600, "statvfs", False, id="above-total"),
        pytest.param("linux", 900_000, 409_600, "statvfs", True, id="other-system"),
    ],
)
def test_disk_available_space_includes_free_space(  # noqa: PLR0913, PLR0917
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    important: int | None,
    available: int,
    source: str,
    known: bool,
) -> None:
    volume(monkeypatch, platform, important)
    disk = sampling.read_disk("/example")
    assert (disk.path, disk.total_bytes, disk.free_bytes) == ("/example", 4_096_000, 409_600)
    assert (disk.available_bytes, disk.available_source, disk.available_known) == (
        available,
        source,
        known,
    )


def test_disk_falls_back_when_core_foundation_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    volume(monkeypatch, "darwin", 1)
    failure = Mock(side_effect=OSError(errno.ENOTSUP, "unavailable"))
    monkeypatch.setattr(sampling, "_important_capacity", failure)
    disk = sampling.read_disk("/example")
    assert (disk.available_bytes, disk.available_known) == (409_600, False)


def test_disk_figures_come_from_the_volume_a_link_leads_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path.resolve() / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "statvfs", {str(target): Mock(f_blocks=9, f_bavail=3, f_frsize=1)}.get)
    monkeypatch.setattr(sampling, "_important_capacity", {str(target): 5}.get)
    disk = sampling.read_disk(str(link))
    assert (disk.path, disk.free_bytes, disk.available_bytes) == (str(link), 3, 5)


def test_disk_probe_gives_up_on_a_blocked_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    monkeypatch.setattr(sampling, "_DISK_PROBE_SECONDS", 0.01)
    monkeypatch.setattr(sampling, "_volume", lambda _path: release.wait(10))
    try:
        with pytest.raises(TimeoutError):
            sampling.read_disk("/example")
    finally:
        release.set()


def test_disk_probe_refuses_a_volume_without_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sampling, "_volume", lambda path: (path, 0, 0))
    with pytest.raises(OSError, match="no capacity"):
        sampling.read_disk("/example")


def test_disk_probe_reports_a_missing_path(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        sampling.read_disk(str(tmp_path / "missing"))


class CoreFoundation:
    def __init__(self, *, url: int = 11, number: int = 22, converts: bool = True) -> None:
        self.url, self.number, self.converts = url, number, converts
        self.released: list[int | None] = []

    def bind(self, _library: object, name: str, *_types: object) -> Callable[..., int]:
        calls: dict[str, Callable[..., int]] = {
            "CFURLCreateFromFileSystemRepresentation": lambda *_: self.url,
            "CFURLCopyResourcePropertyForKey": self.copy,
            "CFNumberGetValue": self.convert,
            "CFRelease": self.release,
        }
        return calls[name]

    def copy(self, _url: int, _key: object, found: Any, _error: None) -> int:
        found._obj.value = self.number
        return 1

    def convert(self, _number: object, _kind: int, value: Any) -> int:
        value._obj.value = 5_000
        return int(self.converts)

    def release(self, item: Any) -> int:
        self.released.append(item if isinstance(item, int) else item.value)
        return 0


@pytest.mark.parametrize(
    ("library", "expected", "released"),
    [
        pytest.param(CoreFoundation(), 5_000, [22, 11], id="value"),
        pytest.param(CoreFoundation(url=0), None, [], id="no-url"),
        pytest.param(CoreFoundation(number=0), None, [11], id="no-value"),
        pytest.param(CoreFoundation(converts=False), None, [22, 11], id="not-a-number"),
    ],
)
def test_important_capacity_releases_what_it_created(
    monkeypatch: pytest.MonkeyPatch,
    library: CoreFoundation,
    expected: int | None,
    released: list[int],
) -> None:
    pointer = Mock(wraps=ctypes.c_void_p)
    pointer.in_dll.return_value = 1
    monkeypatch.setattr(ctypes, "CDLL", lambda _name: None)
    monkeypatch.setattr(ctypes, "c_void_p", pointer)
    monkeypatch.setattr(sampling, "_bind", library.bind)
    assert sampling._important_capacity("/example") == expected
    assert library.released == released


@pytest.mark.skipif(sys.platform != "darwin", reason="requires CoreFoundation")
def test_native_disk_reading_of_the_startup_volume() -> None:
    disk = sampling.read_disk()
    assert 0 < disk.free_bytes <= disk.available_bytes <= disk.total_bytes
    assert sampling._important_capacity("/missing-example-volume") is None


@pytest.mark.host_capability
@pytest.mark.skipif(sys.platform != "darwin", reason="requires CoreFoundation")
def test_native_available_space_for_a_regular_file(tmp_path: Path) -> None:
    path = tmp_path / "file"
    path.touch()
    attempts: list[str] = []
    for attempt in range(5):
        reading = sampling.read_disk(str(path))
        if reading.available_known and reading.available_source == "macos_important":
            return
        attempts.append(f"attempt {attempt + 1}: {reading!r}")
        if attempt < 4:
            time.sleep(0.1)
    raise AssertionError("no native available-space reading: " + "; ".join(attempts))
