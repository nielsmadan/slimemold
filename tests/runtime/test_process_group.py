import ctypes
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from slimemold.runtime import process_group
from slimemold.runtime.self_exit import Process


def _eventually[T](check: Callable[[], T], seconds: float = 3.0) -> T:
    until = time.monotonic() + seconds
    while not (value := check()):
        assert time.monotonic() < until, "condition did not become true before the deadline"
        time.sleep(0.01)
    return value


def _alive(pid: int) -> bool:
    status = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(pid)],
        check=False,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=1,
    )
    return status.returncode == 0 and not status.stdout.strip().startswith("Z")


def test_executable_identity(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    assert process_group.executable_identity(missing) is None

    directory = tmp_path / "dir"
    directory.mkdir()
    assert process_group.executable_identity(directory) is None

    script = tmp_path / "tool"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    assert process_group.executable_identity(script) is None

    script.chmod(0o700)
    first = process_group.executable_identity(script)
    assert first is not None

    replacement = tmp_path / "tool.next"
    replacement.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    replacement.chmod(0o700)
    replacement.replace(script)
    second = process_group.executable_identity(script)
    assert second is not None
    assert second != first


_DETACHED_GRANDCHILD = """
import os, signal, subprocess, sys, time
from pathlib import Path
child_file, term_file, helper_file = map(Path, sys.argv[1:])

def on_term(*_):
    term_file.touch()
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    helper_file.write_text(str(helper.pid), encoding="utf-8")
    time.sleep(10)

signal.signal(signal.SIGTERM, on_term)
child_file.write_text(str(os.getpid()), encoding="utf-8")
time.sleep(10)
"""

_STUBBORN_PARENT = """
import os, signal, subprocess, sys, time
from pathlib import Path
parent_file, child_file, term_file, helper_file = map(Path, sys.argv[1:5])
signal.signal(signal.SIGTERM, signal.SIG_IGN)
parent_file.write_text(str(os.getpid()), encoding="utf-8")
subprocess.run(
    [sys.executable, "-c", sys.argv[5], str(child_file), str(term_file), str(helper_file)],
    start_new_session=True,
    check=False,
)
time.sleep(10)
"""


def test_two_phase_cancel_cleans_stubborn_parent_and_detached_group(tmp_path: Path) -> None:
    parent_file = tmp_path / "parent"
    child_file = tmp_path / "child"
    term_file = tmp_path / "term"
    helper_file = tmp_path / "helper"

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _STUBBORN_PARENT,
            str(parent_file),
            str(child_file),
            str(term_file),
            str(helper_file),
            _DETACHED_GRANDCHILD,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        grandchild_pid = _eventually(
            lambda: int(child_file.read_text(encoding="utf-8") or "0") if child_file.exists() else 0
        )
        handle = process_group.start_cancel(proc.pid)
        assert handle.groups is not None
        assert grandchild_pid in handle.groups
        _eventually(term_file.exists)
        helper_pid = _eventually(
            lambda: (
                int(helper_file.read_text(encoding="utf-8") or "0") if helper_file.exists() else 0
            )
        )
        assert proc.poll() is None

        assert process_group.finish_cancel(proc.pid, handle) is True
        proc.wait(timeout=2)
        _eventually(lambda: not _alive(grandchild_pid) and not _alive(helper_pid))
    finally:
        process_group.signal_group(proc.pid, signal.SIGKILL)
        proc.wait(timeout=2)


def test_cancel_blocking_cleans_process_tree(tmp_path: Path) -> None:
    parent_file = tmp_path / "parent"
    child_file = tmp_path / "child"
    term_file = tmp_path / "term"
    helper_file = tmp_path / "helper"

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _STUBBORN_PARENT,
            str(parent_file),
            str(child_file),
            str(term_file),
            str(helper_file),
            _DETACHED_GRANDCHILD,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        grandchild_pid = _eventually(
            lambda: int(child_file.read_text(encoding="utf-8") or "0") if child_file.exists() else 0
        )
        assert process_group.cancel_blocking(proc.pid, 0.2) is True
        proc.wait(timeout=2)
        assert term_file.exists()
        _eventually(lambda: not _alive(grandchild_pid))
    finally:
        process_group.signal_group(proc.pid, signal.SIGKILL)
        proc.wait(timeout=2)


def test_same_session_only_kills_same_session_subpgid_and_spares_detached(
    tmp_path: Path,
) -> None:
    same_file = tmp_path / "same"
    detached_file = tmp_path / "detached"
    sub_pgid_code = """
import os, sys, time
from pathlib import Path
os.setpgid(0, 0)
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(10)
"""
    detached_code = """
import os, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(10)
"""
    leader_code = """
import signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]], start_new_session=False)
subprocess.Popen([sys.executable, "-c", sys.argv[3], sys.argv[4]], start_new_session=True)
time.sleep(10)
"""
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            leader_code,
            sub_pgid_code,
            str(same_file),
            detached_code,
            str(detached_file),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    detached_pid = 0
    try:
        same_pid = _eventually(
            lambda: int(same_file.read_text(encoding="utf-8") or "0") if same_file.exists() else 0
        )
        detached_pid = _eventually(
            lambda: (
                int(detached_file.read_text(encoding="utf-8") or "0")
                if detached_file.exists()
                else 0
            )
        )
        table = process_group.process_table()
        assert table is not None and proc.pid in table
        same_groups = process_group.descendant_groups(proc.pid, table, same_session_only=True)
        assert same_pid in same_groups
        assert detached_pid not in same_groups

        expected_start = int(table[proc.pid].start.timestamp())
        assert (
            process_group.cancel_blocking(
                proc.pid, 0.1, same_session_only=True, expected_start=expected_start
            )
            is True
        )
        proc.wait(timeout=2)
        _eventually(lambda: not _alive(same_pid))
        time.sleep(0.05)
        assert _alive(detached_pid)
    finally:
        if detached_pid > 0:
            process_group.signal_group(detached_pid, signal.SIGKILL)
        process_group.signal_group(proc.pid, signal.SIGKILL)
        proc.wait(timeout=2)


def test_expected_start_mismatch_refuses_to_signal_live_process() -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        table = process_group.process_table()
        assert table is not None and proc.pid in table
        actual_start = int(table[proc.pid].start.timestamp())

        assert (
            process_group.cancel_blocking(proc.pid, 0.05, expected_start=actual_start + 60) is True
        )
        time.sleep(0.05)
        assert proc.poll() is None
        assert _alive(proc.pid)

        assert process_group.cancel_blocking(proc.pid, 0.05, expected_start=actual_start) is True
        proc.wait(timeout=2)
    finally:
        process_group.signal_group(proc.pid, signal.SIGKILL)
        proc.wait(timeout=2)


def test_cancel_handles_table_failures_and_pid_reuse(monkeypatch: pytest.MonkeyPatch) -> None:
    signals: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(
        process_group, "signal_group", lambda pgid, sig: signals.append((pgid, sig))
    )
    monkeypatch.setattr(os, "getpgid", lambda pid: 123 if pid == 200 else pid)

    def fail_reader(*, timeout: float = 3) -> dict[int, Process]:
        raise subprocess.TimeoutExpired("/bin/ps", timeout)

    handle = process_group.start_cancel(123, read_processes=fail_reader)
    assert handle.groups is None and handle.signal_leader is True
    assert signals == [(123, signal.SIGTERM)]
    assert process_group.finish_cancel(123, handle, read_processes=fail_reader) is False
    assert signals[-1] == (123, signal.SIGKILL)

    signals.clear()
    assert (
        process_group.finish_cancel(
            123, process_group.CancelHandle(123, None, {}, True), read_processes=fail_reader
        )
        is True
    )
    assert signals == [(123, signal.SIGKILL)]

    t0 = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
    ts0 = int(t0.timestamp())
    groups = {200: Process(123, t0, "child"), 201: Process(123, t0, "reused")}

    signals.clear()
    assert (
        process_group.finish_cancel(
            123, process_group.CancelHandle(123, None, groups, True), read_processes=fail_reader
        )
        is False
    )
    assert signals == [(123, signal.SIGKILL)]

    def reused_reader(*, timeout: float = 3) -> dict[int, Process]:
        return {201: Process(1, t0 + timedelta(seconds=5), "other")}

    signals.clear()
    assert (
        process_group.finish_cancel(
            123, process_group.CancelHandle(123, None, groups, True), read_processes=reused_reader
        )
        is True
    )
    assert signals == [(200, signal.SIGKILL), (123, signal.SIGKILL)]

    # expected_start fails safe when process table is unreadable or PID was reused.
    signals.clear()
    unverified = process_group.start_cancel(123, read_processes=fail_reader, expected_start=ts0)
    assert unverified.groups is None and unverified.signal_leader is False
    assert signals == []
    assert process_group.finish_cancel(123, unverified, read_processes=fail_reader) is False
    assert signals == []

    def leader_reused_reader(*, timeout: float = 3) -> dict[int, Process]:
        return {123: Process(1, t0 + timedelta(seconds=5), "other")}

    signals.clear()
    reused = process_group.start_cancel(
        123, read_processes=leader_reused_reader, expected_start=ts0
    )
    assert reused.groups == {} and reused.signal_leader is False
    assert signals == []
    assert process_group.finish_cancel(123, reused, read_processes=leader_reused_reader) is True
    assert signals == []

    def leader_ok_reader(*, timeout: float = 3) -> dict[int, Process]:
        return {123: Process(1, t0, "job"), 200: Process(123, t0, "child")}

    signals.clear()
    verified = process_group.start_cancel(123, read_processes=leader_ok_reader, expected_start=ts0)
    assert verified.signal_leader is True
    assert signals == [(123, signal.SIGTERM)]
    assert process_group.finish_cancel(123, verified, read_processes=fail_reader) is False
    assert signals == [(123, signal.SIGTERM)]
    assert process_group.finish_cancel(123, verified, read_processes=leader_reused_reader) is True
    assert signals == [(123, signal.SIGTERM)]

    # Guard against accidental 0/-1 killpg.
    monkeypatch.undo()
    process_group.signal_group(0, signal.SIGTERM)
    process_group.signal_group(-1, signal.SIGTERM)


def test_finish_cancel_kills_verified_descendants_when_signal_leader_is_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(
        process_group, "signal_group", lambda pgid, sig: signals.append((pgid, sig))
    )

    def fail_reader(*, timeout: float = 3) -> dict[int, Process]:
        raise subprocess.TimeoutExpired("/bin/ps", timeout)

    t0 = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
    groups = {200: Process(123, t0, "child"), 201: Process(123, t0, "reused")}

    def reused_reader(*, timeout: float = 3) -> dict[int, Process]:
        return {201: Process(1, t0 + timedelta(seconds=5), "other")}

    descendants_only = process_group.CancelHandle(123, None, groups, signal_leader=False)
    assert process_group.finish_cancel(123, descendants_only, read_processes=fail_reader) is False
    assert signals == []
    assert process_group.finish_cancel(123, descendants_only, read_processes=reused_reader) is True
    assert signals == [(200, signal.SIGKILL)]


def test_process_table_retries_and_returns_current_pid() -> None:
    calls = 0

    def flaky(*, timeout: float = 3) -> dict[int, Process]:
        nonlocal calls
        calls += 1
        if calls < 2:
            raise OSError("temporary")
        return {os.getpid(): Process(os.getppid(), datetime.now(UTC), "python")}

    table = process_group.process_table(read_processes=flaky)
    assert table is not None and os.getpid() in table
    assert calls == 2

    real_table = process_group.process_table()
    assert real_table is not None and os.getpid() in real_table


def test_apply_low_priority_in_child_and_error_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="nice"):
        process_group.apply_low_priority(nice=-1)

    child_code = """
import ctypes, os, sys
from slimemold.runtime.process_group import apply_low_priority
apply_low_priority(nice=5, low_priority_io=True)
nice = os.getpriority(os.PRIO_PROCESS, 0)
iopol = -1
if sys.platform == "darwin":
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    getio = lib.getiopolicy_np
    getio.argtypes = (ctypes.c_int, ctypes.c_int)
    getio.restype = ctypes.c_int
    iopol = getio(0, 0)
print(f"{nice},{iopol}")
"""
    result = subprocess.run(
        [sys.executable, "-c", child_code],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
    nice_str, iopol_str = result.stdout.strip().split(",")
    assert int(nice_str) >= 5
    if sys.platform == "darwin":
        assert int(iopol_str) == 3

    if sys.platform == "darwin":
        monkeypatch.setattr(
            ctypes,
            "CDLL",
            lambda *_args, **_kwargs: SimpleNamespace(setiopolicy_np=lambda *_a: -1),
        )
        with pytest.raises(OSError):
            process_group.apply_low_priority(nice=0, low_priority_io=True)


def test_apply_low_priority_does_not_raise_priority_when_already_nicer() -> None:
    child_code = """
import os
from slimemold.runtime.process_group import apply_low_priority
os.setpriority(os.PRIO_PROCESS, 0, 10)
apply_low_priority(nice=5)
print(os.getpriority(os.PRIO_PROCESS, 0))
"""
    result = subprocess.run(
        [sys.executable, "-c", child_code],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert int(result.stdout.strip()) == 10
