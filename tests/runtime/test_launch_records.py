import json
import os
import stat
import subprocess
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock

import pytest

from fixtures.dispatch_cli_fixture import running_launch_writers, wait_until
from slimemold.runtime import launch_records as records
from slimemold.runtime.files import REOPEN_PAUSES, replace_file
from slimemold.runtime.self_exit import Process, processes

STAMP = datetime(2026, 1, 1, tzinfo=UTC)
SERVER = records.Member(records.Kind.CODEX_SERVER, "2" * 32, 20, 21)
TERMINAL = records.Member(records.Kind.CODEX_TERMINAL, "3" * 32, 30, 31)
TABLE = {
    20: Process(1, STAMP, "host"),
    21: Process(20, STAMP, "codex"),
    30: Process(1, STAMP, "host"),
    31: Process(30, STAMP, "codex"),
}
CODEX_ID = "1a2b3c4d"
UUID = "1" * 32


def metadata(path: Path, launch_id: str) -> dict[str, str]:
    return {"XDG_STATE_HOME": str(path), records.AGENT: "test-agent", records.LAUNCH: launch_id}


def workspace(path: Path) -> records.Launch:
    launch = records.identity(metadata(path, CODEX_ID), SERVER.kind)
    assert launch is not None
    return launch


def test_codex_pair_preserves_distinct_process_evidence(tmp_path: Path) -> None:
    launch = workspace(tmp_path)
    records.started(launch, SERVER, TABLE)
    records.started(launch, TERMINAL, TABLE)
    records.ended(launch, TERMINAL, 1_767_225_700)
    documents = [records.read_member(file) for file in sorted(launch.directory.glob("*.json"))]
    assert [(row["member"], row["launch_id"], row["ended_at"]) for row in documents] == [
        ("codex-server", CODEX_ID, None),
        ("codex-terminal", CODEX_ID, 1_767_225_700),
    ]
    assert documents[0]["owner"] == {"pid": 20, "started_at": int(STAMP.timestamp())}
    assert documents[1]["child"] == {"pid": 31, "started_at": int(STAMP.timestamp())}
    assert stat.S_IMODE(launch.directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(launch.file(SERVER).stat().st_mode) == 0o600


def test_end_does_not_replace_another_member_or_its_first_end(tmp_path: Path) -> None:
    launch = workspace(tmp_path)
    records.started(launch, SERVER, TABLE)
    at = int(STAMP.timestamp())
    for claimant in (replace(SERVER, child=99), replace(SERVER, owner=TERMINAL.owner)):
        records.ended(launch, claimant, at + 1)
        assert records.read_member(launch.file(SERVER))["ended_at"] is None
    records.ended(launch, SERVER, at + 2)
    records.ended(launch, SERVER, at + 3)
    assert records.read_member(launch.file(SERVER))["ended_at"] == at + 2


def test_an_end_adds_the_session_only_where_the_start_named_none(tmp_path: Path) -> None:
    launch = workspace(tmp_path)
    at = int(STAMP.timestamp())
    records.started(launch, SERVER, TABLE)
    records.ended(launch, replace(SERVER, session="thread-1"), at + 1)
    assert records.read_member(launch.file(SERVER))["session_id"] == "thread-1"
    named = replace(SERVER, id="5" * 32, session="thread-1")
    records.started(launch, named, TABLE)
    records.ended(launch, replace(named, session="thread-2"), at + 1)
    assert records.read_member(launch.file(named))["session_id"] == "thread-1"


@pytest.mark.parametrize(
    ("value", "recorded"),
    [
        ("/homes/codex", "/homes/codex"),
        ("homes/codex", None),
        ("/homes/a/../b", None),
        ("/" + "x" * 2000, None),
    ],
)
def test_a_record_names_the_absolute_home_of_its_own_harness(
    tmp_path: Path, value: str, recorded: str | None
) -> None:
    env = metadata(tmp_path, CODEX_ID) | {"CODEX_HOME": value, "CLAUDE_CONFIG_DIR": "/homes/claude"}
    launch = records.identity(env, SERVER.kind)
    assert launch is not None
    records.started(launch, SERVER, TABLE)
    assert records.read_member(launch.file(SERVER))["home"] == recorded


def test_delayed_end_cannot_mark_a_member_with_reused_pids(tmp_path: Path) -> None:
    launch = workspace(tmp_path)
    replacement = replace(SERVER, id="4" * 32)
    records.started(launch, SERVER, TABLE)
    later = {
        pid: replace(item, start=item.start + timedelta(seconds=1)) for pid, item in TABLE.items()
    }
    records.started(launch, replacement, later)
    records.ended(launch, SERVER, int(STAMP.timestamp()) + 2)
    assert records.read_member(launch.file(replacement))["ended_at"] is None
    assert records.read_member(launch.file(SERVER))["ended_at"] == int(STAMP.timestamp()) + 2


def test_end_refuses_record_whose_contents_name_another_member(tmp_path: Path) -> None:
    launch = workspace(tmp_path)
    records.started(launch, SERVER, TABLE)
    path = launch.file(SERVER)
    misplaced = {**records.read_member(path), "member_id": TERMINAL.id}
    path.write_text(json.dumps(misplaced))
    records.ended(launch, SERVER, int(STAMP.timestamp()) + 1)
    assert records.read_member(path) == misplaced


@pytest.mark.parametrize(
    ("member", "table", "detail"),
    [
        (SERVER, {SERVER.child: TABLE[SERVER.child]}, "process not observed"),
        (SERVER, {SERVER.owner: TABLE[SERVER.owner]}, "process not observed"),
        (
            replace(SERVER, kind=records.Kind.PI),
            TABLE,
            "Pi launch must name its own process",
        ),
        (replace(SERVER, child=TERMINAL.child), TABLE, "child is not owned"),
        (
            replace(SERVER, child=SERVER.owner),
            TABLE | {SERVER.owner: replace(TABLE[SERVER.owner], parent=SERVER.owner)},
            "child is not owned",
        ),
    ],
    ids=[
        "owner-missing",
        "child-missing",
        "pi-different-pid",
        "unowned-child",
        "host-names-itself",
    ],
)
def test_unverified_processes_are_not_recorded(
    tmp_path: Path, member: records.Member, table: dict[int, Process], detail: str
) -> None:
    launch = records.identity(
        metadata(tmp_path, UUID if member.kind is records.Kind.PI else CODEX_ID), member.kind
    )
    assert launch is not None
    with pytest.raises(ValueError, match=detail):
        records.started(launch, member, table)
    assert not launch.directory.exists()


@pytest.mark.parametrize(
    ("parent", "member_id", "written"),
    [
        (SERVER.owner, SERVER.id, True),
        (TERMINAL.owner, SERVER.id, False),
        (SERVER.owner, SERVER.id[:-1], False),
    ],
    ids=["own-parent", "foreign-parent", "truncated-member-id"],
)
def test_start_records_only_a_valid_member_from_its_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent: int, member_id: str, written: bool
) -> None:
    for key, value in metadata(tmp_path, CODEX_ID).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(os, "getppid", lambda: parent)
    monkeypatch.setattr(records, "processes", lambda **_: TABLE)
    records.main(["start", SERVER.kind, member_id, str(SERVER.owner), str(SERVER.child)])
    launch = workspace(tmp_path)
    assert list(launch.directory.glob("*.json")) == ([launch.file(SERVER)] if written else [])


