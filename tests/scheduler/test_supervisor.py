import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from slimemold.runtime import process_group
from slimemold.runtime.self_exit import Process, processes
from slimemold.scheduler.supervisor import (
    AlwaysOnLaneSpec,
    StepSpec,
    SupervisorSpec,
    SupervisorTiming,
    TimedLaneSpec,
    _PendingGroupKill,
    _RunningChild,
    _Supervisor,
    run_supervisor,
)
from slimemold.scheduler.supervisor_state import (
    SCHEMA_VERSION,
    STATE_FILENAME,
    ActiveChild,
    JobFailure,
    JobSnapshot,
    StartupError,
    SupervisorBusyError,
    SupervisorLock,
    SupervisorState,
    cleanup_orphans,
    load_state,
    probe_lock,
    record_startup_error,
    save_state,
)

_FAST_TIMING = SupervisorTiming(
    poll_secs=0.02,
    term_grace_secs=0.25,
    shutdown_grace_secs=0.5,
    drain_limit_secs=2.0,
)

_SUPERVISOR_DRIVER = """
import json, sys
from pathlib import Path
from slimemold.scheduler.supervisor import (
    AlwaysOnLaneSpec,
    StepSpec,
    SupervisorSpec,
    SupervisorTiming,
    TimedLaneSpec,
    run_supervisor,
)

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))

def make_step(raw):
    builder = None
    if raw.get("secret_error"):
        err = raw["secret_error"]
        def fail_builder(_step):
            raise ValueError(err)
        builder = fail_builder
    return StepSpec(
        name=raw["name"],
        argv=tuple(raw["argv"]),
        env=dict(raw["env"]),
        timeout_secs=raw["timeout_secs"],
        log_name=raw["log_name"],
        when_exists=Path(raw["when_exists"]) if raw.get("when_exists") else None,
        preserve_on_drain=raw.get("preserve_on_drain", False),
        secret_env_builder=builder,
    )

timed = tuple(
    TimedLaneSpec(
        name=lane["name"],
        interval_secs=lane["interval_secs"],
        steps=tuple(make_step(s) for s in lane["steps"]),
        primary_step=lane.get("primary_step"),
        run_on_start=lane.get("run_on_start", True),
        wait_for_lane=lane.get("wait_for_lane"),
        wait_for_lane_limit_secs=lane.get("wait_for_lane_limit_secs", 300.0),
        trigger_on_pause_change=lane.get("trigger_on_pause_change", False),
    )
    for lane in cfg["timed_lanes"]
)
always_on = tuple(
    AlwaysOnLaneSpec(
        name=lane["name"],
        step=make_step(lane["step"]),
        backoff_initial=lane.get("backoff_initial", 1.0),
        backoff_max=lane.get("backoff_max", 30.0),
        stable_secs=lane.get("stable_secs", 30.0),
    )
    for lane in cfg["always_on_lanes"]
)
t = cfg["timing"]
timing = SupervisorTiming(
    poll_secs=t["poll_secs"],
    term_grace_secs=t["term_grace_secs"],
    shutdown_grace_secs=t["shutdown_grace_secs"],
    drain_limit_secs=t["drain_limit_secs"],
)
conflict_msg = cfg.get("conflict_error")
spec = SupervisorSpec(
    state_dir=Path(cfg["state_dir"]),
    log_dir=Path(cfg["log_dir"]),
    entrypoint=Path(cfg["entrypoint"]) if cfg.get("entrypoint") else None,
    timed_lanes=timed,
    always_on_lanes=always_on,
    pause_marker=Path(cfg["pause_marker"]) if cfg.get("pause_marker") else None,
    log_max_bytes=cfg.get("log_max_bytes", 1024 * 1024),
    log_backups=cfg.get("log_backups", 3),
    timing=timing,
    conflict_check=(lambda: conflict_msg) if conflict_msg is not None else None,
)
sys.exit(run_supervisor(spec))
"""


def _eventually[T](check: Callable[[], T], seconds: float = 15.0) -> T:
    until = time.monotonic() + seconds
    while not (value := check()):
        assert time.monotonic() < until, "condition did not become true before the deadline"
        time.sleep(0.02)
    return value


def _alive(pid: int) -> bool:
    status = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(pid)],
        check=False,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=5,
    )
    return status.returncode == 0 and not status.stdout.strip().startswith("Z")


