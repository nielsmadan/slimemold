import os
import stat
import subprocess
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from slimemold import launch_records as records
from slimemold.self_exit import Process, processes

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
    records.ended(launch, replace(SERVER, child=99), at + 1)
    assert records.read_member(launch.file(SERVER))["ended_at"] is None
    records.ended(launch, SERVER, at + 2)
    records.ended(launch, SERVER, at + 3)
    assert records.read_member(launch.file(SERVER))["ended_at"] == at + 2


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


def test_unowned_child_does_not_leave_evidence(tmp_path: Path) -> None:
    launch = workspace(tmp_path)
    with pytest.raises(ValueError, match="child is not owned"):
        records.started(launch, replace(SERVER, child=TERMINAL.child), TABLE)
    assert not launch.directory.exists()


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


def test_harness_child_keeps_normal_environment_only(tmp_path: Path) -> None:
    original = metadata(tmp_path, UUID) | {"PATH": "/fixture/bin", "LANG": "C"}
    assert records.harness_env(original) == {
        "XDG_STATE_HOME": str(tmp_path),
        "PATH": "/fixture/bin",
        "LANG": "C",
    }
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


def claude_fixture(root: Path) -> dict[str, str]:
    binary = root / "claude"
    binary.write_text(
        """#!/bin/sh
if [ "${SLIMEMOLD_LAUNCH_ID+x}" ] || [ "${SLIMEMOLD_LAUNCH_AGENT+x}" ]; then exit 90; fi
if [ -z "$SLIMEMOLD_EXIT_ADAPTER" ]; then exit 91; fi
if [ "$EXPECT_LAUNCH_RECORD" = yes ]; then
    for wait in 1 2 3 4 5; do
        set -- "$XDG_STATE_HOME"/slimemold/clock/launches/*.json
        [ -f "$1" ] && exit 23
        /bin/sleep 1
    done
    exit 92
fi
exit 23
"""
    )
    binary.chmod(0o700)
    return metadata(root, UUID) | {"HOME": str(root), "PATH": f"{root}:/usr/bin:/bin"}


@pytest.mark.parametrize("recordable", [True, False])
def test_claude_host_recording_does_not_change_child_exit(tmp_path: Path, recordable: bool) -> None:
    env = claude_fixture(tmp_path) | {"EXPECT_LAUNCH_RECORD": "yes" if recordable else "no"}
    launch = records.identity(env, records.Kind.CLAUDE)
    assert launch is not None
    if not recordable:
        launch.directory.parent.mkdir(parents=True)
        launch.directory.write_text("occupied")
    result = subprocess.run(
        [sys.executable, "-I", "-m", "slimemold.claude_host", "--session-id", "native-1"],
        env=env,
        capture_output=True,
        check=False,
        timeout=9,
    )
    assert result.returncode == 23, result.stderr
    if not recordable:
        assert launch.directory.read_text() == "occupied"
        return
    (path,) = launch.directory.glob("*.json")
    deadline = time.monotonic() + 3
    while (record := records.read_member(path))["ended_at"] is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert record["member"] == "claude"
    assert record["session_id"] == "native-1"
    assert record["harness"] == "claude"
    assert isinstance(record["ended_at"], int)