@pytest.mark.parametrize("second_late", [False, True], ids=["recovers", "still-late"])
def test_pi_launch_writer_rechecks_a_late_process_list_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_late: bool
) -> None:
    for key, value in metadata(tmp_path, UUID).items():
        monkeypatch.setenv(key, value)
    pid = os.getppid()
    table = {pid: Process(1, STAMP, "pi")}
    late = subprocess.TimeoutExpired("/bin/ps", 3)
    read = Mock(side_effect=[late, late if second_late else table])
    monkeypatch.setattr(records, "processes", read)
    records.main(["start", "pi", UUID, str(pid), str(pid)])
    launch = records.identity(os.environ, records.Kind.PI)
    assert launch is not None
    member = records.Member(records.Kind.PI, UUID, pid, pid)
    if second_late:
        assert not launch.file(member).exists()
    else:
        assert records.read_member(launch.file(member))["owner"] == records.process(pid, table)
    assert read.call_count == 2


@pytest.mark.parametrize(
    ("error", "reason", "reads"),
    [
        (subprocess.TimeoutExpired("/bin/ps", 2), "timed out after 2 seconds", 2),
        (
            subprocess.CalledProcessError(7, "/bin/ps", stderr=b"private process information"),
            "ps exited with status 7",
            1,
        ),
    ],
    ids=["late", "error"],
)
def test_worker_launch_writer_records_process_list_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: subprocess.SubprocessError,
    reason: str,
    reads: int,
) -> None:
    for key, value in (metadata(tmp_path, UUID) | {records.AGENT: f"spore-{UUID}"}).items():
        monkeypatch.setenv(key, value)
    clock = records.clock_directory(tmp_path)
    clock.mkdir(parents=True)
    note = clock / "spore-start-notes" / f"{UUID}.txt"
    detail = f"could not read the process list: {reason}\n"
    reads_started = 0

    def read(*, timeout: float) -> None:
        nonlocal reads_started
        if reads_started:
            assert note.read_text() == detail
        reads_started += 1
        raise error

    monkeypatch.setattr(records, "processes", read)
    pid = str(os.getppid())
    records.main(["start", "pi", UUID, pid, pid])
    assert note.read_text() == detail
    assert not list((clock / "launches").glob("*.json"))
    assert reads_started == reads