def _base_env() -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    for key in ("PYTHONPATH", "VIRTUAL_ENV", "HOME"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _py_step(
    name: str,
    code: str,
    *,
    args: tuple[str, ...] = (),
    timeout_secs: float = 5.0,
    **options: object,
) -> dict[str, object]:
    when_exists = options.get("when_exists")
    return {
        "name": name,
        "argv": [sys.executable, "-u", "-c", code, *args],
        "env": _base_env(),
        "timeout_secs": timeout_secs,
        "log_name": str(options.get("log_name", "tick.log")),
        "when_exists": str(when_exists) if when_exists else None,
        "preserve_on_drain": bool(options.get("preserve_on_drain", False)),
    }


def _launch_supervisor(
    tmp_path: Path,
    cfg: dict[str, object],
    *,
    name: str = "spec.json",
) -> subprocess.Popen[str]:
    cfg_path = tmp_path / name
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, "-c", _SUPERVISOR_DRIVER, str(cfg_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _timing_dict(timing: SupervisorTiming = _FAST_TIMING) -> dict[str, float]:
    return {
        "poll_secs": timing.poll_secs,
        "term_grace_secs": timing.term_grace_secs,
        "shutdown_grace_secs": timing.shutdown_grace_secs,
        "drain_limit_secs": timing.drain_limit_secs,
    }


def _close_proc_pipes(proc: subprocess.Popen[str]) -> None:
    if proc.stdout is not None:
        proc.stdout.close()
    if proc.stderr is not None:
        proc.stderr.close()


def _stop_proc(proc: subprocess.Popen[str]) -> tuple[int, str, str]:
    if proc.poll() is None:
        proc.terminate()
    try:
        out, err = proc.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate(timeout=5)
    finally:
        _close_proc_pipes(proc)
    return proc.returncode, out, err


def _make_entrypoint(path: Path) -> Path:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o700)
    return path


def _replace_entrypoint(path: Path) -> None:
    replacement = path.with_name(f"{path.name}.next")
    replacement.write_text("#!/bin/sh\n# upgraded\nexit 0\n", encoding="utf-8")
    replacement.chmod(0o700)
    replacement.replace(path)


def _start_inproc_supervisor(
    spec: SupervisorSpec,
) -> tuple[threading.Thread, list[int]]:
    results: list[int] = []

    def _run() -> None:
        results.append(run_supervisor(spec))

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return thread, results


def _step_spec(
    name: str,
    code: str,
    *,
    args: tuple[str, ...] = (),
    timeout_secs: float = 5.0,
    log_name: str = "tick.log",
) -> StepSpec:
    return StepSpec(
        name=name,
        argv=(sys.executable, "-u", "-c", code, *args),
        env=_base_env(),
        timeout_secs=timeout_secs,
        log_name=log_name,
    )


def _read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _read_events(path: Path) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for line in _read_lines(path):
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            result.append(parsed)
    return result


def test_state_round_trip_permissions_and_validation(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    assert load_state(state_dir) is None

    original = SupervisorState(
        schema_version=SCHEMA_VERSION,
        pid=1234,
        started_at=100,
        updated_at=200,
        active=(
            ActiveChild(
                job="tick",
                step="tick",
                pid=5678,
                pgid=5678,
                started_at=150,
                process_start=149,
            ),
        ),
        jobs={
            "tick": JobSnapshot(
                running=True,
                pid=5678,
                last_started_at=150,
                last_finished_at=140,
                last_exit=0,
                last_status="ok",
                restarts=1,
            )
        },
        startup_error=StartupError(at=199, message="example"),
        recent_failures=(
            JobFailure(job="tick", started_at=120, finished_at=125, exit=1, status="failed"),
        ),
    )
    save_state(state_dir, original)
    state_path = state_dir / STATE_FILENAME
    assert stat.S_IMODE(state_path.lstat().st_mode) == 0o600
    assert load_state(state_dir) == original

    # Older state files without recent_failures still parse with recent_failures=().
    legacy_payload = json.loads(state_path.read_text(encoding="utf-8"))
    legacy_payload.pop("recent_failures")
    state_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
    loaded_legacy = load_state(state_dir)
    assert loaded_legacy is not None
    assert loaded_legacy.recent_failures == ()

    state_path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="corrupt"):
        load_state(state_dir)

    state_path.write_text(
        json.dumps(
            {
                "schema_version": 99,
                "pid": 1,
                "started_at": 1,
                "updated_at": 1,
                "active": [],
                "jobs": {},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="schema_version"):
        load_state(state_dir)

    state_path.chmod(0o644)
    with pytest.raises(ValueError):
        load_state(state_dir)

    real_file = tmp_path / "real.json"
    real_file.write_text("{}", encoding="utf-8")
    state_path.unlink()
    state_path.symlink_to(real_file)
    with pytest.raises(ValueError, match="refusing"):
        load_state(state_dir)


def test_supervisor_lock_busy_and_record_startup_error_guard(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    baseline = SupervisorState(
        schema_version=SCHEMA_VERSION,
        pid=os.getpid(),
        started_at=100,
        updated_at=100,
        active=(),
        jobs={"tick": JobSnapshot(running=False, last_exit=0, last_status="ok")},
    )
    save_state(state_dir, baseline)

    lock_ready = tmp_path / "lock_ready"
    release_lock = tmp_path / "release_lock"
    holder_code = """
import sys, time
from pathlib import Path
from slimemold.scheduler.supervisor_state import SupervisorLock
state_dir, ready, release = map(Path, sys.argv[1:])
with SupervisorLock(state_dir):
    ready.touch()
    while not release.exists():
        time.sleep(0.02)
"""
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(state_dir), str(lock_ready), str(release_lock)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _eventually(lock_ready.exists)
        assert probe_lock(state_dir) == (True, holder.pid)
        with pytest.raises(SupervisorBusyError) as exc_info:
            SupervisorLock(state_dir).acquire()
        assert exc_info.value.holder_pid == holder.pid
        assert str(holder.pid) in str(exc_info.value)

        record_startup_error(state_dir, "should not overwrite live state", now=999)
        assert load_state(state_dir) == baseline
    finally:
        release_lock.touch()
        holder.wait(timeout=3)

    assert probe_lock(state_dir) == (False, None)

    record_startup_error(state_dir, "unlocked startup failure", now=500)
    updated = load_state(state_dir)
    assert updated is not None
    assert updated.startup_error == StartupError(at=500, message="unlocked startup failure")
    assert updated.jobs["tick"].last_exit == 0


def test_hanging_poll_killed_at_timeout_while_tick_and_nudge_keep_firing(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    tick_runs = tmp_path / "tick_runs"
    nudge_runs = tmp_path / "nudge_runs"
    poll_pid_file = tmp_path / "poll_pid"

    tick_code = """
import sys
from pathlib import Path
with Path(sys.argv[1]).open("a", encoding="utf-8") as f:
    f.write("tick\\n")
print("tick-out")
"""
    nudge_code = """
import sys
from pathlib import Path
with Path(sys.argv[1]).open("a", encoding="utf-8") as f:
    f.write("nudge\\n")
"""
    hang_code = """
import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with Path(sys.argv[1]).open("a", encoding="utf-8") as f:
    f.write(f"{os.getpid()}\\n")
time.sleep(30)
"""
    cfg: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "timed_lanes": [
            {
                "name": "tick",
                "interval_secs": 0.12,
                "primary_step": "tick",
                "steps": [
                    _py_step("tick", tick_code, args=(str(tick_runs),), timeout_secs=2.0),
                    _py_step("nudge", nudge_code, args=(str(nudge_runs),), timeout_secs=2.0),
                ],
            },
            {
                "name": "poll",
                "interval_secs": 10.0,
                "steps": [
                    _py_step(
                        "poll",
                        hang_code,
                        args=(str(poll_pid_file),),
                        timeout_secs=0.25,
                        log_name="poll.log",
                    )
                ],
            },
        ],
        "always_on_lanes": [],
        "timing": _timing_dict(),
    }
    proc = _launch_supervisor(tmp_path, cfg)
    try:
        first_poll_pid = _eventually(
            lambda: int(_read_lines(poll_pid_file)[0]) if _read_lines(poll_pid_file) else 0
        )
        _eventually(
            lambda: (
                (st := load_state(state_dir)) is not None
                and st.jobs["poll"].last_status == "timeout"
            )
        )
        assert not _alive(first_poll_pid)
        _eventually(lambda: len(_read_lines(tick_runs)) >= 3 and len(_read_lines(nudge_runs)) >= 3)
    finally:
        rc, _, _ = _stop_proc(proc)
    assert rc == 0


def test_poll_waits_for_tick_within_limit_and_proceeds_when_expired(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    tick_started = tmp_path / "tick_started"
    tick_release = tmp_path / "tick_release"
    timeline = tmp_path / "timeline"

    tick_code = """
import sys, time
from pathlib import Path
started, release, timeline = map(Path, sys.argv[1:])
started.touch()
while not release.exists():
    time.sleep(0.02)
with timeline.open("a", encoding="utf-8") as f:
    f.write("tick-end\\n")
"""
    poll_code = """
import sys
from pathlib import Path
with Path(sys.argv[1]).open("a", encoding="utf-8") as f:
    f.write("poll-start\\n")
"""
    cfg_wait: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "timed_lanes": [
            {
                "name": "tick",
                "interval_secs": 30.0,
                "steps": [
                    _py_step(
                        "tick",
                        tick_code,
                        args=(str(tick_started), str(tick_release), str(timeline)),
                        timeout_secs=5.0,
                    )
                ],
            },
            {
                "name": "poll",
                "interval_secs": 30.0,
                "wait_for_lane": "tick",
                "wait_for_lane_limit_secs": 3.0,
                "steps": [_py_step("poll", poll_code, args=(str(timeline),), log_name="poll.log")],
            },
        ],
        "always_on_lanes": [],
        "timing": _timing_dict(),
    }
    proc = _launch_supervisor(tmp_path, cfg_wait, name="spec_wait.json")
    try:
        _eventually(tick_started.exists)
        time.sleep(0.2)
        assert _read_lines(timeline) == []
        tick_release.touch()
        _eventually(lambda: len(_read_lines(timeline)) >= 2)
        assert _read_lines(timeline)[:2] == ["tick-end", "poll-start"]
    finally:
        rc, _, _ = _stop_proc(proc)
    assert rc == 0

    # Now verify wait_for_lane_limit_secs expiry lets poll start while tick is still running,
    # AND tick never waits for a long-running poll.
    state_dir2 = tmp_path / "state2"
    log_dir2 = tmp_path / "logs2"
    tick2_started = tmp_path / "tick2_started"
    tick2_release = tmp_path / "tick2_release"
    poll2_started = tmp_path / "poll2_started"
    poll2_release = tmp_path / "poll2_release"
    tick2_runs = tmp_path / "tick2_runs"

    tick2_code = """
import sys, time
from pathlib import Path
started, release, runs = map(Path, sys.argv[1:])
with runs.open("a", encoding="utf-8") as f:
    f.write("run\\n")
if not started.exists():
    started.touch()
    while not release.exists():
        time.sleep(0.02)
"""
    poll2_code = """
import sys, time
from pathlib import Path
started, release = map(Path, sys.argv[1:])
started.touch()
while not release.exists():
    time.sleep(0.02)
"""
    cfg_expire: dict[str, object] = {
        "state_dir": str(state_dir2),
        "log_dir": str(log_dir2),
        "entrypoint": None,
        "timed_lanes": [
            {
                "name": "tick",
                "interval_secs": 0.1,
                "steps": [
                    _py_step(
                        "tick",
                        tick2_code,
                        args=(str(tick2_started), str(tick2_release), str(tick2_runs)),
                        timeout_secs=10.0,
                    )
                ],
            },
            {
                "name": "poll",
                "interval_secs": 30.0,
                "wait_for_lane": "tick",
                "wait_for_lane_limit_secs": 0.25,
                "steps": [
                    _py_step(
                        "poll",
                        poll2_code,
                        args=(str(poll2_started), str(poll2_release)),
                        timeout_secs=10.0,
                        log_name="poll.log",
                    )
                ],
            },
        ],
        "always_on_lanes": [],
        "timing": _timing_dict(),
    }
    proc2 = _launch_supervisor(tmp_path, cfg_expire, name="spec_expire.json")
    try:
        _eventually(tick2_started.exists)
        _eventually(poll2_started.exists)
        events_list = _read_events(log_dir2 / "tick.log")
        assert any(ev.get("event") == "poll-wait-expired" for ev in events_list)

        # Release tick while poll stays blocked: tick must keep firing without waiting for poll.
        tick2_release.touch()
        _eventually(lambda: len(_read_lines(tick2_runs)) >= 3)
        assert not poll2_release.exists()
    finally:
        poll2_release.touch()
        rc2, _, _ = _stop_proc(proc2)
    assert rc2 == 0


def test_tick_exit_preserved_when_nudge_fails_and_slow_tick_does_not_block_other_lanes(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    tick_started = tmp_path / "tick_started"
    tick_release = tmp_path / "tick_release"
    nudge_ran = tmp_path / "nudge_ran"
    resources_runs = tmp_path / "resources_runs"
    waiting_ready = tmp_path / "waiting_ready"

    tick_code = """
import sys, time
from pathlib import Path
started, release = map(Path, sys.argv[1:])
started.touch()
while not release.exists():
    time.sleep(0.02)
"""
    nudge_code = """
import sys
from pathlib import Path
Path(sys.argv[1]).touch()
sys.exit(2)
"""
    resources_code = """
import sys
from pathlib import Path
with Path(sys.argv[1]).open("a", encoding="utf-8") as f:
    f.write("res\\n")
"""
    waiting_code = """
import sys, time
from pathlib import Path
Path(sys.argv[1]).touch()
time.sleep(30)
"""
    cfg: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "timed_lanes": [
            {
                "name": "tick",
                "interval_secs": 30.0,
                "primary_step": "tick",
                "steps": [
                    _py_step(
                        "tick",
                        tick_code,
                        args=(str(tick_started), str(tick_release)),
                        timeout_secs=5.0,
                    ),
                    _py_step("nudge", nudge_code, args=(str(nudge_ran),), timeout_secs=5.0),
                ],
            },
            {
                "name": "resources",
                "interval_secs": 0.08,
                "steps": [
                    _py_step(
                        "resources",
                        resources_code,
                        args=(str(resources_runs),),
                        log_name="resources.log",
                    )
                ],
            },
        ],
        "always_on_lanes": [
            {
                "name": "waiting",
                "step": _py_step(
                    "waiting",
                    waiting_code,
                    args=(str(waiting_ready),),
                    timeout_secs=0.0,
                    log_name="waiting.log",
                ),
            }
        ],
        "timing": _timing_dict(),
    }
    proc = _launch_supervisor(tmp_path, cfg)
    try:
        _eventually(tick_started.exists)
        _eventually(waiting_ready.exists)
        _eventually(lambda: len(_read_lines(resources_runs)) >= 3)
        assert not nudge_ran.exists()

        tick_release.touch()
        _eventually(
            lambda: (st := load_state(state_dir)) is not None and st.jobs["nudge"].last_exit == 2
        )
        st = load_state(state_dir)
        assert st is not None
        assert st.jobs["tick"].last_exit == 0
        assert st.jobs["tick"].last_status == "ok"
        assert st.jobs["nudge"].last_exit == 2
        assert st.jobs["nudge"].last_status == "failed"
        assert st.jobs["waiting"].running is True
    finally:
        rc, _, _ = _stop_proc(proc)
    assert rc == 0


def test_overlap_prevention_never_starts_running_lane_twice(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    pids_file = tmp_path / "pids"
    release_first = tmp_path / "release_first"

    code = """
import os, sys, time
from pathlib import Path
pids, release = map(Path, sys.argv[1:])
with pids.open("a", encoding="utf-8") as f:
    f.write(f"{os.getpid()}\\n")
while not release.exists():
    time.sleep(0.02)
"""
    cfg: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "timed_lanes": [
            {
                "name": "tick",
                "interval_secs": 0.08,
                "steps": [_py_step("tick", code, args=(str(pids_file), str(release_first)))],
            }
        ],
        "always_on_lanes": [],
        "timing": _timing_dict(),
    }
    proc = _launch_supervisor(tmp_path, cfg)
    try:
        _eventually(lambda: len(_read_lines(pids_file)) == 1)
        time.sleep(0.32)
        assert len(_read_lines(pids_file)) == 1
        release_first.touch()
        _eventually(lambda: len(_read_lines(pids_file)) >= 2)
    finally:
        rc, _, _ = _stop_proc(proc)
    assert rc == 0


def test_when_exists_skips_until_marker_created(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    poll_marker = tmp_path / "poll.toml"
    poll_ran = tmp_path / "poll_ran"

    code = """
import sys
from pathlib import Path
Path(sys.argv[1]).touch()
"""
    cfg: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "timed_lanes": [
            {
                "name": "poll",
                "interval_secs": 0.08,
                "steps": [
                    _py_step(
                        "poll",
                        code,
                        args=(str(poll_ran),),
                        log_name="poll.log",
                        when_exists=poll_marker,
                    )
                ],
            }
        ],
        "always_on_lanes": [],
        "timing": _timing_dict(),
    }
    proc = _launch_supervisor(tmp_path, cfg)
    try:
        _eventually(
            lambda: (
                (st := load_state(state_dir)) is not None
                and st.jobs["poll"].last_status == "skipped"
            )
        )
        assert not poll_ran.exists()
        poll_marker.write_text("enabled = true\n", encoding="utf-8")
        _eventually(poll_ran.exists)
        _eventually(
            lambda: (
                (st := load_state(state_dir)) is not None and st.jobs["poll"].last_status == "ok"
            )
        )
    finally:
        rc, _, _ = _stop_proc(proc)
    assert rc == 0


def test_failed_start_logs_error_and_keeps_other_lanes_running(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    tick_runs = tmp_path / "tick_runs"

    tick_code = """
import sys
from pathlib import Path
with Path(sys.argv[1]).open("a", encoding="utf-8") as f:
    f.write("ok\\n")
"""
    missing_step = {
        "name": "broken",
        "argv": [str(tmp_path / "does-not-exist-bin")],
        "env": _base_env(),
        "timeout_secs": 2.0,
        "log_name": "broken.log",
    }
    secret_fail_step = {
        "name": "secret_job",
        "argv": [sys.executable, "-c", "print('never')"],
        "env": _base_env(),
        "timeout_secs": 2.0,
        "log_name": "secret.log",
        "secret_error": "missing required secret: EXAMPLE_TOKEN",
    }
    cfg: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "timed_lanes": [
            {"name": "broken", "interval_secs": 10.0, "steps": [missing_step]},
            {"name": "secret_job", "interval_secs": 10.0, "steps": [secret_fail_step]},
            {
                "name": "tick",
                "interval_secs": 0.1,
                "steps": [_py_step("tick", tick_code, args=(str(tick_runs),))],
            },
        ],
        "always_on_lanes": [],
        "timing": _timing_dict(),
    }
    proc = _launch_supervisor(tmp_path, cfg)
    try:
        _eventually(lambda: len(_read_lines(tick_runs)) >= 2)
        st = load_state(state_dir)
        assert st is not None
        assert st.jobs["broken"].last_status == "start_failed"
        assert st.jobs["secret_job"].last_status == "start_failed"
        assert st.jobs["tick"].last_status == "ok"
        broken_events = _read_events(log_dir / "broken.log")
        assert any(ev.get("event") == "job-start-failed" for ev in broken_events)
        secret_events = _read_events(log_dir / "secret.log")
        assert any(
            ev.get("event") == "job-start-failed" and "EXAMPLE_TOKEN" in str(ev.get("error", ""))
            for ev in secret_events
        )
    finally:
        rc, _, _ = _stop_proc(proc)
    assert rc == 0


def test_pause_marker_appear_modify_remove_triggers_tick_and_queues_rerun(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    pause_marker = tmp_path / "pause"
    runs_file = tmp_path / "runs"
    run2_started = tmp_path / "run2_started"
    run2_release = tmp_path / "run2_release"

    tick_code = """
import sys, time
from pathlib import Path
runs, started2, release2 = map(Path, sys.argv[1:])
count = len(runs.read_text(encoding="utf-8").splitlines()) + 1 if runs.exists() else 1
with runs.open("a", encoding="utf-8") as f:
    f.write(f"run-{count}\\n")
if count == 2:
    started2.touch()
    while not release2.exists():
        time.sleep(0.02)
"""
    cfg: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "pause_marker": str(pause_marker),
        "timed_lanes": [
            {
                "name": "tick",
                "interval_secs": 60.0,
                "trigger_on_pause_change": True,
                "steps": [
                    _py_step(
                        "tick",
                        tick_code,
                        args=(str(runs_file), str(run2_started), str(run2_release)),
                    )
                ],
            }
        ],
        "always_on_lanes": [],
        "timing": _timing_dict(),
    }
    proc = _launch_supervisor(tmp_path, cfg)
    try:
        _eventually(
            lambda: (
                len(_read_lines(runs_file)) == 1
                and (st := load_state(state_dir)) is not None
                and not st.jobs["tick"].running
            )
        )

        pause_marker.write_text("paused-v1\n", encoding="utf-8")
        _eventually(run2_started.exists)

        # Modify pause marker while run 2 is active -> must queue run 3 immediately on finish.
        replacement = tmp_path / "pause.next"
        replacement.write_text("paused-v2-longer\n", encoding="utf-8")
        replacement.replace(pause_marker)
        time.sleep(0.08)
        run2_release.touch()

        _eventually(
            lambda: (
                len(_read_lines(runs_file)) == 3
                and (st := load_state(state_dir)) is not None
                and not st.jobs["tick"].running
            )
        )

        pause_marker.unlink()
        _eventually(lambda: len(_read_lines(runs_file)) == 4)
    finally:
        run2_release.touch()
        rc, _, _ = _stop_proc(proc)
    assert rc == 0


def test_replaced_executable_drains_running_tick_and_stops_waiting(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    entrypoint = tmp_path / "slimemold-bin"
    entrypoint.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    entrypoint.chmod(0o700)

    tick_started = tmp_path / "tick_started"
    tick_release = tmp_path / "tick_release"
    tick_finished = tmp_path / "tick_finished"
    nudge_ran = tmp_path / "nudge_ran"
    waiting_pid_file = tmp_path / "waiting_pid"

    tick_code = """
import sys, time
from pathlib import Path
started, release, finished = map(Path, sys.argv[1:])
started.touch()
while not release.exists():
    time.sleep(0.02)
finished.touch()
"""
    nudge_code = """
import sys
from pathlib import Path
Path(sys.argv[1]).touch()
"""
    waiting_code = """
import os, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
"""
    cfg: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": str(entrypoint),
        "timed_lanes": [
            {
                "name": "tick",
                "interval_secs": 30.0,
                "primary_step": "tick",
                "steps": [
                    _py_step(
                        "tick",
                        tick_code,
                        args=(str(tick_started), str(tick_release), str(tick_finished)),
                        timeout_secs=10.0,
                        preserve_on_drain=True,
                    ),
                    _py_step("nudge", nudge_code, args=(str(nudge_ran),)),
                ],
            }
        ],
        "always_on_lanes": [
            {
                "name": "waiting",
                "step": _py_step(
                    "waiting",
                    waiting_code,
                    args=(str(waiting_pid_file),),
                    timeout_secs=0.0,
                    log_name="waiting.log",
                ),
            }
        ],
        "timing": _timing_dict(),
    }
    proc = _launch_supervisor(tmp_path, cfg)
    try:
        _eventually(tick_started.exists)
        waiting_pid = _eventually(
            lambda: (
                int(waiting_pid_file.read_text(encoding="utf-8"))
                if waiting_pid_file.exists()
                and waiting_pid_file.read_text(encoding="utf-8").strip()
                else 0
            )
        )

        next_bin = tmp_path / "slimemold-bin.next"
        next_bin.write_text("#!/bin/sh\n# upgraded\nexit 0\n", encoding="utf-8")
        next_bin.chmod(0o700)
        next_bin.replace(entrypoint)

        _eventually(lambda: not _alive(waiting_pid))
        assert proc.poll() is None
        assert not tick_finished.exists()

        tick_release.touch()
        out, err = proc.communicate(timeout=5)
        assert proc.returncode == 0, f"stderr={err} stdout={out}"
        assert tick_finished.exists()
        assert not nudge_ran.exists()
        st = load_state(state_dir)
        assert st is not None
        assert st.active == ()
        assert st.jobs["tick"].last_exit == 0
    finally:
        tick_release.touch()
        if proc.poll() is None:
            _stop_proc(proc)


def test_sigterm_drains_tick_and_cancels_when_drain_limit_reached(tmp_path: Path) -> None:
    # Case 1: tick finishes cleanly within drain_limit_secs while other lanes stop immediately.
    state_dir = tmp_path / "state1"
    log_dir = tmp_path / "logs1"
    tick_started = tmp_path / "tick1_started"
    tick_release = tmp_path / "tick1_release"
    tick_done = tmp_path / "tick1_done"
    waiting_pid_file = tmp_path / "waiting1_pid"
    poll_pid_file = tmp_path / "poll1_pid"

    tick_code = """
import sys, time
from pathlib import Path
started, release, done = map(Path, sys.argv[1:])
started.touch()
while not release.exists():
    time.sleep(0.02)
done.touch()
"""
    sleeper_code = """
import os, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
"""
    cfg1: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "timed_lanes": [
            {
                "name": "tick",
                "interval_secs": 30.0,
                "steps": [
                    _py_step(
                        "tick",
                        tick_code,
                        args=(str(tick_started), str(tick_release), str(tick_done)),
                        timeout_secs=10.0,
                        preserve_on_drain=True,
                    )
                ],
            },
            {
                "name": "poll",
                "interval_secs": 30.0,
                "steps": [
                    _py_step(
                        "poll",
                        sleeper_code,
                        args=(str(poll_pid_file),),
                        timeout_secs=10.0,
                        log_name="poll.log",
                    )
                ],
            },
        ],
        "always_on_lanes": [
            {
                "name": "waiting",
                "step": _py_step(
                    "waiting",
                    sleeper_code,
                    args=(str(waiting_pid_file),),
                    timeout_secs=0.0,
                    log_name="waiting.log",
                ),
            }
        ],
        "timing": _timing_dict(),
    }
    proc1 = _launch_supervisor(tmp_path, cfg1, name="spec_term1.json")
    try:
        _eventually(tick_started.exists)
        waiting_pid = _eventually(
            lambda: (
                int(waiting_pid_file.read_text(encoding="utf-8"))
                if waiting_pid_file.exists()
                and waiting_pid_file.read_text(encoding="utf-8").strip()
                else 0
            )
        )
        poll_pid = _eventually(
            lambda: (
                int(poll_pid_file.read_text(encoding="utf-8"))
                if poll_pid_file.exists() and poll_pid_file.read_text(encoding="utf-8").strip()
                else 0
            )
        )

        proc1.send_signal(signal.SIGTERM)
        _eventually(lambda: not _alive(waiting_pid) and not _alive(poll_pid))
        assert proc1.poll() is None

        tick_release.touch()
        proc1.communicate(timeout=5)
        assert proc1.returncode == 0
        assert tick_done.exists()
        st1 = load_state(state_dir)
        assert st1 is not None and st1.active == ()
    finally:
        tick_release.touch()
        if proc1.poll() is None:
            _stop_proc(proc1)

    # Case 2: stubborn tick exceeds drain_limit_secs -> logs drain-limit-reached and is killed.
    state_dir2 = tmp_path / "state2"
    log_dir2 = tmp_path / "logs2"
    stubborn_pid_file = tmp_path / "stubborn_pid"
    stubborn_code = """
import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
"""
    short_drain = SupervisorTiming(
        poll_secs=0.02,
        term_grace_secs=0.2,
        shutdown_grace_secs=0.5,
        drain_limit_secs=0.3,
    )
    cfg2: dict[str, object] = {
        "state_dir": str(state_dir2),
        "log_dir": str(log_dir2),
        "entrypoint": None,
        "timed_lanes": [
            {
                "name": "tick",
                "interval_secs": 30.0,
                "steps": [
                    _py_step(
                        "tick",
                        stubborn_code,
                        args=(str(stubborn_pid_file),),
                        timeout_secs=30.0,
                        preserve_on_drain=True,
                    )
                ],
            }
        ],
        "always_on_lanes": [],
        "timing": _timing_dict(short_drain),
    }
    proc2 = _launch_supervisor(tmp_path, cfg2, name="spec_term2.json")
    try:
        stubborn_pid = _eventually(
            lambda: (
                int(stubborn_pid_file.read_text(encoding="utf-8"))
                if stubborn_pid_file.exists()
                and stubborn_pid_file.read_text(encoding="utf-8").strip()
                else 0
            )
        )
        proc2.send_signal(signal.SIGTERM)
        proc2.communicate(timeout=5)
        assert proc2.returncode == 0
        assert not _alive(stubborn_pid)
        ev_list = _read_events(log_dir2 / "tick.log")
        assert any(
            ev.get("event") == "drain-limit-reached" and ev.get("job") == "tick" for ev in ev_list
        )
    finally:
        if proc2.poll() is None:
            _stop_proc(proc2)


_SPAWN_FAMILY_CODE = """
import os, signal, subprocess, sys, time
from pathlib import Path
parent_file, same_file, detached_file = map(Path, sys.argv[1:])
signal.signal(signal.SIGTERM, signal.SIG_IGN)

sub_code = '''
import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
os.setpgid(0, 0)
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
'''
det_code = '''
import os, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
'''
subprocess.Popen(
    [sys.executable, "-c", sub_code, str(same_file)],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=False,
)
subprocess.Popen(
    [sys.executable, "-c", det_code, str(detached_file)],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
parent_file.write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
"""


@pytest.mark.parametrize("mode", ["timeout", "signal", "orphan"])
def test_detached_child_survives_while_same_session_subpgid_killed(
    tmp_path: Path, mode: str
) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    parent_file = tmp_path / "parent"
    same_file = tmp_path / "same"
    detached_file = tmp_path / "detached"

    timeout_secs = 0.35 if mode == "timeout" else 30.0
    cfg: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "timed_lanes": [
            {
                "name": "worker",
                "interval_secs": 30.0,
                "steps": [
                    _py_step(
                        "worker",
                        _SPAWN_FAMILY_CODE,
                        args=(str(parent_file), str(same_file), str(detached_file)),
                        timeout_secs=timeout_secs,
                    )
                ],
            }
        ],
        "always_on_lanes": [],
        "timing": _timing_dict(),
    }
    proc = _launch_supervisor(tmp_path, cfg)
    detached_pid = 0
    parent_pid = 0
    same_pid = 0
    try:
        parent_pid = _eventually(
            lambda: (
                int(parent_file.read_text(encoding="utf-8"))
                if parent_file.exists() and parent_file.read_text(encoding="utf-8").strip()
                else 0
            )
        )
        same_pid = _eventually(
            lambda: (
                int(same_file.read_text(encoding="utf-8"))
                if same_file.exists() and same_file.read_text(encoding="utf-8").strip()
                else 0
            )
        )
        detached_pid = _eventually(
            lambda: (
                int(detached_file.read_text(encoding="utf-8"))
                if detached_file.exists() and detached_file.read_text(encoding="utf-8").strip()
                else 0
            )
        )
        _eventually(lambda: (st := load_state(state_dir)) is not None and len(st.active) == 1)

        if mode == "timeout":
            _eventually(lambda: not _alive(parent_pid) and not _alive(same_pid))
            time.sleep(0.08)
            assert _alive(detached_pid)
            rc, _, _ = _stop_proc(proc)
            assert rc == 0
        elif mode == "signal":
            rc, _, _ = _stop_proc(proc)
            assert rc == 0
            _eventually(lambda: not _alive(parent_pid) and not _alive(same_pid))
            time.sleep(0.08)
            assert _alive(detached_pid)
        else:
            proc.kill()
            proc.wait(timeout=3)
            assert _alive(parent_pid) and _alive(same_pid) and _alive(detached_pid)
            cleaned = cleanup_orphans(state_dir, term_grace_secs=0.2)
            assert cleaned == 1
            _eventually(lambda: not _alive(parent_pid) and not _alive(same_pid))
            time.sleep(0.08)
            assert _alive(detached_pid)
    finally:
        if proc.poll() is None:
            _stop_proc(proc)
        else:
            _close_proc_pipes(proc)
        for pid in (detached_pid, same_pid, parent_pid):
            if pid > 0:
                process_group.signal_group(pid, signal.SIGKILL)


def test_sigkill_orphan_recovery_and_mismatched_start_protection(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    pids_file = tmp_path / "always_pids"

    worker_code = """
import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with Path(sys.argv[1]).open("a", encoding="utf-8") as f:
    f.write(f"{os.getpid()}\\n")
time.sleep(30)
"""
    cfg: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "timed_lanes": [],
        "always_on_lanes": [
            {
                "name": "waiting",
                "step": _py_step(
                    "waiting",
                    worker_code,
                    args=(str(pids_file),),
                    timeout_secs=0.0,
                    log_name="waiting.log",
                ),
            }
        ],
        "timing": _timing_dict(),
    }

    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    proc1 = _launch_supervisor(tmp_path, cfg, name="spec_orphan1.json")
    proc2: subprocess.Popen[str] | None = None
    first_pid = 0
    try:
        first_pid = _eventually(
            lambda: int(_read_lines(pids_file)[0]) if _read_lines(pids_file) else 0
        )
        state1 = _eventually(
            lambda: (
                st
                if (st := load_state(state_dir)) is not None
                and len(st.active) == 1
                and st.active[0].process_start is not None
                else None
            )
        )
        assert state1 is not None
        assert state1.active[0].pid == first_pid

        proc1.kill()
        proc1.wait(timeout=3)
        assert _alive(first_pid)

        # Inject two unverified/mismatched records for the unrelated process before supervisor 2 starts.
        table = process_group.process_table()
        assert table is not None and unrelated.pid in table
        actual_start = int(table[unrelated.pid].start.timestamp())
        augmented = SupervisorState(
            schema_version=state1.schema_version,
            pid=state1.pid,
            started_at=state1.started_at,
            updated_at=state1.updated_at,
            active=(
                state1.active[0],
                ActiveChild(
                    job="reused",
                    step="reused",
                    pid=unrelated.pid,
                    pgid=unrelated.pid,
                    started_at=actual_start + 99,
                    process_start=actual_start + 99,
                ),
                ActiveChild(
                    job="unverified",
                    step="unverified",
                    pid=unrelated.pid,
                    pgid=unrelated.pid,
                    started_at=actual_start,
                    process_start=None,
                ),
            ),
            jobs=state1.jobs,
        )
        save_state(state_dir, augmented)

        proc2 = _launch_supervisor(tmp_path, cfg, name="spec_orphan2.json")
        _eventually(lambda: len(_read_lines(pids_file)) >= 2)
        second_pid = int(_read_lines(pids_file)[1])
        assert second_pid != first_pid
        assert not _alive(first_pid)
        assert _alive(second_pid)
        assert unrelated.poll() is None and _alive(unrelated.pid)
    finally:
        if proc1.poll() is None:
            _stop_proc(proc1)
        else:
            _close_proc_pipes(proc1)
        if proc2 is not None:
            if proc2.poll() is None:
                rc2, _, _ = _stop_proc(proc2)
                assert rc2 == 0
            else:
                _close_proc_pipes(proc2)
        if first_pid > 0:
            process_group.signal_group(first_pid, signal.SIGKILL)
        process_group.signal_group(unrelated.pid, signal.SIGKILL)
        unrelated.wait(timeout=2)


def test_concurrent_supervisor_refused_and_conflict_check_records_error(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"

    cfg1: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "timed_lanes": [],
        "always_on_lanes": [],
        "timing": _timing_dict(),
    }
    proc1 = _launch_supervisor(tmp_path, cfg1, name="spec_live.json")
    try:
        st1 = _eventually(
            lambda: (
                st if (st := load_state(state_dir)) is not None and st.pid == proc1.pid else None
            )
        )
        assert st1 is not None
        assert st1.startup_error is None

        proc2 = _launch_supervisor(tmp_path, cfg1, name="spec_dup.json")
        out2, err2 = proc2.communicate(timeout=5)
        assert proc2.returncode == 1, f"stdout={out2} stderr={err2}"
        assert str(proc1.pid) in err2

        st_after = load_state(state_dir)
        assert st_after is not None
        assert st_after.pid == proc1.pid
        assert st_after.startup_error is None
    finally:
        rc1, _, _ = _stop_proc(proc1)
    assert rc1 == 0

    ran_marker = tmp_path / "should_not_run"
    cfg_conflict: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "conflict_error": "conflicting launchagent already loaded",
        "timed_lanes": [
            {
                "name": "tick",
                "interval_secs": 1.0,
                "steps": [
                    _py_step(
                        "tick",
                        "import sys; from pathlib import Path; Path(sys.argv[1]).touch()",
                        args=(str(ran_marker),),
                    )
                ],
            }
        ],
        "always_on_lanes": [],
        "timing": _timing_dict(),
    }
    proc3 = _launch_supervisor(tmp_path, cfg_conflict, name="spec_conflict.json")
    _, err3 = proc3.communicate(timeout=5)
    assert proc3.returncode == 1
    assert "conflicting launchagent already loaded" in err3
    assert not ran_marker.exists()

    st_conflict = load_state(state_dir)
    assert st_conflict is not None
    assert st_conflict.startup_error is not None
    assert st_conflict.startup_error.message == "conflicting launchagent already loaded"
    assert any(
        ev.get("event") == "supervisor-conflict"
        and ev.get("message") == "conflicting launchagent already loaded"
        for ev in _read_events(log_dir / "tick.log")
    )


def test_live_log_rotation_and_always_on_backoff(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    crash_runs = tmp_path / "crash_runs"

    noisy_code = """
for i in range(12):
    print(f"line-{i:02d}-" + ("x" * 40))
"""
    crash_code = """
import sys
from pathlib import Path
with Path(sys.argv[1]).open("a", encoding="utf-8") as f:
    f.write("crash\\n")
sys.exit(1)
"""
    cfg: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "log_max_bytes": 256,
        "log_backups": 3,
        "timed_lanes": [
            {
                "name": "noisy",
                "interval_secs": 0.08,
                "steps": [_py_step("noisy", noisy_code, log_name="noisy.log")],
            }
        ],
        "always_on_lanes": [
            {
                "name": "flaky",
                "backoff_initial": 0.05,
                "backoff_max": 0.1,
                "stable_secs": 5.0,
                "step": _py_step(
                    "flaky",
                    crash_code,
                    args=(str(crash_runs),),
                    timeout_secs=0.0,
                    log_name="flaky.log",
                ),
            }
        ],
        "timing": _timing_dict(),
    }
    proc = _launch_supervisor(tmp_path, cfg)
    try:
        _eventually((log_dir / "noisy.log.3").exists)
        assert (log_dir / "noisy.log").exists()
        assert (log_dir / "noisy.log.1").exists()
        assert (log_dir / "noisy.log.2").exists()
        assert not (log_dir / "noisy.log.4").exists()
        for suffix in ("", ".1", ".2", ".3"):
            content = (log_dir / f"noisy.log{suffix}").read_text(encoding="utf-8")
            assert "line-" in content

        _eventually(
            lambda: (st := load_state(state_dir)) is not None and st.jobs["flaky"].restarts >= 3
        )
    finally:
        rc, _, _ = _stop_proc(proc)
    assert rc == 0


def test_validate_spec_rejects_invalid_inputs(tmp_path: Path) -> None:
    step = StepSpec(name="s", argv=("true",), env={}, timeout_secs=1.0, log_name="tick.log")

    def make_spec(
        *,
        timed: tuple[TimedLaneSpec, ...] = (),
        always: tuple[AlwaysOnLaneSpec, ...] = (),
        timing: SupervisorTiming | None = None,
    ) -> SupervisorSpec:
        return SupervisorSpec(
            state_dir=tmp_path / "state",
            log_dir=tmp_path / "logs",
            entrypoint=None,
            timed_lanes=timed,
            always_on_lanes=always,
            timing=timing or SupervisorTiming(),
        )

    invalid_cases: list[tuple[SupervisorSpec, str]] = [
        (
            make_spec(
                timed=(TimedLaneSpec(name="dup", interval_secs=1.0, steps=(step,)),),
                always=(AlwaysOnLaneSpec(name="dup", step=step),),
            ),
            "duplicate",
        ),
        (
            make_spec(
                timed=(TimedLaneSpec(name="a", interval_secs=1.0, steps=(step,)),),
                always=(AlwaysOnLaneSpec(name="b", step=step),),
            ),
            "duplicate step",
        ),
        (make_spec(timing=SupervisorTiming(poll_secs=0.0)), "poll_secs"),
        (make_spec(timing=SupervisorTiming(shutdown_grace_secs=-0.1)), "shutdown_grace_secs"),
        (
            make_spec(timed=(TimedLaneSpec(name="t", interval_secs=0.0, steps=(step,)),)),
            "interval_secs",
        ),
        (
            make_spec(
                timed=(
                    TimedLaneSpec(
                        name="t", interval_secs=1.0, steps=(step,), wait_for_lane_limit_secs=-1.0
                    ),
                ),
            ),
            "wait_for_lane_limit_secs",
        ),
        (
            make_spec(
                timed=(
                    TimedLaneSpec(
                        name="t",
                        interval_secs=1.0,
                        steps=(
                            StepSpec(
                                name="s",
                                argv=("true",),
                                env={},
                                timeout_secs=-1.0,
                                log_name="t.log",
                            ),
                        ),
                    ),
                ),
            ),
            "timeout_secs",
        ),
        (
            make_spec(
                always=(
                    AlwaysOnLaneSpec(name="a", step=step, backoff_initial=0.0, backoff_max=1.0),
                ),
            ),
            "backoff_initial",
        ),
        (
            make_spec(
                always=(
                    AlwaysOnLaneSpec(name="a", step=step, backoff_initial=2.0, backoff_max=1.0),
                ),
            ),
            "backoff_max",
        ),
        (
            make_spec(
                always=(AlwaysOnLaneSpec(name="a", step=step, stable_secs=-0.5),),
            ),
            "stable_secs",
        ),
    ]
    for spec, pattern in invalid_cases:
        with pytest.raises(ValueError, match=pattern):
            run_supervisor(spec)


def test_inproc_supervisor_full_lifecycle_and_primary_step_failure_preservation(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    entrypoint = _make_entrypoint(tmp_path / "entry")
    pause_marker = tmp_path / "pause"
    poll_marker = tmp_path / "poll.toml"
    tick_runs = tmp_path / "tick_runs"
    nudge_runs = tmp_path / "nudge_runs"
    poll_runs = tmp_path / "poll_runs"
    wait_runs = tmp_path / "wait_runs"
    hang_pid_file = tmp_path / "hang_pid"

    tick_code = """
import sys
from pathlib import Path
with Path(sys.argv[1]).open("a", encoding="utf-8") as f:
    f.write("t\\n")
print("tick-log-line-" + ("a" * 80))
sys.exit(3)
"""
    nudge_code = """
import sys
from pathlib import Path
with Path(sys.argv[1]).open("a", encoding="utf-8") as f:
    f.write("n\\n")
"""
    poll_code = """
import sys
from pathlib import Path
with Path(sys.argv[1]).open("a", encoding="utf-8") as f:
    f.write("p\\n")
"""
    hang_code = """
import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
"""
    wait_code = """
import sys, time
from pathlib import Path
runs = Path(sys.argv[1])
count = len(runs.read_text(encoding="utf-8").splitlines()) + 1 if runs.exists() else 1
with runs.open("a", encoding="utf-8") as f:
    f.write(f"w-{count}\\n")
if count == 1:
    sys.exit(1)
time.sleep(0.15)
if count == 2:
    sys.exit(1)
time.sleep(30)
"""

    def fail_builder(_step: StepSpec) -> tuple[tuple[str, ...], dict[str, str]]:
        raise ValueError("missing required secret: SECRET_NAME")

    spec = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=entrypoint,
        pause_marker=pause_marker,
        log_max_bytes=200,
        log_backups=2,
        timing=SupervisorTiming(
            poll_secs=0.02,
            term_grace_secs=0.2,
            shutdown_grace_secs=0.5,
            drain_limit_secs=0.3,
        ),
        timed_lanes=(
            TimedLaneSpec(
                name="tick",
                interval_secs=60.0,
                primary_step="tick",
                trigger_on_pause_change=True,
                steps=(
                    StepSpec(
                        name="tick",
                        argv=(sys.executable, "-u", "-c", tick_code, str(tick_runs)),
                        env=_base_env(),
                        timeout_secs=3.0,
                        log_name="tick.log",
                        preserve_on_drain=True,
                    ),
                    _step_spec("nudge", nudge_code, args=(str(nudge_runs),), timeout_secs=3.0),
                ),
            ),
            TimedLaneSpec(
                name="poll",
                interval_secs=0.08,
                wait_for_lane="tick",
                wait_for_lane_limit_secs=0.2,
                steps=(
                    StepSpec(
                        name="poll",
                        argv=(sys.executable, "-u", "-c", poll_code, str(poll_runs)),
                        env=_base_env(),
                        timeout_secs=3.0,
                        log_name="poll.log",
                        when_exists=poll_marker,
                    ),
                ),
            ),
            TimedLaneSpec(
                name="hang",
                interval_secs=30.0,
                steps=(
                    _step_spec(
                        "hang",
                        hang_code,
                        args=(str(hang_pid_file),),
                        timeout_secs=0.2,
                        log_name="hang.log",
                    ),
                ),
            ),
            TimedLaneSpec(
                name="bad_secret",
                interval_secs=30.0,
                steps=(
                    StepSpec(
                        name="bad_secret",
                        argv=("true",),
                        env=_base_env(),
                        timeout_secs=1.0,
                        log_name="secret.log",
                        secret_env_builder=fail_builder,
                    ),
                ),
            ),
            TimedLaneSpec(
                name="missing_bin",
                interval_secs=30.0,
                steps=(
                    StepSpec(
                        name="missing_bin",
                        argv=(str(tmp_path / "no-such-binary"),),
                        env=_base_env(),
                        timeout_secs=1.0,
                        log_name="missing.log",
                    ),
                ),
            ),
        ),
        always_on_lanes=(
            AlwaysOnLaneSpec(
                name="waiting",
                backoff_initial=0.04,
                backoff_max=0.1,
                stable_secs=0.1,
                step=_step_spec(
                    "waiting",
                    wait_code,
                    args=(str(wait_runs),),
                    timeout_secs=0.0,
                    log_name="waiting.log",
                ),
            ),
        ),
    )

    thread, results = _start_inproc_supervisor(spec)
    try:
        # Wait for initial tick (exit 3) -> nudge (exit 0), hang timeout, bad_secret, waiting restarts.
        _eventually(
            lambda: (
                (st := load_state(state_dir)) is not None
                and st.jobs["nudge"].last_exit == 0
                and st.jobs["hang"].last_status == "timeout"
                and st.jobs["bad_secret"].last_status == "start_failed"
                and st.jobs["missing_bin"].last_status == "start_failed"
                and st.jobs["poll"].last_status == "skipped"
                and st.jobs["waiting"].restarts >= 2
            )
        )
        st = load_state(state_dir)
        assert st is not None
        assert st.jobs["tick"].last_exit == 3
        assert st.jobs["tick"].last_status == "failed"
        assert st.jobs["nudge"].last_exit == 0
        assert st.jobs["nudge"].last_status == "ok"
        hang_pid = int(hang_pid_file.read_text(encoding="utf-8"))
        assert not _alive(hang_pid)

        # Trigger poll via when_exists and tick via pause marker.
        poll_marker.write_text("ok\n", encoding="utf-8")
        pause_marker.write_text("paused\n", encoding="utf-8")
        _eventually(lambda: len(_read_lines(poll_runs)) >= 1 and len(_read_lines(tick_runs)) >= 2)
    finally:
        _replace_entrypoint(entrypoint)
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert results == [0]
    final_state = load_state(state_dir)
    assert final_state is not None
    assert final_state.active == ()


def test_inproc_conflict_check_and_state_edge_cases(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"

    conflict_spec = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=None,
        timed_lanes=(),
        always_on_lanes=(),
        timing=_FAST_TIMING,
        conflict_check=lambda: "conflict detected",
    )
    assert run_supervisor(conflict_spec) == 1
    st = load_state(state_dir)
    assert st is not None and st.startup_error is not None
    assert st.startup_error.message == "conflict detected"

    # Symlink lock rejected.
    sym_state = tmp_path / "sym_state"
    sym_state.mkdir()
    real_lock = tmp_path / "real.lock"
    real_lock.touch()
    (sym_state / "clock-supervisor.lock").symlink_to(real_lock)
    with pytest.raises(ValueError, match="symlink"):
        SupervisorLock(sym_state).acquire()

    # cleanup_orphans handles corrupt JSON, unverified records, and unavailable process_table.
    orphan_dir = tmp_path / "orphans"
    orphan_dir.mkdir(mode=0o700)
    (orphan_dir / STATE_FILENAME).write_text("{corrupt", encoding="utf-8")
    (orphan_dir / STATE_FILENAME).chmod(0o600)
    logged: list[dict[str, object]] = []
    assert cleanup_orphans(orphan_dir, term_grace_secs=0.1, log=logged.append) == 0
    assert any(ev.get("event") == "supervisor-state-corrupt" for ev in logged)

    save_state(
        orphan_dir,
        SupervisorState(
            schema_version=SCHEMA_VERSION,
            pid=1,
            started_at=1,
            updated_at=1,
            active=(
                ActiveChild(
                    job="a", step="a", pid=999999, pgid=999999, started_at=1, process_start=None
                ),
                ActiveChild(
                    job="b", step="b", pid=999998, pgid=999998, started_at=1, process_start=12345
                ),
            ),
            jobs={},
        ),
    )

    def fail_ps(*, timeout: float = 3.0) -> dict[int, Process]:
        raise OSError(f"blocked ({timeout})")

    logged.clear()
    with pytest.raises(RuntimeError, match="process table unavailable"):
        cleanup_orphans(orphan_dir, term_grace_secs=0.1, log=logged.append, read_processes=fail_ps)
    reasons = {ev.get("reason") for ev in logged if ev.get("event") == "supervisor-orphan-skipped"}
    assert reasons == {"unverified", "process-table-unavailable"}

    # cleanup_orphans re-raises on symlink state file.
    real_state = tmp_path / "real_state.json"
    real_state.write_text("{}", encoding="utf-8")
    (orphan_dir / STATE_FILENAME).unlink()
    (orphan_dir / STATE_FILENAME).symlink_to(real_state)
    with pytest.raises(ValueError, match="refusing"):
        cleanup_orphans(orphan_dir)


def test_inproc_drain_limit_and_wait_for_lane_expiry(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    entrypoint = _make_entrypoint(tmp_path / "entry")
    tick_started = tmp_path / "tick_started"
    poll_started = tmp_path / "poll_started"

    tick_code = """
import signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[1]).touch()
time.sleep(30)
"""
    poll_code = """
import sys
from pathlib import Path
Path(sys.argv[1]).touch()
"""
    spec = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=entrypoint,
        timing=SupervisorTiming(
            poll_secs=0.02,
            term_grace_secs=0.2,
            shutdown_grace_secs=0.5,
            drain_limit_secs=0.25,
        ),
        timed_lanes=(
            TimedLaneSpec(
                name="main",
                interval_secs=30.0,
                primary_step="tick",
                steps=(
                    StepSpec(
                        name="tick",
                        argv=(sys.executable, "-u", "-c", tick_code, str(tick_started)),
                        env=_base_env(),
                        timeout_secs=30.0,
                        log_name="tick.log",
                        preserve_on_drain=True,
                    ),
                ),
            ),
            TimedLaneSpec(
                name="poll",
                interval_secs=30.0,
                wait_for_lane="main",
                wait_for_lane_limit_secs=0.2,
                steps=(
                    _step_spec(
                        "poll",
                        poll_code,
                        args=(str(poll_started),),
                        timeout_secs=3.0,
                        log_name="poll.log",
                    ),
                ),
            ),
        ),
        always_on_lanes=(),
    )
    thread, results = _start_inproc_supervisor(spec)
    try:
        _eventually(tick_started.exists)
        _eventually(poll_started.exists)
        _replace_entrypoint(entrypoint)
        thread.join(timeout=5)
    finally:
        if thread.is_alive():
            _replace_entrypoint(entrypoint)
            thread.join(timeout=5)

    assert results == [0]
    ev_list = _read_events(log_dir / "tick.log")
    assert any(ev.get("event") == "poll-wait-expired" for ev in ev_list)
    assert any(
        ev.get("event") == "drain-limit-reached" and ev.get("job") == "main" for ev in ev_list
    )


@pytest.mark.parametrize("mode", ["timeout", "signal"])
def test_same_pgid_child_ignoring_sigterm_killed_after_leader_exits(
    tmp_path: Path, mode: str
) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    leader_file = tmp_path / "leader"
    survivor_file = tmp_path / "survivor"

    # Leader handles SIGTERM by exiting immediately, while its same-pgid child ignores SIGTERM.
    spawn_same_pgid_code = """
import os, signal, subprocess, sys, time
from pathlib import Path

leader_file, survivor_file = map(Path, sys.argv[1:])
survivor_code = '''
import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
'''
subprocess.Popen(
    [sys.executable, "-c", survivor_code, str(survivor_file)],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=False,
)
leader_file.write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
"""
    timeout_secs = 0.2 if mode == "timeout" else 30.0
    cfg: dict[str, object] = {
        "state_dir": str(state_dir),
        "log_dir": str(log_dir),
        "entrypoint": None,
        "timed_lanes": [
            {
                "name": "worker",
                "interval_secs": 30.0,
                "steps": [
                    _py_step(
                        "worker",
                        spawn_same_pgid_code,
                        args=(str(leader_file), str(survivor_file)),
                        timeout_secs=timeout_secs,
                    )
                ],
            }
        ],
        "always_on_lanes": [],
        "timing": _timing_dict(),
    }
    proc = _launch_supervisor(tmp_path, cfg)
    leader_pid = 0
    survivor_pid = 0
    try:
        leader_pid = _eventually(
            lambda: (
                int(leader_file.read_text(encoding="utf-8"))
                if leader_file.exists() and leader_file.read_text(encoding="utf-8").strip()
                else 0
            )
        )
        survivor_pid = _eventually(
            lambda: (
                int(survivor_file.read_text(encoding="utf-8"))
                if survivor_file.exists() and survivor_file.read_text(encoding="utf-8").strip()
                else 0
            )
        )
        if mode == "timeout":
            _eventually(lambda: not _alive(leader_pid) and not _alive(survivor_pid))
            rc, _, _ = _stop_proc(proc)
            assert rc == 0
        else:
            rc, _, _ = _stop_proc(proc)
            assert rc == 0
            assert not _alive(leader_pid)
            assert not _alive(survivor_pid)
    finally:
        if proc.poll() is None:
            _stop_proc(proc)
        else:
            _close_proc_pipes(proc)
        for pid in (survivor_pid, leader_pid):
            if pid > 0:
                process_group.signal_group(pid, signal.SIGKILL)


def test_pending_group_kill_retries_after_transient_ps_failure_and_missing_leader_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    entrypoint = _make_entrypoint(tmp_path / "entry")
    subpgid_file = tmp_path / "subpgid"
    stubborn_pid_file = tmp_path / "stubborn_pid"

    # Case A: leader exits on SIGTERM while a sub-pgid child ignores SIGTERM;
    # finish_cancel sees 3 consecutive ps failures (so process_table() returns None
    # and finish_cancel returns False + advances kill_at_mono) before succeeding on retry.
    leader_with_subpgid_code = """
import os, signal, subprocess, sys, time
from pathlib import Path
sub_file = Path(sys.argv[1])
sub_code = '''
import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
os.setpgid(0, 0)
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
'''
subprocess.Popen(
    [sys.executable, "-c", sub_code, str(sub_file)],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=False,
)
time.sleep(30)
"""
    # Case B: ps omits the live leader during cancel; child still receives SIGTERM/SIGKILL.
    stubborn_code = """
import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
"""
    finish_phase_failures = {"remaining": 0, "armed": True}
    finish_results: list[tuple[bool, float]] = []
    real_finish_cancel = process_group.finish_cancel

    def tracked_finish_cancel(
        pgid: int,
        handle: process_group.CancelHandle,
        *,
        read_processes: process_group.ProcessReader = processes,
        same_session_only: bool = False,
        expected_start: int | None = None,
    ) -> bool:
        if handle.groups and finish_phase_failures["armed"]:
            finish_phase_failures["armed"] = False
            finish_phase_failures["remaining"] = 3
        started_call = time.monotonic()
        ok = real_finish_cancel(
            pgid,
            handle,
            read_processes=read_processes,
            same_session_only=same_session_only,
            expected_start=expected_start,
        )
        if handle.groups:
            finish_results.append((ok, started_call))
        return ok

    monkeypatch.setattr(process_group, "finish_cancel", tracked_finish_cancel)

    def controlled_processes(*, timeout: float = 3.0) -> dict[int, Process]:
        table = processes(timeout=timeout)
        if stubborn_pid_file.exists():
            raw_stubborn = stubborn_pid_file.read_text(encoding="utf-8").strip()
            if raw_stubborn:
                table.pop(int(raw_stubborn), None)
        if finish_phase_failures["remaining"] > 0:
            finish_phase_failures["remaining"] -= 1
            raise OSError("transient ps failure")
        return table

    spec = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=entrypoint,
        timing=SupervisorTiming(
            poll_secs=0.02,
            term_grace_secs=0.15,
            shutdown_grace_secs=3.0,
            drain_limit_secs=0.5,
        ),
        timed_lanes=(
            TimedLaneSpec(
                name="sub",
                interval_secs=30.0,
                steps=(
                    _step_spec(
                        "sub",
                        leader_with_subpgid_code,
                        args=(str(subpgid_file),),
                        timeout_secs=0.25,
                    ),
                ),
            ),
            TimedLaneSpec(
                name="omitted",
                interval_secs=30.0,
                steps=(
                    _step_spec(
                        "omitted",
                        stubborn_code,
                        args=(str(stubborn_pid_file),),
                        timeout_secs=0.25,
                        log_name="omitted.log",
                    ),
                ),
            ),
        ),
        always_on_lanes=(),
    )

    results: list[int] = []
    thread = threading.Thread(
        target=lambda: results.append(run_supervisor(spec, read_processes=controlled_processes)),
        daemon=True,
    )
    thread.start()
    sub_pid = 0
    stubborn_pid = 0
    try:
        sub_pid = _eventually(
            lambda: (
                int(subpgid_file.read_text(encoding="utf-8"))
                if subpgid_file.exists() and subpgid_file.read_text(encoding="utf-8").strip()
                else 0
            )
        )
        stubborn_pid = _eventually(
            lambda: (
                int(stubborn_pid_file.read_text(encoding="utf-8"))
                if stubborn_pid_file.exists()
                and stubborn_pid_file.read_text(encoding="utf-8").strip()
                else 0
            )
        )
        _eventually(
            lambda: (
                (st := load_state(state_dir)) is not None
                and st.jobs["sub"].last_status == "timeout"
            ),
            seconds=6.0,
        )
        _eventually(
            lambda: (
                (st := load_state(state_dir)) is not None
                and st.jobs["omitted"].last_status == "timeout"
            ),
            seconds=6.0,
        )
        _eventually(lambda: not _alive(sub_pid) and not _alive(stubborn_pid), seconds=6.0)
    finally:
        _replace_entrypoint(entrypoint)
        thread.join(timeout=5)
        for pid in (sub_pid, stubborn_pid):
            if pid > 0:
                process_group.signal_group(pid, signal.SIGKILL)

    assert not thread.is_alive()
    assert results == [0]
    assert [ok for ok, _ in finish_results] == [False, True]
    assert finish_results[1][1] - finish_results[0][1] >= 0.45


