import json
import os
import subprocess
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread

import pytest

from slimemold.adapters.antigravity import antigravity_ends, antigravity_startup
from slimemold.commands import clock_jobs as _cmd_clock_jobs
from slimemold.commands import common as _cmd_common
from slimemold.runtime import launch_records, leftover_sessions
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.self_exit import Process
from slimemold.sessions import launch_retention, recorded_sessions
from slimemold.spores.attempt_origin import RECORD_MODE

START = 1_800_000_000
OBSERVED = START + 600
SESSION_ID = "37eb86ad-5d06-423f-9ffa-33fc26925d64"
OTHER_SESSION = "b91c1e39-2eb0-4b80-aeef-6bc2b209f4d0"
LAUNCH_ID = "a" * 32
MEMBER_ID = "b" * 32
OTHER_LAUNCH = "c" * 32
OTHER_MEMBER = "d" * 32
PID = 2_000_000_100
OTHER_PID = 2_000_000_200


def proc(start: int = START, parent: int = 1, exe: str = "agy") -> Process:
    return Process(parent, datetime.fromtimestamp(start, UTC), exe)


def iso_utc(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def write_private_json(path: Path, data: object) -> Path:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, RECORD_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(data, stream)
    os.chmod(path, RECORD_MODE)
    return path


@dataclass(frozen=True)
class LaunchSpec:
    agent: str = "lead-a"
    launch_id: str = LAUNCH_ID
    member_id: str = MEMBER_ID
    pid: int = PID
    started_at: int = START
    session: str | None = SESSION_ID
    home: str | None = None


def create_permanent_launch(
    launches_dir: Path,
    app_home: Path,
    spec: LaunchSpec = LaunchSpec(),
) -> tuple[launch_records.Launch, launch_records.Member, Path]:
    rec_home = str(app_home) if spec.home is None else spec.home
    launch = launch_records.Launch(spec.agent, spec.launch_id, launches_dir, rec_home)
    member = launch_records.Member(
        Kind.ANTIGRAVITY, spec.member_id, spec.pid, spec.pid, spec.session
    )
    launch_records.started(launch, member, {spec.pid: proc(spec.started_at)})
    return launch, member, launch.file(member)


def write_root_file(
    app_home: Path,
    *,
    suffix: str = "slot1",
    spec: LaunchSpec = LaunchSpec(),
) -> Path:
    path = app_home / f"{antigravity_startup.PERMANENT_STARTUP_PREFIX}{suffix}.root.json"
    return write_private_json(
        path,
        {
            "schema_version": 1,
            "handle": spec.agent,
            "native_session_id": spec.session or SESSION_ID,
            "pid": spec.pid,
            "started_at": iso_utc(spec.started_at),
        },
    )


def write_unconsumed_slot(
    app_home: Path,
    fleet_root: Path,
    state_home: Path,
    *,
    suffix: str = "slot1",
    spec: LaunchSpec = LaunchSpec(),
) -> Path:
    role = fleet_root / "prompts" / f"{spec.agent}.md"
    role.parent.mkdir(parents=True, exist_ok=True)
    role.write_text("Synthetic role\n", encoding="utf-8")
    path = app_home / f"{antigravity_startup.PERMANENT_STARTUP_PREFIX}{suffix}"
    return write_private_json(
        path,
        {
            "process": {"pid": spec.pid, "started_at": spec.started_at},
            "initial_digest": None,
            "role_path": str(role),
            "role_digest": antigravity_startup.digest("Synthetic role\n"),
            "fleet_root": str(fleet_root),
            "hooklinesinker": str(fleet_root / "bin/hooklinesinker"),
            "origin": None,
            "dispatched": False,
            "launch_record": {
                "agent": spec.agent,
                "launch_id": spec.launch_id,
                "member_id": spec.member_id,
                "state_home": str(state_home),
            },
        },
    )


@pytest.fixture
def env_dirs(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    root = tmp_path.resolve()
    state_home = root / "state"
    launches_dir = state_home / "slimemold/clock/launches"
    app_home = root / "antigravity"
    app_home.mkdir(mode=0o700, parents=True)
    fleet_root = root / "catalog"
    fleet_root.mkdir(parents=True)
    return state_home, launches_dir, app_home, fleet_root


def test_ended_by_exit_records_observed_end_removes_root_file_and_feeds_readers(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_home, launches_dir, app_home, _ = env_dirs
    _, _, record_path = create_permanent_launch(launches_dir, app_home)
    root_file = write_root_file(app_home)
    token = app_home / "login-token.json"
    token.write_text("keep-me", encoding="utf-8")

    table = {os.getpid(): proc()}
    monkeypatch.setattr(antigravity_ends, "processes", lambda: table)

    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        1
    )
    saved = launch_records.read_member(record_path)
    assert saved["ended_at"] == OBSERVED
    assert saved["ended_at_observed"] is True
    assert not root_file.exists()
    assert token.read_text(encoding="utf-8") == "keep-me"

    # Older build compatibility: leftover_sessions.member() ignores unknown keys.
    parsed = leftover_sessions.member(record_path)
    assert parsed.ended_at == OBSERVED
    assert parsed.session == SESSION_ID

    # sessions --recorded reports running: false and the observed ended_at.
    monkeypatch.setattr(recorded_sessions, "processes", lambda: table)
    doc = recorded_sessions.document(state_home / "slimemold/clock", lambda: ({}, [], True))
    assert doc["problems"] == []
    assert doc["sessions"] == [
        {
            "harness": "antigravity",
            "session_id": SESSION_ID,
            "home": str(app_home),
            "agent": "lead-a",
            "spore": None,
            "kind": "agent",
            "running": False,
            "ended_at": iso_utc(OBSERVED),
            "resume": False,
        }
    ]

    # 30-day retention prunes the ended permanent Antigravity record once expired.
    monkeypatch.setattr(launch_retention, "processes", lambda: table)
    launch_retention.prune(launches_dir, OBSERVED + 1)
    assert not record_path.exists()


def test_crashed_before_session_start_closes_record_and_removes_unconsumed_slot(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_home, launches_dir, app_home, fleet_root = env_dirs
    _, _, record_path = create_permanent_launch(launches_dir, app_home, LaunchSpec(session=None))
    slot_file = write_unconsumed_slot(app_home, fleet_root, state_home)

    monkeypatch.setattr(antigravity_ends, "processes", lambda: {os.getpid(): proc()})

    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        1
    )
    saved = launch_records.read_member(record_path)
    assert saved["ended_at"] == OBSERVED
    assert saved["ended_at_observed"] is True
    assert saved["session_id"] is None
    assert not slot_file.exists()


def test_still_running_launch_is_untouched(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, launches_dir, app_home, _ = env_dirs
    _, _, record_path = create_permanent_launch(launches_dir, app_home)
    root_file = write_root_file(app_home)
    before = record_path.read_bytes()

    monkeypatch.setattr(
        antigravity_ends, "processes", lambda: {os.getpid(): proc(), PID: proc(START)}
    )

    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        0
    )
    assert record_path.read_bytes() == before
    assert root_file.exists()


def test_reused_pid_with_different_start_time_is_closed(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, launches_dir, app_home, _ = env_dirs
    _, _, record_path = create_permanent_launch(launches_dir, app_home)
    root_file = write_root_file(app_home)

    monkeypatch.setattr(
        antigravity_ends, "processes", lambda: {os.getpid(): proc(), PID: proc(START + 1)}
    )

    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        1
    )
    saved = launch_records.read_member(record_path)
    assert saved["ended_at"] == OBSERVED
    assert saved["ended_at_observed"] is True
    assert not root_file.exists()


@pytest.mark.parametrize("failure", ["oserror", "subprocess", "incomplete"])
def test_unreadable_process_list_changes_nothing(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _, launches_dir, app_home, _ = env_dirs
    _, _, record_path = create_permanent_launch(launches_dir, app_home)
    root_file = write_root_file(app_home)
    before = record_path.read_bytes()

    def bad_processes() -> dict[int, Process]:
        if failure == "oserror":
            raise OSError("ps failed")
        if failure == "subprocess":
            raise subprocess.SubprocessError("ps timed out")
        return {}

    monkeypatch.setattr(antigravity_ends, "processes", bad_processes)

    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        0
    )
    assert record_path.read_bytes() == before
    assert root_file.exists()


@pytest.mark.parametrize(
    "mutation",
    ["schema_v2", "missing_ended_at", "missing_home", "extra_field", "bad_json", "symlink"],
)
def test_record_of_unknown_form_changes_nothing(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    _, launches_dir, app_home, _ = env_dirs
    other_spec = LaunchSpec(
        launch_id=OTHER_LAUNCH,
        member_id=OTHER_MEMBER,
        pid=OTHER_PID,
        session=OTHER_SESSION,
    )
    _, _, bad_path = create_permanent_launch(launches_dir, app_home, other_spec)
    _, _, good_path = create_permanent_launch(launches_dir, app_home)
    other_root = write_root_file(app_home, suffix="other", spec=other_spec)
    good_root = write_root_file(app_home, suffix="good")

    if mutation == "bad_json":
        bad_path.write_text("{broken", encoding="utf-8")
    elif mutation == "symlink":
        target = launches_dir.parent / "target.json"
        bad_path.rename(target)
        bad_path.symlink_to(target)
    else:
        data = json.loads(bad_path.read_text(encoding="utf-8"))
        if mutation == "schema_v2":
            data["schema_version"] = 2
        elif mutation == "missing_ended_at":
            del data["ended_at"]
        elif mutation == "missing_home":
            del data["home"]
        elif mutation == "extra_field":
            data["unexpected"] = "keep"
        bad_path.write_text(json.dumps(data) + "\n", encoding="utf-8")

    bad_before = bad_path.readlink() if mutation == "symlink" else bad_path.read_bytes()
    monkeypatch.setattr(antigravity_ends, "processes", lambda: {os.getpid(): proc()})

    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        1
    )
    if mutation == "symlink":
        assert bad_path.is_symlink() and bad_path.readlink() == bad_before
    else:
        assert bad_path.read_bytes() == bad_before
    assert other_root.exists()
    assert launch_records.read_member(good_path)["ended_at"] == OBSERVED
    assert not good_root.exists()


def test_start_in_progress_is_untouched(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_home, launches_dir, app_home, fleet_root = env_dirs
    _, _, live_record = create_permanent_launch(launches_dir, app_home, LaunchSpec(session=None))
    live_slot = write_unconsumed_slot(app_home, fleet_root, state_home)
    live_before = live_record.read_bytes()

    # A second launch starts AFTER member_files scanned but during processes().
    late_path: list[Path] = []
    late_slot: list[Path] = []
    late_spec = LaunchSpec(
        launch_id=OTHER_LAUNCH,
        member_id=OTHER_MEMBER,
        pid=OTHER_PID,
        session=None,
    )

    def snapshot_with_concurrent_start() -> dict[int, Process]:
        _, _, p = create_permanent_launch(launches_dir, app_home, late_spec)
        late_path.append(p)
        late_slot.append(
            write_unconsumed_slot(app_home, fleet_root, state_home, suffix="late", spec=late_spec)
        )
        return {os.getpid(): proc(), PID: proc(START)}

    monkeypatch.setattr(antigravity_ends, "processes", snapshot_with_concurrent_start)

    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        0
    )
    assert live_record.read_bytes() == live_before
    assert live_slot.exists()
    assert launch_records.read_member(late_path[0])["ended_at"] is None
    assert late_slot[0].exists()


def test_concurrent_record_session_under_launch_lock_is_not_clobbered(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, launches_dir, app_home, _ = env_dirs
    launch, member, record_path = create_permanent_launch(
        launches_dir, app_home, LaunchSpec(session=None)
    )
    root_file = write_root_file(app_home)

    lock_acquired = Event()
    release_lock = Event()
    record_scanned = Event()
    real_read = launch_records.read_member

    def slow_read(path: Path) -> dict[str, object]:
        data = real_read(path)
        lock_acquired.set()
        release_lock.wait(timeout=10)
        return data

    monkeypatch.setattr(launch_records, "read_member", slow_read)

    def processes_after_scan() -> dict[int, Process]:
        record_scanned.set()
        return {os.getpid(): proc()}

    monkeypatch.setattr(antigravity_ends, "processes", processes_after_scan)

    # Hold launch_lock in a background thread while record_session adds session_id.
    updater = Thread(
        target=launch_records.record_session,
        args=(launch, replace(member, session=SESSION_ID)),
    )
    updater.start()
    assert lock_acquired.wait(timeout=2)

    results: list[antigravity_ends.Result] = []
    reconciler = Thread(
        target=lambda: results.append(antigravity_ends.reconcile(launches_dir, app_home, OBSERVED))
    )
    reconciler.start()
    assert record_scanned.wait(timeout=5)
    release_lock.set()
    updater.join(timeout=5)
    reconciler.join(timeout=5)

    # Reconciler waited for launch_lock, saw the file changed by record_session, and skipped.
    saved = real_read(record_path)
    assert saved["session_id"] == SESSION_ID
    assert saved["ended_at"] is None
    assert results == [antigravity_ends.Result(0)]
    assert root_file.exists()

    # Next run sees the updated record with session_id intact and closes it cleanly.
    monkeypatch.setattr(launch_records, "read_member", real_read)
    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        1
    )
    closed = real_read(record_path)
    assert closed["session_id"] == SESSION_ID
    assert closed["ended_at"] == OBSERVED
    assert not root_file.exists()


def test_busy_launch_lock_skips_within_timeout_without_blocking(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, launches_dir, app_home, _ = env_dirs
    _, _, record_path = create_permanent_launch(launches_dir, app_home)
    root_file = write_root_file(app_home)
    monkeypatch.setattr(antigravity_ends, "processes", lambda: {os.getpid(): proc()})

    locked = Event()
    release = Event()

    def hold_lock() -> None:
        with launch_records.launch_lock(launches_dir):
            locked.set()
            release.wait(timeout=5)

    holder = Thread(target=hold_lock)
    holder.start()
    assert locked.wait(timeout=2)
    try:
        result = antigravity_ends.reconcile(launches_dir, app_home, OBSERVED, lock_timeout=0.05)
    finally:
        release.set()
        holder.join(timeout=5)

    assert result == antigravity_ends.Result(0)
    assert launch_records.read_member(record_path)["ended_at"] is None
    assert root_file.exists()

    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        1
    )
    assert launch_records.read_member(record_path)["ended_at"] == OBSERVED
    assert not root_file.exists()


def test_other_launch_startup_file_and_symlink_stay(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_home, launches_dir, app_home, fleet_root = env_dirs
    _, _, record_path = create_permanent_launch(launches_dir, app_home)
    other_spec = LaunchSpec(
        launch_id=OTHER_LAUNCH,
        member_id=OTHER_MEMBER,
        pid=OTHER_PID,
        session=OTHER_SESSION,
    )
    own_root = write_root_file(app_home, suffix="own")
    other_root = write_root_file(app_home, suffix="other", spec=other_spec)
    other_slot = write_unconsumed_slot(
        app_home, fleet_root, state_home, suffix="other-slot", spec=other_spec
    )
    outside_target = app_home.parent / "secret-target.json"
    write_private_json(
        outside_target,
        {
            "schema_version": 1,
            "handle": "lead-a",
            "native_session_id": SESSION_ID,
            "pid": PID,
            "started_at": iso_utc(START),
        },
    )
    symlink_root = app_home / f"{antigravity_startup.PERMANENT_STARTUP_PREFIX}linked.root.json"
    symlink_root.symlink_to(outside_target)
    worker_slot = app_home / f"{antigravity_startup.STARTUP_PREFIX}worker.root.json"
    write_private_json(worker_slot, {"schema_version": 1, "handle": f"spore-{LAUNCH_ID}"})

    monkeypatch.setattr(antigravity_ends, "processes", lambda: {os.getpid(): proc()})

    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        1
    )
    assert launch_records.read_member(record_path)["ended_at"] == OBSERVED
    assert not own_root.exists()
    assert other_root.exists()
    assert other_slot.exists()
    assert symlink_root.is_symlink() and symlink_root.readlink() == outside_target
    assert outside_target.exists()
    assert worker_slot.exists()


def test_unconfigured_antigravity_home_still_closes_launch_record(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_home, launches_dir, app_home, _ = env_dirs
    _, _, record_path = create_permanent_launch(launches_dir, app_home)
    root_file = write_root_file(app_home)
    monkeypatch.setattr(antigravity_ends, "processes", lambda: {os.getpid(): proc()})

    config_home = state_home.parent / "config"
    config_home.mkdir()
    paths = _cmd_common.ClockPaths(
        state_home.parent, config_home, state_home / "slimemold/clock", {}
    )
    _cmd_clock_jobs.reconcile_antigravity_ends(paths, None, OBSERVED)

    saved = launch_records.read_member(record_path)
    assert saved["ended_at"] == OBSERVED
    assert saved["ended_at_observed"] is True
    assert root_file.exists()


@pytest.mark.parametrize("reason", ["missing_dir", "symlink_home", "unreadable_config"])
def test_unknown_or_unopenable_antigravity_home_leaves_record_open_for_retry(
    env_dirs: tuple[Path, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
) -> None:
    state_home, launches_dir, app_home, _ = env_dirs
    _, _, record_path = create_permanent_launch(launches_dir, app_home)
    root_file = write_root_file(app_home)
    monkeypatch.setattr(antigravity_ends, "processes", lambda: {os.getpid(): proc()})

    if reason == "missing_dir":
        missing = app_home.parent / "not-mounted-yet"
        result = antigravity_ends.reconcile(launches_dir, missing, OBSERVED)
        assert result.closed == 0
        assert len(result.errors) == 1
        assert launch_records.read_member(record_path)["ended_at"] is None
        assert root_file.exists()
    elif reason == "symlink_home":
        linked_home = app_home.parent / "linked-home"
        linked_home.symlink_to(app_home)
        result = antigravity_ends.reconcile(launches_dir, linked_home, OBSERVED)
        assert result.closed == 0
        assert len(result.errors) == 1
        assert launch_records.read_member(record_path)["ended_at"] is None
        assert root_file.exists()
    else:
        config_home = state_home.parent / "config"
        bad_sync = config_home / "slimemold/config.toml"
        bad_sync.parent.mkdir(parents=True)
        bad_sync.write_text("broken = [", encoding="utf-8")
        paths = _cmd_common.ClockPaths(
            state_home.parent, config_home, state_home / "slimemold/clock", {}
        )
        _cmd_clock_jobs.reconcile_antigravity_ends(paths, None, OBSERVED)
        err = json.loads(capsys.readouterr().err)
        assert err["event"] == "antigravity-ends"
        assert err["status"] == "error"
        assert launch_records.read_member(record_path)["ended_at"] is None
        assert root_file.exists()

    # Once the real home is openable, the next run cleans up and closes the record.
    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED + 60) == (
        antigravity_ends.Result(1)
    )
    assert launch_records.read_member(record_path)["ended_at"] == OBSERVED + 60
    assert not root_file.exists()


def test_record_naming_other_home_never_touches_files_outside_configured_home(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, launches_dir, app_home, _ = env_dirs
    other_home = app_home.parent / "other-home"
    other_home.mkdir(mode=0o700)
    outside_root = write_root_file(other_home)
    _, _, rec_other = create_permanent_launch(
        launches_dir,
        app_home,
        LaunchSpec(home=str(other_home), launch_id=OTHER_LAUNCH, member_id=OTHER_MEMBER),
    )

    monkeypatch.setattr(antigravity_ends, "processes", lambda: {os.getpid(): proc()})
    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        1
    )
    assert launch_records.read_member(rec_other)["ended_at"] == OBSERVED
    assert outside_root.exists()


def test_second_run_changes_nothing_and_does_not_probe_processes(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, launches_dir, app_home, _ = env_dirs
    _, _, record_path = create_permanent_launch(launches_dir, app_home)
    write_root_file(app_home)

    monkeypatch.setattr(antigravity_ends, "processes", lambda: {os.getpid(): proc()})
    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        1
    )
    first_stat = record_path.lstat()
    first_bytes = record_path.read_bytes()

    def unexpected_processes() -> dict[int, Process]:
        raise AssertionError(
            "processes() should not run when no open permanent Antigravity record exists"
        )

    monkeypatch.setattr(antigravity_ends, "processes", unexpected_processes)
    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED + 300) == (
        antigravity_ends.Result(0)
    )
    assert record_path.read_bytes() == first_bytes
    assert record_path.lstat().st_ino == first_stat.st_ino
    assert record_path.lstat().st_mtime_ns == first_stat.st_mtime_ns


def test_dispatched_workers_and_other_harnesses_are_unchanged(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, launches_dir, app_home, _ = env_dirs
    _, _, spore_record = create_permanent_launch(
        launches_dir, app_home, LaunchSpec(agent=f"spore-{LAUNCH_ID}")
    )
    pi_launch = launch_records.Launch("lead-b", OTHER_LAUNCH, launches_dir, str(app_home))
    pi_member = launch_records.Member(Kind.PI, OTHER_MEMBER, OTHER_PID, OTHER_PID, OTHER_SESSION)
    launch_records.started(pi_launch, pi_member, {OTHER_PID: proc(exe="pi")})
    pi_record = pi_launch.file(pi_member)
    spore_before = spore_record.read_bytes()
    pi_before = pi_record.read_bytes()

    monkeypatch.setattr(antigravity_ends, "processes", lambda: {os.getpid(): proc()})

    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        0
    )
    assert spore_record.read_bytes() == spore_before
    assert pi_record.read_bytes() == pi_before


def test_older_build_reader_accepts_observed_end_record(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, launches_dir, app_home, _ = env_dirs
    _, _, record_path = create_permanent_launch(launches_dir, app_home)
    monkeypatch.setattr(antigravity_ends, "processes", lambda: {os.getpid(): proc()})
    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED) == antigravity_ends.Result(
        1
    )

    raw = launch_records.read_member(record_path)
    assert raw["schema_version"] == 1
    assert raw["ended_at"] == OBSERVED
    assert raw["ended_at_observed"] is True
    # Older builds validate schema_version == 1 and ignore unknown fields.
    parsed = leftover_sessions.member(record_path)
    assert parsed.key == ("lead-a", "antigravity", LAUNCH_ID)
    assert parsed.ended_at == OBSERVED
    assert parsed.session == SESSION_ID


def test_startup_file_is_removed_before_writing_end(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, launches_dir, app_home, _ = env_dirs
    _, _, record_path = create_permanent_launch(launches_dir, app_home)
    root_file = write_root_file(app_home)
    monkeypatch.setattr(antigravity_ends, "processes", lambda: {os.getpid(): proc()})

    def interrupt_write(_path: Path, _content: str) -> None:
        assert not root_file.exists()
        raise OSError("interrupted before recording end")

    with monkeypatch.context() as scoped:
        scoped.setattr(antigravity_ends, "replace_file", interrupt_write)
        result = antigravity_ends.reconcile(launches_dir, app_home, OBSERVED)

    assert result.closed == 0
    assert len(result.errors) == 1
    assert "interrupted before recording end" in result.errors[0]
    assert not root_file.exists()
    assert launch_records.read_member(record_path)["ended_at"] is None

    # A subsequent run finishes closing the record cleanly.
    assert antigravity_ends.reconcile(launches_dir, app_home, OBSERVED + 60) == (
        antigravity_ends.Result(1)
    )
    assert launch_records.read_member(record_path)["ended_at"] == OBSERVED + 60


def test_one_failing_record_does_not_block_later_records_and_reports_after_loop(
    env_dirs: tuple[Path, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_home, launches_dir, app_home, _ = env_dirs
    first_spec = LaunchSpec(agent="agent-a", launch_id=LAUNCH_ID, member_id=MEMBER_ID, pid=PID)
    second_spec = LaunchSpec(
        agent="agent-b",
        launch_id=OTHER_LAUNCH,
        member_id=OTHER_MEMBER,
        pid=OTHER_PID,
        session=OTHER_SESSION,
    )
    _, _, first_record = create_permanent_launch(launches_dir, app_home, first_spec)
    _, _, second_record = create_permanent_launch(launches_dir, app_home, second_spec)
    first_root = write_root_file(app_home, suffix="first", spec=first_spec)
    second_root = write_root_file(app_home, suffix="second", spec=second_spec)
    monkeypatch.setattr(antigravity_ends, "processes", lambda: {os.getpid(): proc()})

    real_unlink = os.unlink

    def fail_first_unlink(name: str, *, dir_fd: int | None = None) -> None:
        if name == first_root.name:
            raise PermissionError("cannot unlink first startup file")
        real_unlink(name, dir_fd=dir_fd)

    config_home = state_home.parent / "config"
    launcher = config_home / "slimemold/launcher.toml"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(
        "[antigravity]\n"
        f'home = "{app_home}"\n'
        f'fleet_root = "{state_home.parent / "catalog"}"\n'
        'hooklinesinker = "/fixture/bin/hooklinesinker"\n'
        'startup_hook = "/fixture/bin/python -I -m slimemold.antigravity_hook"\n'
        "required_settings = {}\n",
        encoding="utf-8",
    )
    paths = _cmd_common.ClockPaths(
        state_home.parent, config_home, state_home / "slimemold/clock", {}
    )

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "unlink", fail_first_unlink)
        _cmd_clock_jobs.reconcile_antigravity_ends(paths, None, OBSERVED)

    assert first_root.exists()
    assert launch_records.read_member(first_record)["ended_at"] is None
    assert not second_root.exists()
    assert launch_records.read_member(second_record)["ended_at"] == OBSERVED
    err = json.loads(capsys.readouterr().err)
    assert err["event"] == "antigravity-ends"
    assert err["status"] == "error"
    assert "cannot unlink first startup file" in err["error"]


def test_clock_before_process_start_leaves_record_open(
    env_dirs: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, launches_dir, app_home, _ = env_dirs
    _, _, record_path = create_permanent_launch(launches_dir, app_home)
    root_file = write_root_file(app_home)
    monkeypatch.setattr(antigravity_ends, "processes", lambda: {os.getpid(): proc()})
    assert antigravity_ends.reconcile(launches_dir, app_home, START - 1) == antigravity_ends.Result(
        0
    )
    assert launch_records.read_member(record_path)["ended_at"] is None
    assert root_file.exists()


def test_configured_antigravity_reads_custom_launcher_file_from_sync_config(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    config_home = root / "config"
    custom_launcher = root / "custom-launcher.toml"
    app_home = root / "antigravity"
    fleet_root = root / "catalog"
    custom_launcher.write_text(
        "[antigravity]\n"
        f'home = "{app_home}"\n'
        f'fleet_root = "{fleet_root}"\n'
        'hooklinesinker = "/fixture/bin/hooklinesinker"\n'
        'startup_hook = "/fixture/bin/python -I -m slimemold.antigravity_hook"\n'
        "required_settings = {}\n",
        encoding="utf-8",
    )
    sync_config = config_home / "slimemold/config.toml"
    sync_config.parent.mkdir(parents=True)
    sync_config.write_text(
        'agents_dir = "agents"\n'
        'prompt_dir = "prompts"\n'
        'wrapper_dir = "wrappers"\n'
        'bellhop_config = "bellhop.toml"\n'
        'default_cwd = "."\n'
        f'launcher_file = "{custom_launcher}"\n'
        "[homes]\n",
        encoding="utf-8",
    )
    assert antigravity_ends.configured_antigravity(config_home, root) == (app_home, fleet_root)


def test_reconcile_clock_helper_reports_errors_to_stderr(
    env_dirs: tuple[Path, Path, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_home, _, _, _ = env_dirs
    config_home = state_home.parent / "config"
    config_home.mkdir()
    bad_launcher = config_home / "slimemold/launcher.toml"
    bad_launcher.parent.mkdir(parents=True)
    bad_launcher.write_text("not valid toml = [", encoding="utf-8")
    paths = _cmd_common.ClockPaths(
        state_home.parent,
        config_home,
        state_home / "slimemold/clock",
        {},
    )
    _cmd_clock_jobs.reconcile_antigravity_ends(paths, None, OBSERVED)
    err = json.loads(capsys.readouterr().err)
    assert err["event"] == "antigravity-ends"
    assert err["status"] == "error"