def test_process_list_note_rejects_text_outside_the_diagnostic_format(tmp_path: Path) -> None:
    note = tmp_path / "spore-start-notes" / f"{UUID}.txt"
    replace_file(note, "could not read the process list: ps exited with status 7\nforged text\n")
    assert records.read_process_list_note(tmp_path, UUID) is None


def test_process_list_note_reader_never_follows_a_symlink(tmp_path: Path) -> None:
    folder = tmp_path / "spore-start-notes"
    folder.mkdir(mode=0o700)
    elsewhere = tmp_path / "outside.txt"
    replace_file(elsewhere, "could not read the process list: ps exited with status 7\n")
    (folder / f"{UUID}.txt").symlink_to(elsewhere)
    assert records.read_process_list_note(tmp_path, UUID) is None


def test_process_list_note_writer_refuses_a_directory_symlink(tmp_path: Path) -> None:
    elsewhere = tmp_path / "outside"
    elsewhere.mkdir(mode=0o700)
    (tmp_path / "spore-start-notes").symlink_to(elsewhere, target_is_directory=True)
    records.note_process_list_error(
        tmp_path, f"spore-{UUID}", subprocess.TimeoutExpired("/bin/ps", 3)
    )
    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize(
    "invalid",
    [
        {records.AGENT: ""},
        {records.LAUNCH: ""},
        {records.AGENT: "../other"},
        {records.LAUNCH: "a/b"},
        {records.LAUNCH: CODEX_ID},
        {"XDG_STATE_HOME": "./state"},
    ],
)
def test_helper_is_inert_without_both_valid_metadata_values(
    tmp_path: Path, invalid: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in (metadata(tmp_path, UUID) | invalid).items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(tmp_path)
    pid = str(os.getppid())
    records.main(["start", "pi", UUID, pid, pid])
    assert list(tmp_path.iterdir()) == []


def test_private_directory_cannot_be_a_link(tmp_path: Path) -> None:
    launch = workspace(tmp_path)
    target = tmp_path / "other"
    target.mkdir(mode=0o700)
    launch.directory.parent.mkdir(parents=True)
    launch.directory.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="directory is not private"):
        records.started(launch, SERVER, TABLE)
    assert list(target.iterdir()) == []