def test_shutdown_grace_secs_caps_shutdown_wait(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    entrypoint = _make_entrypoint(tmp_path / "entry")
    pid_file = tmp_path / "pid"

    stubborn_code = """
import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
"""
    spec = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=entrypoint,
        timing=SupervisorTiming(
            poll_secs=0.02,
            term_grace_secs=8.0,
            shutdown_grace_secs=0.15,
            drain_limit_secs=1.0,
        ),
        timed_lanes=(
            TimedLaneSpec(
                name="worker",
                interval_secs=30.0,
                steps=(
                    _step_spec("worker", stubborn_code, args=(str(pid_file),), timeout_secs=30.0),
                ),
            ),
        ),
        always_on_lanes=(),
    )
    thread, results = _start_inproc_supervisor(spec)
    worker_pid = 0
    try:
        worker_pid = _eventually(
            lambda: (
                int(pid_file.read_text(encoding="utf-8"))
                if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip()
                else 0
            )
        )
        started_shutdown = time.monotonic()
        _replace_entrypoint(entrypoint)
        thread.join(timeout=6.0)
        elapsed = time.monotonic() - started_shutdown
    finally:
        if thread.is_alive():
            _replace_entrypoint(entrypoint)
            thread.join(timeout=5)
        if worker_pid > 0:
            process_group.signal_group(worker_pid, signal.SIGKILL)

    assert not thread.is_alive()
    assert results == [0]
    assert elapsed < 4.5
    _eventually(lambda: not _alive(worker_pid))
    assert any(
        ev.get("event") == "supervisor-shutdown-timeout"
        for ev in _read_events(log_dir / "tick.log")
    )


