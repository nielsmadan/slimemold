import json
import os
import subprocess
from pathlib import Path

import pytest

from slimemold import service_policy
from slimemold.cli import main
from slimemold.nudge import State
from slimemold.store import NAME, read

RECIPIENTS = 'clock_recipients = ["sample"]\n'
START = ["policy", "start-check", "--json"]


@pytest.fixture
def policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    anchor = tmp_path / "etc"
    directory = anchor / "slimemold"
    directory.mkdir(parents=True, mode=0o700)
    path = directory / "clock.toml"
    path.write_text(RECIPIENTS)
    monkeypatch.setattr(
        service_policy, "installed_policy", lambda: service_policy.read_policy(anchor, os.getuid())
    )
    return path


def set_marker(policy: Path, marker: Path) -> None:
    policy.write_text(RECIPIENTS + f"pause_marker = {json.dumps(str(marker))}\n")


@pytest.fixture
def clock_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    config = home / ".config/slimemold/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        'agents_dir = "agents"\nprompt_dir = "prompts"\nwrapper_dir = "wrap"\n'
        'bellhop_config = "../bellhop/config.toml"\ndefault_cwd = "work"\n'
        'schedule_file = "schedule.jsonl"\nclock_recipients = ["sample"]\n'
        '[homes]\n[nudge]\nmembers = ["sample"]\n'
    )
    config.with_name("schedule.jsonl").write_text("")
    monkeypatch.setattr(service_policy, "service_home", lambda: home)
    monkeypatch.setenv("HOME", str(tmp_path / "alternate-home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "alternate-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "alternate-state"))

    def unexpected(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        pytest.fail(f"unexpected service call: {argv}")

    monkeypatch.setattr("slimemold.clock_io.subprocess.run", unexpected)
    return home / ".local/state/slimemold/clock"


def check(capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, object]]:
    code = main(START)
    return code, dict(json.loads(capsys.readouterr().out))


def test_start_check_distinguishes_unconfigured_clear_and_paused(
    policy: Path, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check(capsys) == (
        0,
        {"schema_version": 1, "decision": "allowed", "reason": "pause marker not configured"},
    )
    marker = marker_dir / "paused"
    set_marker(policy, marker)
    assert check(capsys) == (
        0,
        {"schema_version": 1, "decision": "allowed", "reason": "pause marker absent"},
    )
    marker.symlink_to(marker_dir / "missing")
    assert check(capsys) == (
        75,
        {"schema_version": 1, "decision": "paused", "reason": "pause marker present"},
    )
    assert marker.readlink() == marker_dir / "missing"


def test_invalid_policy_is_unavailable_not_an_intentional_pause(
    policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    policy.write_text(RECIPIENTS + 'pause_marker = "relative"\n')
    code, report = check(capsys)
    assert (code, report["schema_version"], report["decision"]) == (69, 1, "unavailable")
    assert "absolute file path" in str(report["reason"])


def test_start_check_reports_unavailable_when_the_marker_directory_is_missing(
    policy: Path, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    set_marker(policy, marker_dir / "missing/paused")
    code, report = check(capsys)
    assert (code, report["decision"]) == (69, "unavailable")
    assert "cannot trust pause marker directory" in str(report["reason"])


@pytest.mark.parametrize("command", ["tick", "nudge"])
def test_a_paused_service_records_an_observation_but_not_a_run_or_rotation(
    command: str,
    clock_home: Path,
    policy: Path,
    marker_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = marker_dir / "paused"
    set_marker(policy, marker)
    marker.write_text("held")
    clock_home.mkdir(parents=True)
    rotation = clock_home / "nudge.json"
    State(turn=1).save(rotation)
    before = rotation.read_bytes()

    assert main([command, "--as-clock", "--apply"]) == 0

    result = json.loads(capsys.readouterr().out)
    assert (result["event"], result["status"], result["decision"], result["reason"]) == (
        command,
        "paused",
        "paused",
        "pause marker present",
    )
    page = read(clock_home / NAME)
    (entry,) = (record.entry for record in page.records)
    assert (entry.kind, entry.at, entry.body) == ("event", result["at"], result)
    assert page.problems == []
    assert sorted(p.name for p in clock_home.iterdir()) == [NAME, "nudge.json"]
    assert rotation.read_bytes() == before
    assert marker.read_text() == "held"


@pytest.mark.parametrize("command", ["tick", "nudge"])
def test_an_unavailable_marker_is_a_service_hold_not_a_failed_run(
    command: str,
    clock_home: Path,
    policy: Path,
    marker_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    set_marker(policy, marker_dir / "missing/paused")
    assert main([command, "--as-clock", "--apply"]) == 0
    event = json.loads(capsys.readouterr().out)
    assert (event["event"], event["status"], event["decision"]) == (
        command,
        "paused",
        "unavailable",
    )
    assert "cannot trust pause marker directory" in event["reason"]
    (record,) = read(clock_home / NAME).records
    assert (record.entry.kind, record.entry.body) == ("event", event)


def test_paused_preview_does_not_create_history(
    clock_home: Path, policy: Path, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = marker_dir / "paused"
    marker.touch()
    set_marker(policy, marker)
    assert main(["tick", "--as-clock"]) == 0
    event = json.loads(capsys.readouterr().out)
    assert (event["status"], event["apply"]) == ("paused", False)
    assert not clock_home.exists()


def test_a_history_write_error_does_not_turn_a_pause_into_a_failed_run(
    clock_home: Path, policy: Path, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    set_marker(policy, marker_dir / "missing/paused")
    clock_home.mkdir(parents=True)
    store = clock_home / NAME
    store.write_bytes(b"not a database")
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    result = capsys.readouterr()
    assert json.loads(result.out)["status"] == "paused"
    assert json.loads(result.err)["event"] == "pause-history"
    assert store.read_bytes() == b"not a database"


def test_unreadable_policy_is_still_counted_as_a_failed_run(
    clock_home: Path, policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    policy.unlink()
    assert main(["tick", "--as-clock", "--apply"]) == 1
    error = json.loads(capsys.readouterr().err)
    start, event, finish = (record.entry for record in read(clock_home / NAME).records)
    assert error["status"] == "error"
    assert (start.kind, start.body["service"], event.body, finish.body) == (
        "run-start",
        True,
        error,
        {"exit": 1},
    )


def test_removing_the_marker_allows_the_next_service_tick(
    clock_home: Path, policy: Path, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = marker_dir / "paused"
    set_marker(policy, marker)
    marker.touch()
    args = ["tick", "--as-clock", "--apply"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "paused"
    marker.unlink()
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["due"] == 0
    entries = [r.entry for r in read(clock_home / NAME).records]
    assert [entry.kind for entry in entries] == ["event", "run-start", "event", "run-finish"]
    assert entries[-1].body == {"exit": 0}


def test_interactive_tick_remains_available_during_a_service_pause(
    tmp_path: Path, policy: Path, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = marker_dir / "paused"
    marker.touch()
    set_marker(policy, marker)
    schedule = tmp_path / "schedule.jsonl"
    schedule.write_text("")
    state = tmp_path / "interactive-state"
    assert main(["tick", "--schedule", str(schedule), "--state-dir", str(state), "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["due"] == 0
    run = read(state / NAME).records[0].entry
    assert (run.kind, run.body["service"]) == ("run-start", False)