def test_start_refuses_a_directory_readable_by_others(tmp_path: Path) -> None:
    launch = workspace(tmp_path)
    launch.directory.mkdir(parents=True)
    launch.directory.chmod(0o750)
    with pytest.raises(ValueError, match="directory is not private"):
        records.started(launch, SERVER, TABLE)
    assert list(launch.directory.iterdir()) == []


def test_end_rechecks_directory_permissions(tmp_path: Path) -> None:
    launch = workspace(tmp_path)
    records.started(launch, SERVER, TABLE)
    launch.directory.chmod(0o750)
    with pytest.raises(ValueError, match="directory is not private"):
        records.ended(launch, SERVER, int(STAMP.timestamp()) + 1)
    assert records.read_member(launch.file(SERVER))["ended_at"] is None


def test_reader_does_not_follow_record_symlinks(tmp_path: Path) -> None:
    launch = workspace(tmp_path)
    records.started(launch, SERVER, TABLE)
    link = launch.directory / "linked.json"
    link.symlink_to(launch.file(SERVER))
    with pytest.raises(OSError):
        records.read_member(link)


@pytest.mark.parametrize("change", ["grant-group-read", "add-hardlink"])
def test_reader_rejects_nonprivate_files(tmp_path: Path, change: str) -> None:
    launch = workspace(tmp_path)
    records.started(launch, SERVER, TABLE)
    path = launch.file(SERVER)
    if change == "grant-group-read":
        path.chmod(0o640)
    else:
        os.link(path, launch.directory / "linked.json")
    with pytest.raises(ValueError, match="not a private launch record"):
        records.read_member(path)


def test_reader_rejects_oversized_valid_json(tmp_path: Path) -> None:
    launch = workspace(tmp_path)
    records.started(launch, SERVER, TABLE)
    path = launch.file(SERVER)
    bounded = path.read_bytes().ljust(records.MAX_RECORD, b" ")
    path.write_bytes(bounded)
    assert records.read_member(path)["member_id"] == SERVER.id
    path.write_bytes(bounded + b" ")
    with pytest.raises(ValueError, match="launch record too large"):
        records.read_member(path)


@pytest.mark.parametrize(
    ("with_metadata", "returncode", "recorded_actions"),
    [(False, 0, []), (True, None, ["start"]), (True, 0, ["start", "end"])],
    ids=["unmanaged", "child-still-running", "child-reaped"],
)
def test_watcher_dispatches_only_observed_lifecycle_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_metadata: bool,
    returncode: int | None,
    recorded_actions: list[str],
) -> None:
    env = metadata(tmp_path, CODEX_ID) if with_metadata else {}
    child = Mock(spec=subprocess.Popen, pid=SERVER.child, returncode=None)
    spawn_recorder = Mock(return_value=Mock(spec=subprocess.Popen))
    monkeypatch.setattr(subprocess, "Popen", spawn_recorder)
    with records.watch_child(SERVER.kind, child, env, session_at_end=lambda: "thread-1"):
        child.returncode = returncode
    calls = [call.args[0] for call in spawn_recorder.call_args_list]
    assert [argv[4] for argv in calls] == recorded_actions
    assert [argv[9:] for argv in calls] == [[], ["thread-1"]][: len(calls)]


def test_harness_child_keeps_normal_environment_only(tmp_path: Path) -> None:
    kept = {"PATH": "/fixture/bin", "LANG": "C", "PRATFALL_RUN_LOG": "/fixture/runs.jsonl"}
    original = metadata(tmp_path, UUID) | kept
    assert records.harness_env(original) == {"XDG_STATE_HOME": str(tmp_path), **kept}
    assert original[records.LAUNCH] == UUID


def test_packaged_recorder_observes_its_real_pi_parent(tmp_path: Path) -> None:
    env = metadata(tmp_path, UUID)
    pid = os.getpid()
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "slimemold.launch_records",
            "start",
            "pi",
            UUID,
            str(pid),
            str(pid),
            "native-1",
        ],
        env=env,
        capture_output=True,
        check=True,
        timeout=5,
    )
    assert result.stdout == b""
    launch = records.identity(env, records.Kind.PI)
    assert launch is not None
    record = records.read_member(launch.file(records.Member(records.Kind.PI, UUID, pid, pid)))
    assert record["owner"] == records.process(pid, processes())
    assert record["session_id"] == "native-1"
    assert record["child"] is None