def test_partial_line_and_oversized_utf8_flush_preserve_jsonl_events(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    entrypoint = _make_entrypoint(tmp_path / "entry")
    done_marker = tmp_path / "done"

    partial_and_big_code = """
import sys
from pathlib import Path

# 65535 ASCII bytes + 3-byte UTF-8 euro sign crosses 64 KiB boundary mid-character,
# then a final partial fragment with no trailing newline.
sys.stdout.buffer.write((b"a" * 65535) + "€".encode("utf-8") + b"\\n")
sys.stdout.buffer.write(b"partial-without-newline")
sys.stdout.buffer.flush()
Path(sys.argv[1]).touch()
"""
    spec = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=entrypoint,
        timing=_FAST_TIMING,
        timed_lanes=(
            TimedLaneSpec(
                name="emit",
                interval_secs=30.0,
                steps=(
                    _step_spec(
                        "emit",
                        partial_and_big_code,
                        args=(str(done_marker),),
                        timeout_secs=5.0,
                        log_name="tick.log",
                    ),
                ),
            ),
        ),
        always_on_lanes=(),
    )
    thread, results = _start_inproc_supervisor(spec)
    try:
        _eventually(done_marker.exists)
        _eventually(
            lambda: (
                (st := load_state(state_dir)) is not None and st.jobs["emit"].last_status == "ok"
            )
        )
    finally:
        _replace_entrypoint(entrypoint)
        thread.join(timeout=5)

    assert results == [0]
    raw_bytes = (log_dir / "tick.log").read_bytes()
    decoded = raw_bytes.decode("utf-8")
    assert "\ufffd" not in decoded
    assert "€" in decoded
    lines = decoded.splitlines()
    assert "partial-without-newline" in lines
    events_list = _read_events(log_dir / "tick.log")
    assert any(ev.get("event") == "supervisor-stopped" for ev in events_list)


