import ctypes
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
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


def test_other_descendant_groups_liveness_and_signal_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
import subprocess, sys, time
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
    same_pid = 0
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

        other_groups = process_group.other_descendant_groups(proc.pid)
        assert other_groups is not None
        assert proc.pid not in other_groups
        assert same_pid in other_groups
        assert detached_pid in other_groups

        assert process_group.other_group_members_alive(proc.pid) is False
        assert process_group.other_group_members_alive(0) is False

        # When ps fails, both helpers return None.
        def fail_ps(*, timeout: float = 3.0) -> dict[int, Process]:
            raise OSError(f"blocked ({timeout})")

        assert process_group.other_descendant_groups(proc.pid, read_processes=fail_ps) is None
        assert process_group.other_group_members_alive(proc.pid, read_processes=fail_ps) is None
    finally:
        for pid in (detached_pid, same_pid, proc.pid):
            if pid > 0:
                process_group.signal_group(pid, signal.SIGKILL)
        proc.wait(timeout=2)

    # Guard against accidental 0/-1 killpg.
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: sent.append((pgid, sig)))
    process_group.signal_group(0, signal.SIGTERM)
    process_group.signal_group(-1, signal.SIGTERM)
    assert sent == []


def test_signal_unreaped_group_signals_only_owned_unreaped_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert process_group.signal_unreaped_group(0, signal.SIGTERM) is False
    assert process_group.signal_unreaped_group(-1, signal.SIGTERM) is False

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        assert process_group.signal_unreaped_group(proc.pid, signal.SIGTERM) is True
        proc.wait(timeout=3)

        sent: list[tuple[int, signal.Signals]] = []
        monkeypatch.setattr(
            process_group, "signal_group", lambda pgid, sig: sent.append((pgid, sig))
        )
        assert process_group.signal_unreaped_group(proc.pid, signal.SIGKILL) is False
        assert sent == []
    finally:
        if proc.poll() is None:
            process_group.signal_group(proc.pid, signal.SIGKILL)
            proc.wait(timeout=2)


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


@pytest.mark.host_capability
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


@pytest.mark.host_capability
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