@pytest.mark.parametrize("session", [None, CODEX_ID])
def test_a_fixture_waits_for_a_launch_writer_and_not_for_a_mention_of_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: str | None
) -> None:
    spawned = Mock()
    with monkeypatch.context() as patch:
        patch.setattr("slimemold.runtime.launch_records.subprocess.Popen", spawned)
        member = records.Member(records.Kind.CLAUDE, UUID, os.getpid(), 999_999_998, session)
        records.notify("start", member, metadata(tmp_path, UUID))
    writer = spawned.call_args.args[0]
    owners = {str(os.getpid())}
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    mention = [*sleeper, f"A brief about {' '.join(writer[1:])} and more"]
    with subprocess.Popen(mention) as brief:
        try:
            assert not running_launch_writers(owners)
            with subprocess.Popen([*sleeper, *writer[1:]]) as running:
                try:
                    wait_until(lambda: running_launch_writers(owners))
                    assert running_launch_writers(set())
                    assert not running_launch_writers({"999999999"})
                finally:
                    running.kill()
            wait_until(lambda: not running_launch_writers(owners))
        finally:
            brief.kill()


def replaced_under(
    monkeypatch: pytest.MonkeyPatch, path: Path, times: int, document: dict[str, object]
) -> None:
    real, left = os.open, [times]

    def open_then_replace(target: object, flags: int, *rest: int, dir_fd: int | None = None) -> int:
        fd = real(target, flags, *rest, dir_fd=dir_fd)  # type: ignore[arg-type]
        if target == path and left[0]:
            left[0] -= 1
            replace_file(path, json.dumps(document) + "\n")
        return fd

    monkeypatch.setattr(os, "open", open_then_replace)


def test_a_record_replaced_during_the_read_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "member.json"
    replace_file(path, json.dumps({"ended_at": None}) + "\n")
    replaced_under(monkeypatch, path, len(REOPEN_PAUSES) - 1, {"ended_at": 7})
    assert records.read_member(path) == {"ended_at": 7}


def test_a_record_that_keeps_being_replaced_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "member.json"
    replace_file(path, json.dumps({"ended_at": None}) + "\n")
    replaced_under(monkeypatch, path, len(REOPEN_PAUSES), {"ended_at": 7})
    with pytest.raises(ValueError, match="replaced while it was read"):
        records.read_member(path)


def test_record_session_sets_first_id_once_and_preserves_on_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = {
        10: Process(1, datetime(2026, 1, 1, tzinfo=UTC), "host"),
        20: Process(10, datetime(2026, 1, 1, tzinfo=UTC), "codex"),
    }
    monkeypatch.setattr(records, "processes", lambda: table)
    env = metadata(tmp_path, "deadbeef")
    launch = records.identity(env, records.Kind.CODEX_SERVER)
    assert launch is not None
    member = records.Member(records.Kind.CODEX_SERVER, UUID, 10, 20)
    records.started(launch, member, table)
    path = launch.file(member)
    assert records.read_member(path)["session_id"] is None

    records.record_session(launch, replace(member, session="thread-1"))
    assert records.read_member(path)["session_id"] == "thread-1"

    records.record_session(launch, replace(member, session="thread-2"))
    assert records.read_member(path)["session_id"] == "thread-1"

    records.ended(launch, member, 123456)
    closed = records.read_member(path)
    assert closed["session_id"] == "thread-1"
    assert closed["ended_at"] == 123456

    records.record_session(launch, replace(member, session="thread-3"))
    assert records.read_member(path)["session_id"] == "thread-1"