def test_log_write_failure_in_close_child_pipe_completes_cleanup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    entrypoint = _make_entrypoint(tmp_path / "entry")
    ready = tmp_path / "ready"

    partial_hold_code = """
import sys, time
from pathlib import Path
sys.stdout.write("buffered-before-failure")
sys.stdout.flush()
Path(sys.argv[1]).touch()
time.sleep(30)
"""
    spec = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=entrypoint,
        timing=_FAST_TIMING,
        timed_lanes=(
            TimedLaneSpec(
                name="badlog",
                interval_secs=30.0,
                steps=(
                    _step_spec(
                        "badlog",
                        partial_hold_code,
                        args=(str(ready),),
                        timeout_secs=30.0,
                        log_name="bad.log",
                    ),
                ),
            ),
        ),
        always_on_lanes=(),
    )
    thread, results = _start_inproc_supervisor(spec)
    target = tmp_path / "symlink_target"
    try:
        _eventually(ready.exists)
        # Replace bad.log with a symlink so RotatingLog.write raises OSError on flush;
        # the supervisor must report to stderr without crashing or writing through the symlink.
        target.touch()
        bad_log = log_dir / "bad.log"
        bad_log.unlink(missing_ok=True)
        bad_log.symlink_to(target)

        _replace_entrypoint(entrypoint)
        thread.join(timeout=5)
    finally:
        if thread.is_alive():
            _replace_entrypoint(entrypoint)
            thread.join(timeout=5)

    assert not thread.is_alive()
    assert results == [0]
    assert target.read_bytes() == b""
    assert "log:bad.log write failed" in capsys.readouterr().err
    assert load_state(state_dir) is not None
    with SupervisorLock(state_dir):
        pass


def _make_dummy_running_child(
    lane_name: str,
    step: StepSpec,
    proc: subprocess.Popen[bytes],
    started_mono: float,
) -> _RunningChild:
    return _RunningChild(
        lane_name=lane_name,
        lane_kind="always_on",
        step=step,
        proc=proc,
        pid=proc.pid,
        pgid=proc.pid,
        started_at=1000,
        started_mono=started_mono,
        deadline_mono=None,
        process_start=None,
        pipe_fd=None,
    )


def test_always_on_backoff_progression_reset_and_distinct_step_snapshots(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    entrypoint = _make_entrypoint(tmp_path / "entry")
    marker = tmp_path / "enable_worker"

    spec = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=entrypoint,
        timing=_FAST_TIMING,
        timed_lanes=(),
        always_on_lanes=(
            AlwaysOnLaneSpec(
                name="worker_lane",
                backoff_initial=1.0,
                backoff_max=4.0,
                stable_secs=30.0,
                step=StepSpec(
                    name="worker_step",
                    argv=(sys.executable, "-c", "import sys; sys.exit(1)"),
                    env=_base_env(),
                    timeout_secs=0.0,
                    log_name="worker.log",
                    when_exists=marker,
                ),
            ),
            AlwaysOnLaneSpec(
                name="broken_lane",
                backoff_initial=0.5,
                backoff_max=1.0,
                stable_secs=1.0,
                step=StepSpec(
                    name="broken_step",
                    argv=(str(tmp_path / "missing-executable"),),
                    env=_base_env(),
                    timeout_secs=0.0,
                    log_name="broken.log",
                ),
            ),
        ),
    )

    # Part 1: verify distinct lane + step snapshots for skipped and start_failed in real run.
    thread, results = _start_inproc_supervisor(spec)
    try:
        _eventually(
            lambda: (
                (st := load_state(state_dir)) is not None
                and st.jobs["worker_lane"].last_status == "skipped"
                and st.jobs["worker_step"].last_status == "skipped"
                and st.jobs["broken_lane"].last_status == "start_failed"
                and st.jobs["broken_step"].last_status == "start_failed"
            )
        )
    finally:
        _replace_entrypoint(entrypoint)
        thread.join(timeout=5)
    assert results == [0]

    # Part 2: deterministic backoff progression, capping, and reset after stable_secs.
    sup = _Supervisor(spec)
    dummy_proc = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    dummy_proc.wait(timeout=2)
    try:
        lane = sup._always_on[0]
        for started_mono, ended_mono, expected_next, expected_backoff in (
            (100.0, 100.5, 101.5, 2.0),
            (101.5, 102.0, 104.0, 4.0),
            (104.0, 104.5, 108.5, 4.0),
            (108.5, 140.0, 141.0, 2.0),
        ):
            child = _make_dummy_running_child(
                lane.spec.name, lane.spec.step, dummy_proc, started_mono
            )
            lane.active = child
            sup._handle_always_on_exit(lane, child, 1, ended_mono)
            assert lane.next_start == pytest.approx(expected_next)
            assert lane.backoff == pytest.approx(expected_backoff)
        assert lane.restarts == 4
        assert sup._jobs["worker_lane"].last_exit == 1
        assert sup._jobs["worker_step"].last_exit == 1
    finally:
        if dummy_proc.stdout is not None:
            dummy_proc.stdout.close()
        sup._selector.close()
        os.close(sup._wake_r)
        os.close(sup._wake_w)