@pytest.mark.parametrize("ending", ["exit_tool", "forced_end", "crash", "reboot"])
def test_watch_child_keeps_recorded_session_across_endings(tmp_path: Path, ending: str) -> None:
    env = metadata(tmp_path, "deadbeef")
    launch = records.identity(env, records.Kind.CODEX_SERVER)
    assert launch is not None
    expected = f"thread-{ending}"

    with (
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"]) as child,
        records.watch_child(
            records.Kind.CODEX_SERVER,
            child,
            env,
            session_at_end=(lambda: expected) if ending == "exit_tool" else (lambda: None),
        ) as update_session,
    ):
        member_file = next((launch.directory).glob("test-agent.deadbeef.codex-server.*.json"), None)
        deadline = time.monotonic() + 5
        while member_file is None and time.monotonic() < deadline:
            time.sleep(0.02)
            if launch.directory.exists():
                member_file = next(
                    launch.directory.glob("test-agent.deadbeef.codex-server.*.json"), None
                )
        assert member_file is not None
        update_session(expected)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if records.read_member(member_file).get("session_id") == expected:
                break
            time.sleep(0.02)
        assert records.read_member(member_file)["session_id"] == expected

        if ending in ("exit_tool", "forced_end"):
            child.terminate()
            child.wait(timeout=5)
        elif ending == "crash":
            child.kill()
            child.wait(timeout=5)
        else:
            child.kill()
            child.wait(timeout=5)
            child.returncode = None

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        saved = records.read_member(member_file)
        if ending == "reboot" or saved.get("ended_at") is not None:
            break
        time.sleep(0.02)
    saved = records.read_member(member_file)
    assert saved["session_id"] == expected
    if ending == "reboot":
        assert saved["ended_at"] is None
    else:
        assert saved["ended_at"] is not None


def test_record_session_and_ended_do_not_overwrite_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = {
        10: Process(1, datetime(2026, 1, 1, tzinfo=UTC), "host"),
        20: Process(10, datetime(2026, 1, 1, tzinfo=UTC), "codex"),
    }
    monkeypatch.setattr(records, "processes", lambda: table)
    env = metadata(tmp_path, "deadbeef")
    launch = records.identity(env, records.Kind.CODEX_SERVER)
    assert launch is not None
    member = records.Member(records.Kind.CODEX_SERVER, UUID, 10, 20)
    records.started(launch, member, table)
    path = launch.file(member)

    real_read = records.read_member
    first_read = Event()
    release_first = Event()
    reads = 0

    def overlapped_read(target: Path) -> dict[str, object]:
        nonlocal reads
        reads += 1
        data = real_read(target)
        if reads == 1:
            first_read.set()
            release_first.wait(timeout=2)
        return data

    monkeypatch.setattr(records, "read_member", overlapped_read)
    updater = Thread(target=records.record_session, args=(launch, replace(member, session="s1")))
    updater.start()
    assert first_read.wait(timeout=2)
    closer = Thread(target=records.ended, args=(launch, member, 987654))
    closer.start()
    time.sleep(0.05)
    release_first.set()
    updater.join(timeout=5)
    closer.join(timeout=5)

    saved = real_read(path)
    assert saved["session_id"] == "s1"
    assert saved["ended_at"] == 987654


def test_antigravity_single_process_launch_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = {20: Process(1, STAMP, "agy"), 21: Process(20, STAMP, "agy")}
    monkeypatch.setattr(records, "processes", lambda: table)
    env = {
        records.AGENT: "lead-a",
        records.LAUNCH: UUID,
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "ANTIGRAVITY_HOME": str(tmp_path / "antigravity"),
    }
    launch = records.identity(env, records.Kind.ANTIGRAVITY)
    assert launch is not None
    member = records.Member(records.Kind.ANTIGRAVITY, UUID, 20, 20)
    records.started(launch, member, table)
    saved = records.read_member(launch.file(member))
    assert saved["harness"] == "antigravity"
    assert saved["member"] == "antigravity"
    assert saved["child"] is None
    assert saved["home"] == str(tmp_path / "antigravity")
    with pytest.raises(ValueError, match="Antigravity launch must name its own process"):
        records.started(launch, records.Member(records.Kind.ANTIGRAVITY, UUID, 20, 21), table)