def test_cleanup_orphans_skips_finish_cancel_when_orphan_exits_on_sigterm(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    pid_file = tmp_path / "orphan_pid"
    launcher_code = """
import subprocess, sys
from pathlib import Path
p = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(30)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
Path(sys.argv[1]).write_text(str(p.pid), encoding="utf-8")
"""
    subprocess.run(
        [sys.executable, "-c", launcher_code, str(pid_file)],
        check=True,
        timeout=5,
    )
    orphan_pid = int(pid_file.read_text(encoding="utf-8"))
    ps_calls = 0

    def counting_processes(*, timeout: float = 3.0) -> dict[int, Process]:
        nonlocal ps_calls
        ps_calls += 1
        return processes(timeout=timeout)

    try:
        table = process_group.process_table()
        assert table is not None and orphan_pid in table
        started = int(table[orphan_pid].start.timestamp())
        save_state(
            state_dir,
            SupervisorState(
                schema_version=SCHEMA_VERSION,
                pid=99999,
                started_at=started,
                updated_at=started,
                active=(
                    ActiveChild(
                        job="clean",
                        step="clean",
                        pid=orphan_pid,
                        pgid=orphan_pid,
                        started_at=started,
                        process_start=started,
                    ),
                ),
                jobs={},
            ),
        )
        cleaned = cleanup_orphans(
            state_dir,
            term_grace_secs=1.0,
            read_processes=counting_processes,
        )
        assert cleaned == 1
        assert ps_calls == 1
        assert not _alive(orphan_pid)
    finally:
        process_group.signal_group(orphan_pid, signal.SIGKILL)


def test_run_supervisor_refuses_start_and_preserves_active_when_orphan_ps_unavailable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    active = (
        ActiveChild(
            job="tick",
            step="tick",
            pid=999998,
            pgid=999998,
            started_at=100,
            process_start=100,
        ),
    )
    save_state(
        state_dir,
        SupervisorState(
            schema_version=SCHEMA_VERSION,
            pid=1111,
            started_at=90,
            updated_at=100,
            active=active,
            jobs={},
        ),
    )

    def fail_ps(*, timeout: float = 3.0) -> dict[int, Process]:
        raise OSError("ps unavailable")

    spec = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=None,
        timed_lanes=(),
        always_on_lanes=(),
        timing=_FAST_TIMING,
    )
    rc = run_supervisor(spec, read_processes=fail_ps)
    assert rc == 1
    assert "process table unavailable" in capsys.readouterr().err
    persisted = load_state(state_dir)
    assert persisted is not None
    assert persisted.active == active
    assert persisted.startup_error is not None
    assert "process table unavailable" in persisted.startup_error.message


def test_recent_failures_persist_across_later_success_and_restart(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    entrypoint = _make_entrypoint(tmp_path / "entry")
    counter_file = tmp_path / "count"

    flaky_code = """
import sys
from pathlib import Path
p = Path(sys.argv[1])
n = int(p.read_text(encoding="utf-8")) + 1 if p.exists() else 1
p.write_text(str(n), encoding="utf-8")
sys.exit(2 if n == 1 else 0)
"""
    spec = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=entrypoint,
        timing=_FAST_TIMING,
        timed_lanes=(
            TimedLaneSpec(
                name="tick",
                interval_secs=0.06,
                steps=(_step_spec("tick", flaky_code, args=(str(counter_file),)),),
            ),
        ),
        always_on_lanes=(),
    )
    thread, results = _start_inproc_supervisor(spec)
    try:
        _eventually(
            lambda: (
                (st := load_state(state_dir)) is not None
                and st.jobs["tick"].last_exit == 0
                and len(st.recent_failures) == 1
            )
        )
    finally:
        _replace_entrypoint(entrypoint)
        thread.join(timeout=5)
    assert results == [0]

    # Restarting the supervisor preserves recent_failures from prior state.
    entrypoint2 = _make_entrypoint(tmp_path / "entry2")
    restarted_ran = tmp_path / "restarted_ran"
    spec2 = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=entrypoint2,
        timing=_FAST_TIMING,
        timed_lanes=(
            TimedLaneSpec(
                name="tick",
                interval_secs=30.0,
                steps=(
                    _step_spec(
                        "tick",
                        "import sys; from pathlib import Path; Path(sys.argv[1]).touch()",
                        args=(str(restarted_ran),),
                    ),
                ),
            ),
        ),
        always_on_lanes=(),
    )
    thread2, results2 = _start_inproc_supervisor(spec2)
    try:
        _eventually(restarted_ran.exists)
        _eventually(
            lambda: (st := load_state(state_dir)) is not None and st.jobs["tick"].last_exit == 0
        )
    finally:
        _replace_entrypoint(entrypoint2)
        thread2.join(timeout=5)
    assert results2 == [0]
    after_restart = load_state(state_dir)
    assert after_restart is not None
    assert len(after_restart.recent_failures) == 1
    assert after_restart.recent_failures[0].job == "tick"
    assert after_restart.recent_failures[0].exit == 2
    assert after_restart.recent_failures[0].status == "failed"


def test_skip_while_paused_skips_extra_lane_until_unpaused(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    entrypoint = _make_entrypoint(tmp_path / "entry")
    ran_marker = tmp_path / "ran"
    paused = {"flag": True}

    spec = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=entrypoint,
        timing=_FAST_TIMING,
        paused_check=lambda: paused["flag"],
        timed_lanes=(
            TimedLaneSpec(
                name="extra",
                interval_secs=0.05,
                skip_while_paused=True,
                steps=(
                    _step_spec(
                        "extra",
                        "import sys; from pathlib import Path; Path(sys.argv[1]).touch()",
                        args=(str(ran_marker),),
                        log_name="extra.log",
                    ),
                ),
            ),
        ),
        always_on_lanes=(),
    )
    thread, results = _start_inproc_supervisor(spec)
    try:
        _eventually(
            lambda: (
                (st := load_state(state_dir)) is not None
                and st.jobs["extra"].last_status == "paused"
            )
        )
        assert not ran_marker.exists()
        assert any(ev.get("event") == "job-paused" for ev in _read_events(log_dir / "extra.log"))

        paused["flag"] = False
        _eventually(ran_marker.exists)
        _eventually(
            lambda: (
                (st := load_state(state_dir)) is not None and st.jobs["extra"].last_status == "ok"
            )
        )
    finally:
        _replace_entrypoint(entrypoint)
        thread.join(timeout=5)
    assert results == [0]


def test_pending_group_kill_protects_pid_reuse_and_backs_off_finish_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = SupervisorSpec(
        state_dir=tmp_path / "state",
        log_dir=tmp_path / "logs",
        entrypoint=None,
        timed_lanes=(),
        always_on_lanes=(),
        timing=_FAST_TIMING,
    )
    sup = _Supervisor(spec)
    dummy = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    dummy.wait(timeout=2)
    step = _step_spec("job", "pass")
    try:
        monkeypatch.setattr(process_group, "groups_alive", lambda _h: True)
        base_handle = process_group.CancelHandle(
            pgid=4444,
            expected_start=None,
            groups={5555: Process(4444, processes()[os.getpid()].start, "child")},
            signal_leader=True,
            same_session_only=True,
        )

        # Case 1: process_start known -> preserves expected_start on handle and _PendingGroupKill.
        child_known = _RunningChild(
            lane_name="job",
            lane_kind="timed",
            step=step,
            proc=dummy,
            pid=4444,
            pgid=4444,
            started_at=100,
            started_mono=10.0,
            deadline_mono=None,
            process_start=123456,
            pipe_fd=None,
            state="stopping_term",
            cancel_handle=base_handle,
            kill_at_mono=15.0,
        )
        sup._queue_remaining_group_kill(child_known, 12.0)
        assert len(sup._pending_group_kills) == 1
        queued = sup._pending_group_kills[0]
        assert queued.expected_start == 123456
        assert queued.handle.expected_start == 123456
        assert queued.handle.signal_leader is True

        # Case 2: process_start None -> disables signal_leader so reaped PID is never signalled.
        child_unknown = _RunningChild(
            lane_name="job",
            lane_kind="timed",
            step=step,
            proc=dummy,
            pid=4444,
            pgid=4444,
            started_at=100,
            started_mono=10.0,
            deadline_mono=None,
            process_start=None,
            pipe_fd=None,
            state="stopping_term",
            cancel_handle=base_handle,
            kill_at_mono=15.0,
        )
        sup._queue_remaining_group_kill(child_unknown, 12.0)
        assert len(sup._pending_group_kills) == 2
        queued_unknown = sup._pending_group_kills[1]
        assert queued_unknown.expected_start is None
        assert queued_unknown.handle.signal_leader is False

        # Case 3: _finish_child_cancel backs off kill_at_mono when finish_cancel returns False.
        monkeypatch.setattr(process_group, "finish_cancel", lambda *_a, **_kw: False)
        sup._finish_child_cancel(child_known, 20.0)
        assert child_known.state == "stopping_term"
        assert child_known.kill_at_mono == pytest.approx(20.5)

        # Case 4: _force_shutdown_kill never calls blind signal_group for reaped pending kills.
        signals_sent: list[tuple[int, signal.Signals]] = []
        monkeypatch.setattr(
            process_group, "signal_group", lambda pgid, sig: signals_sent.append((pgid, sig))
        )
        sup._force_shutdown_kill([], 30.0)
        assert signals_sent == []
    finally:
        if dummy.stdout is not None:
            dummy.stdout.close()
        sup._selector.close()
        os.close(sup._wake_r)
        os.close(sup._wake_w)


def test_selector_register_failure_cleans_child_and_abnormal_exit_reaps_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    pid_file = tmp_path / "child_pid"

    # 1. selector.register failure immediately terminates & reaps spawned child.
    spec = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=None,
        timed_lanes=(),
        always_on_lanes=(),
        timing=_FAST_TIMING,
    )
    sup = _Supervisor(spec)
    try:
        monkeypatch.setattr(
            sup._selector,
            "register",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("emfile")),
        )
        step = _step_spec("failreg", "import time; time.sleep(30)")
        assert sup._spawn_step("failreg", "timed", step, time.monotonic()) is None
        assert any(
            ev.get("event") == "job-start-failed" for ev in _read_events(log_dir / "tick.log")
        )
    finally:
        sup._selector.close()
        os.close(sup._wake_r)
        os.close(sup._wake_w)

    # 2. Abnormal exit from _run_loop cancels and reaps owned children in finally.
    sleep_code = """
import os, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
"""
    spec2 = SupervisorSpec(
        state_dir=tmp_path / "state2",
        log_dir=tmp_path / "logs2",
        entrypoint=None,
        timed_lanes=(
            TimedLaneSpec(
                name="worker",
                interval_secs=30.0,
                steps=(_step_spec("worker", sleep_code, args=(str(pid_file),)),),
            ),
        ),
        always_on_lanes=(),
        timing=_FAST_TIMING,
    )
    sup2 = _Supervisor(spec2)

    def boom_select(_timeout: float | None = None) -> list[object]:
        _eventually(pid_file.exists)
        raise RuntimeError("unexpected selector crash")

    monkeypatch.setattr(sup2._selector, "select", boom_select)
    with pytest.raises(RuntimeError, match="unexpected selector crash"):
        sup2.run()

    child_pid = int(pid_file.read_text(encoding="utf-8"))
    _eventually(lambda: not _alive(child_pid))
    st2 = load_state(tmp_path / "state2")
    assert st2 is not None
    assert st2.active == ()
    assert st2.jobs["worker"].last_status == "drain_killed"
    assert any(f.job == "worker" and f.status == "drain_killed" for f in st2.recent_failures)


def test_shutdown_grace_timeout_runs_force_kill_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    timing = SupervisorTiming(
        poll_secs=0.05,
        term_grace_secs=0.05,
        drain_limit_secs=0.05,
        shutdown_grace_secs=0.05,
    )
    spec = SupervisorSpec(
        state_dir=state_dir,
        log_dir=log_dir,
        entrypoint=None,
        timed_lanes=(),
        always_on_lanes=(),
        timing=timing,
    )
    sup = _Supervisor(spec)
    base_handle = process_group.CancelHandle(
        pgid=7777,
        expected_start=None,
        groups={7778: Process(7777, processes()[os.getpid()].start, "descendant")},
        signal_leader=False,
        same_session_only=True,
    )
    sup._pending_group_kills.append(
        _PendingGroupKill(
            pgid=7777,
            expected_start=None,
            handle=base_handle,
            kill_at_mono=time.monotonic() + 60.0,
        )
    )
    sup._received_signal = signal.SIGTERM
    finish_calls: list[int] = []

    def fake_finish_cancel(pgid: int, *_args: object, **_kwargs: object) -> bool:
        finish_calls.append(pgid)
        return False

    monkeypatch.setattr(process_group, "groups_alive", lambda _h: True)
    monkeypatch.setattr(process_group, "finish_cancel", fake_finish_cancel)
    assert sup.run() == 0
    assert finish_calls == [7777]
    timeout_events = [
        ev
        for ev in _read_events(log_dir / "tick.log")
        if ev.get("event") == "supervisor-shutdown-timeout"
    ]
    assert len(timeout_events) == 1


def test_cleanup_orphans_fails_closed_when_finish_cancel_loses_process_table(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    worker = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        table = process_group.process_table()
        assert table is not None and worker.pid in table
        actual_start = int(table[worker.pid].start.timestamp())
        save_state(
            state_dir,
            SupervisorState(
                schema_version=SCHEMA_VERSION,
                pid=999999,
                started_at=actual_start - 10,
                updated_at=actual_start,
                active=(
                    ActiveChild(
                        job="waiting",
                        step="waiting",
                        pid=worker.pid,
                        pgid=worker.pid,
                        started_at=actual_start,
                        process_start=actual_start,
                    ),
                ),
                jobs={},
            ),
        )
        calls = {"count": 0}

        def flaky_processes(*, timeout: float = 5.0) -> dict[int, Process]:
            del timeout
            calls["count"] += 1
            if calls["count"] == 1:
                return processes()
            raise OSError("ps failed during finish_cancel")

        events: list[dict[str, object]] = []
        with pytest.raises(RuntimeError, match="process table unavailable"):
            cleanup_orphans(
                state_dir,
                term_grace_secs=0.05,
                log=events.append,
                read_processes=flaky_processes,
            )
        assert any(
            ev.get("event") == "supervisor-orphan-skipped"
            and ev.get("reason") == "process-table-unavailable"
            for ev in events
        )
    finally:
        process_group.signal_group(worker.pid, signal.SIGKILL)
        worker.wait(timeout=2)


def test_job_snapshot_last_duration_secs_optional_and_validated(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state_path = state_dir / STATE_FILENAME
    state_path.write_text(
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "pid": 123,
                "started_at": 1000,
                "updated_at": 1010,
                "active": [],
                "jobs": {
                    "legacy": {
                        "running": False,
                        "pid": None,
                        "last_started_at": 1000,
                        "last_finished_at": 1005,
                        "last_exit": 0,
                        "last_status": "ok",
                        "restarts": 0,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    state_path.chmod(0o600)
    loaded = load_state(state_dir)
    assert loaded is not None
    assert loaded.jobs["legacy"].last_duration_secs is None

    for bad_duration in (-1, True, "fast"):
        state_path.write_text(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "pid": 123,
                    "started_at": 1000,
                    "updated_at": 1010,
                    "active": [],
                    "jobs": {
                        "bad": {
                            "running": False,
                            "last_duration_secs": bad_duration,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="last_duration_secs"):
            load_state(state_dir)
