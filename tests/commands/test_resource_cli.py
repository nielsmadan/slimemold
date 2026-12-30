import fcntl
import json
import os
import sys
import time
from argparse import Namespace
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest

from fixtures.rules_fixture import install_list
from slimemold import cli
from slimemold.commands import resource_cli
from slimemold.config import recipient_list, service_policy
from slimemold.diagnostics import (
    resource_cases,
    resource_history,
    resource_owners,
    resource_recorded_run,
)
from slimemold.diagnostics.resource_policy import DiskPolicy, disk_row
from slimemold.runtime import resource_sample
from slimemold.runtime.resource_sample import DiskReading, ProcessReading, Sample


def test_minute_reading_through_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reading = ProcessReading(11, 1, 150_000_000, 20_000_000, 8192, "worker", 501)
    sample = Sample("example-boot", 180, 180.0, "normal", (reading,), {}, ())
    collect = Mock(return_value=sample)
    monkeypatch.setattr(resource_sample, "collect", collect)
    monkeypatch.setattr(resource_owners, "owners", lambda *_: ({}, ()))
    monkeypatch.setattr(resource_cases, "pin_owned", lambda *_: None)
    root = ["--state-dir", str(tmp_path)]
    assert cli.main(["resources", "sample", *root]) == 0
    collect.assert_called_once_with("/")
    assert capsys.readouterr().out == ""
    assert cli.main(["resources", "status", "--json", *root]) == 0
    latest = json.loads(capsys.readouterr().out)["latest"]
    assert latest["process_count"] == 1
    assert latest["pressure"] == "normal"
    assert cli.main(["resources", "history", "--pid", "11", "--limit", "1", "--json", *root]) == 0
    (entry,) = json.loads(capsys.readouterr().out)["readings"]
    assert entry["processes"][0]["started_us"] == 150_000_000


def test_overlap_skips_collection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "resources"
    directory.mkdir(mode=0o700)
    collect = Mock()
    monkeypatch.setattr(resource_sample, "collect", collect)
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert resource_cli.sample_once(tmp_path, tmp_path / "bindings") == "busy"
    finally:
        os.close(fd)
    collect.assert_not_called()


def test_monitor_without_approval_cannot_change_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(service_policy, "service_home", lambda: tmp_path)
    monkeypatch.setattr(resource_cli, "processes", dict)
    monkeypatch.setattr(resource_cli, "caller", lambda *_: Mock(agent="different", session="s"))
    monkeypatch.setattr(resource_cli, "monitor_allowed", lambda *_: False)
    follow = Mock()
    monkeypatch.setattr(resource_cases, "follow_case", follow)
    assert cli.main(["resources", "follow", "example-id"]) == 1
    assert "configured resource monitor" in capsys.readouterr().err
    follow.assert_not_called()


def test_installed_recipient_and_pause_rechecked_at_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / ".config"
    directory = config / "slimemold"
    directory.mkdir(parents=True)
    (directory / "resources.toml").write_text('monitor = "observer"')
    (directory / "config.toml").write_text(
        'agents_dir="agents"\nprompt_dir="prompts"\nwrapper_dir="wrappers"\n'
        'bellhop_config="../bellhop/config.toml"\ndefault_cwd="work"\n'
        'clock_recipients=["observer","other"]\n[homes]\n'
    )
    policy = service_policy.ClockPolicy(frozenset({"observer", "elsewhere"}))
    monkeypatch.setattr(service_policy, "installed_policy", lambda: policy)
    assert resource_cli.recipients(config, tmp_path) == {"observer"}
    assert resource_cli.monitor_allowed(tmp_path, "observer")
    monkeypatch.setattr(
        service_policy,
        "pause_decision",
        lambda _: service_policy.StartDecision("paused", "pause marker present"),
    )
    assert resource_cli.recipients(config, tmp_path) == frozenset()
    assert not resource_cli.monitor_allowed(tmp_path, "observer")


def test_cleanup_authority_uses_administrator_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_policy, "access", lambda *_: False)
    anchor = tmp_path / "etc"
    directory = anchor / "slimemold"
    directory.mkdir(parents=True, mode=0o700)
    assert service_policy.cleanup_monitor(anchor, os.getuid()) is None
    policy = directory / "resource-cleanup.toml"
    policy.write_text('monitor = "observer"')
    policy.chmod(0o644)
    assert service_policy.cleanup_monitor(anchor, os.getuid()) == "observer"
    with monkeypatch.context() as acl:
        acl.setattr(
            service_policy, "access", lambda path, mode: path == directory and mode == os.W_OK
        )
        with pytest.raises(ValueError, match="protected from the service account"):
            service_policy.cleanup_monitor(anchor, os.getuid())
    with monkeypatch.context() as acl:
        acl.setattr(sys, "platform", "darwin")
        acl.setattr(
            service_policy,
            "access",
            lambda path, mode: path == directory and mode == 1 << 14,
        )
        with pytest.raises(ValueError, match="protected from the service account"):
            service_policy.cleanup_monitor(anchor, os.getuid())
    policy.chmod(0o666)
    with pytest.raises(ValueError, match="administrator-owned"):
        service_policy.cleanup_monitor(anchor, os.getuid())
    policy.unlink()
    target = tmp_path / "replacement"
    target.write_text('monitor = "observer"')
    policy.symlink_to(target)
    with pytest.raises(OSError):
        service_policy.cleanup_monitor(anchor, os.getuid())


def test_administrator_can_revoke_action_between_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_policy, "service_home", lambda: tmp_path)
    monkeypatch.setattr(resource_cli, "processes", dict)
    identity = Mock(agent="observer")
    monkeypatch.setattr(resource_cli, "caller", lambda *_: identity)
    monkeypatch.setattr(resource_cli, "monitor_allowed", lambda *_: True)
    grants = iter(("observer", None, "another-agent"))
    monkeypatch.setattr(service_policy, "installed_cleanup_monitor", lambda: next(grants))

    def follow(*args: object, authorize: Callable[[], bool], **kwargs: object) -> dict[str, object]:
        return {"decisions": [authorize(), authorize(), authorize()]}

    monkeypatch.setattr(resource_cases, "follow_case", follow)
    args = Namespace(resource_command="follow", finding="case", disposition=None, evidence=None)
    assert resource_cli.change_case(args) == {"decisions": [True, False, False]}


def test_status_by_id_reads_finding_without_acting(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["resources", "status", "--state-dir", str(tmp_path), "--json"]
    path = tmp_path / "resources/readings.sqlite3"
    for minute in (60, 120):
        sample = Sample("test-boot", minute, float(minute), "critical", (), {}, ())
        assert resource_history.record(path, sample, {}, ())
    assert cli.main(base) == 0
    (current,) = json.loads(capsys.readouterr().out)["findings"]
    assert cli.main([*base, "--finding", current["id"]]) == 0
    assert json.loads(capsys.readouterr().out) == {"finding": current, "case": None}
    assert sorted(item.name for item in path.parent.iterdir()) == ["readings.sqlite3"]
    assert cli.main([*base, "--finding", "resource-" + "0" * 32]) == 1
    assert "unavailable" in capsys.readouterr().err


def test_register_uses_installed_state_and_exact_selected_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(service_policy, "service_home", lambda: tmp_path)
    api = Mock(return_value=Mock(id="run:" + "a" * 32))
    monkeypatch.setattr(resource_recorded_run, "register", api)
    assert (
        cli.main(
            [
                "resources",
                "register-exclusive",
                "--boot",
                "boot",
                "--pid",
                "123",
                "--started-us",
                "456",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"evidence": "run:" + "a" * 32}
    clock = tmp_path / ".local/state/slimemold/clock"
    assert api.call_args.args == (clock / "resources/readings.sqlite3", ("boot", 123, 456))
    assert api.call_args.kwargs["launch_dir"] == clock / "launches"


@pytest.mark.parametrize("limit", [frozenset({"observer", "other"}), None])
def test_the_resource_monitor_follows_the_installed_list_not_the_config_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: frozenset[str] | None
) -> None:
    config = tmp_path / ".config"
    directory = config / "slimemold"
    directory.mkdir(parents=True)
    (directory / "resources.toml").write_text('monitor = "observer"')
    (directory / "config.toml").write_text(
        'agents_dir="agents"\nprompt_dir="prompts"\nwrapper_dir="wrappers"\n'
        'bellhop_config="../bellhop/config.toml"\ndefault_cwd="work"\n'
        'clock_recipients=["observer"]\n[homes]\n'
    )
    policy = service_policy.ClockPolicy(limit)
    monkeypatch.setattr(service_policy, "installed_policy", lambda: policy)
    path = install_list(directory, tmp_path, "other")
    assert resource_cli.recipients(config, tmp_path) == {"other"}
    assert not resource_cli.monitor_allowed(tmp_path, "observer")
    path.write_text("clock_recipients = []\n")
    with pytest.raises(recipient_list.Damaged, match=r"^recipients\.toml: "):
        resource_cli.recipients(config, tmp_path)
    with pytest.raises(recipient_list.Damaged, match=r"^recipients\.toml: "):
        resource_cli.monitor_allowed(tmp_path, "observer")


def test_without_an_admin_list_a_missing_list_stops_the_resource_monitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / ".config/slimemold"
    directory.mkdir(parents=True)
    (directory / "resources.toml").write_text('monitor = "observer"')
    (directory / "config.toml").write_text(
        'agents_dir="agents"\nprompt_dir="prompts"\nwrapper_dir="wrappers"\n'
        'bellhop_config="../bellhop/config.toml"\ndefault_cwd="work"\n'
        'clock_recipients=["observer"]\n[homes]\n'
    )
    policy = service_policy.ClockPolicy(None)
    monkeypatch.setattr(service_policy, "installed_policy", lambda: policy)
    with pytest.raises(recipient_list.Damaged, match=r"^recipients\.toml: missing"):
        resource_cli.monitor_allowed(tmp_path, "observer")


GIB = 1024**3
DISK_CONFIG = """
monitor = "observer"
[disk]
path = "/example"
available_warning_gib = 50
free_floor_gib = 5
[[disk.build_tiers]]
start_free_gib = 20
stop_free_gib = 10
start_available_gib = 80
stop_available_gib = 60
[[disk.build_tiers]]
start_free_gib = 40
stop_free_gib = 30
start_available_gib = 160
stop_available_gib = 120
"""


def disk_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: int, config: str = DISK_CONFIG
) -> list[str]:
    monkeypatch.setattr(
        resource_sample,
        "read_disk",
        lambda path: DiskReading(path, 900 * GIB, free * GIB, 200 * GIB, "macos_important"),
    )
    path = tmp_path / "resources.toml"
    path.write_text(config)
    return ["resources", "disk", "--config", str(path)]


def test_disk_json_reports_figures_and_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.5)
    assert cli.main([*disk_command(tmp_path, monkeypatch, 35), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document.pop("thresholds")["free_floor_bytes"] == 5 * GIB
    assert document == {
        "schema_version": 1,
        "path": "/example",
        "at": 1_800_000_000,
        "total_bytes": 900 * GIB,
        "free_bytes": 35 * GIB,
        "available_bytes": 200 * GIB,
        "available_source": "macos_important",
        "available_known": True,
        "valid": True,
        "severity": None,
        "reason": None,
        "max_builds_to_start": 1,
        "max_builds_to_keep_running": 2,
    }


def test_disk_summary_shows_both_figures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(disk_command(tmp_path, monkeypatch, 4)) == 0
    assert capsys.readouterr().out == (
        "/example: 4.0 GiB free, 200.0 GiB available, 900.0 GiB total\n"
        "Disk: critical: free space is below its floor\n"
        "Builds: another may start: while fewer than 0 run; may keep running: 0\n"
    )


@pytest.mark.parametrize(
    ("free", "options", "code"),
    [
        pytest.param(40, ["--check-start", "--running", "1"], 0, id="start"),
        pytest.param(35, ["--check-start", "--running", "1"], 75, id="wait"),
        pytest.param(15, ["--check-start"], 75, id="wait-with-none-running"),
        pytest.param(15, ["--check-running"], 0, id="keep-running"),
        pytest.param(15, ["--check-running", "--slot", "2"], 75, id="stop"),
        pytest.param(500, ["--check-running", "--slot", "3"], 75, id="more-builds-than-tiers"),
    ],
)
def test_build_gate_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: int, options: list[str], code: int
) -> None:
    assert cli.main([*disk_command(tmp_path, monkeypatch, free), *options]) == code


def test_build_gate_prints_its_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main([*disk_command(tmp_path, monkeypatch, 15), "--check-start"])
    assert capsys.readouterr().out.endswith("\nAnswer: wait\n")


@pytest.mark.parametrize(
    ("free", "options", "code"),
    [
        pytest.param(50, ["--check-running"], 1, id="only-available-is-short"),
        pytest.param(9, ["--check-running"], 75, id="free-is-short"),
        pytest.param(100, ["--check-running", "--slot", "1"], 0, id="free-covers-available-limit"),
        pytest.param(50, ["--check-running", "--slot", "3"], 75, id="more-builds-than-tiers"),
    ],
)
def test_unknown_available_space_never_stops_a_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: int, options: list[str], code: int
) -> None:
    command = disk_command(tmp_path, monkeypatch, free)
    size = free * GIB
    reading = DiskReading("/", 900 * GIB, size, size, "statvfs", available_known=False)
    monkeypatch.setattr(resource_sample, "read_disk", lambda _path: reading)
    assert cli.main([*command, *options]) == code


def summary(policy: DiskPolicy | None, available: int = 50, *, known: bool = True) -> list[str]:
    reading = DiskReading(
        "/", 900 * GIB, 20 * GIB, available * GIB, "macos_important", available_known=known
    )
    return resource_cli.disk_summary(disk_row(reading, policy)).splitlines()


@pytest.mark.parametrize(
    ("policy", "text"),
    [
        pytest.param(None, "Disk: no limits configured", id="no-table"),
        pytest.param(DiskPolicy(), "Disk: no limits configured", id="empty-table"),
        pytest.param(DiskPolicy(free_floor_bytes=GIB), "Disk: no limit crossed", id="healthy"),
        pytest.param(
            DiskPolicy(available_warning_bytes=60 * GIB),
            "Disk: warning: available space is low",
            id="low-available",
        ),
    ],
)
def test_disk_summary_names_the_limit_state(policy: DiskPolicy | None, text: str) -> None:
    assert summary(policy)[1:] == [text, "Builds: no build tiers configured"]


def test_disk_summary_marks_unknown_available_space() -> None:
    assert summary(None, known=False)[0] == "/: 20.0 GiB free, unknown available, 900.0 GiB total"


@pytest.mark.parametrize(
    "config",
    [
        pytest.param('monitor = "observer"', id="no-disk-table"),
        pytest.param('monitor = "observer"\n[disk]', id="no-build-tiers"),
    ],
)
@pytest.mark.parametrize("check", ["--check-start", "--check-running"])
def test_build_gate_needs_configured_tiers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    config: str,
    check: str,
) -> None:
    assert cli.main([*disk_command(tmp_path, monkeypatch, 500, config), check]) == 1
    assert "no disk.build_tiers are configured" in capsys.readouterr().err


def test_disk_reads_the_root_volume_without_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    disk_command(tmp_path, monkeypatch, 35)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty"))
    assert cli.main(["resources", "disk", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert (document["path"], document["valid"], document["thresholds"]) == ("/", True, None)


def test_disk_uses_the_installed_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    disk_command(tmp_path, monkeypatch, 35)
    installed_config(tmp_path, monkeypatch)
    assert cli.main(["resources", "disk", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["path"] == "/example"


def test_named_configuration_must_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    command = disk_command(tmp_path, monkeypatch, 35)
    (tmp_path / "resources.toml").unlink()
    assert cli.main(command) == 1
    assert "resources.toml: no such file" in capsys.readouterr().err


@pytest.mark.parametrize(
    "check",
    [
        pytest.param([], id="report"),
        pytest.param(["--check-start"], id="start"),
        pytest.param(["--check-running"], id="running"),
    ],
)
def test_failed_disk_probe_is_no_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    check: list[str],
) -> None:
    command = disk_command(tmp_path, monkeypatch, 35)
    monkeypatch.setattr(resource_sample, "read_disk", Mock(side_effect=OSError("probe failed")))
    assert cli.main([*command, "--json", *check]) == 1
    output = capsys.readouterr()
    document = json.loads(output.out)
    assert (document["valid"], document["reason"]) == (False, "disk_unavailable")
    assert document["free_bytes"] is None
    assert "probe failed" in output.err


def test_invalid_disk_configuration_is_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = 'monitor = "observer"\n[disk]\nextra = 1'
    command = disk_command(tmp_path, monkeypatch, 35, config)
    assert cli.main([*command, "--json", "--check-start"]) == 1
    output = capsys.readouterr()
    document = json.loads(output.out)
    assert (document["valid"], document["reason"]) == (False, "disk_policy_unavailable")
    assert "unknown disk settings: extra" in output.err


@pytest.mark.parametrize(
    "options",
    [
        pytest.param(["--check-start", "--check-running"], id="both-checks"),
        pytest.param(["--check-start", "--slot", "1"], id="slot-for-start"),
        pytest.param(["--check-running", "--running", "0"], id="running-for-running"),
        pytest.param(["--check-start", "--running", "-1"], id="negative-count"),
        pytest.param(["--check-running", "--slot", "0"], id="slot-zero"),
    ],
)
def test_wrong_build_gate_options_are_usage_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main([*disk_command(tmp_path, monkeypatch, 500), *options])
    assert stopped.value.code == 2


def installed_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "config/slimemold"
    directory.mkdir(parents=True)
    (directory / "resources.toml").write_text(DISK_CONFIG)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


def fake_sample(monkeypatch: pytest.MonkeyPatch, *issues: str) -> Mock:
    disk = DiskReading("/example", 900 * GIB, 4 * GIB, 200 * GIB, "macos_important")
    sample = Sample("example-boot", 180, 180.0, "normal", (), {}, issues, disk=disk)
    collect = Mock(return_value=sample)
    monkeypatch.setattr(resource_sample, "collect", collect)
    monkeypatch.setattr(resource_owners, "owners", lambda *_: ({}, ()))
    monkeypatch.setattr(resource_cases, "pin_owned", lambda *_: None)
    return collect


def test_minute_reading_applies_the_installed_disk_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collect = fake_sample(monkeypatch)
    installed_config(tmp_path, monkeypatch)
    assert cli.main(["resources", "sample", "--state-dir", str(tmp_path)]) == 0
    collect.assert_called_once_with("/example")
    report = resource_history.report(tmp_path / "resources/readings.sqlite3")
    assert report["active_finding_count"] == 1


def test_minute_reading_survives_an_invalid_disk_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collect = fake_sample(monkeypatch, "swap_unavailable")
    config = tmp_path / "resources.toml"
    config.write_text("monitor = 3")
    assert resource_cli.sample_once(tmp_path, tmp_path / "bindings", config) == "recorded"
    collect.assert_called_once_with(None)
    latest = resource_history.report(tmp_path / "resources/readings.sqlite3")["latest"]
    assert isinstance(latest, dict)
    assert latest["issues"] == ["swap_unavailable", "disk_policy_unavailable"]


def test_minute_reading_refuses_a_named_configuration_that_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_sample(monkeypatch)
    command = ["resources", "sample", "--state-dir", str(tmp_path)]
    assert cli.main([*command, "--config", str(tmp_path / "missing.toml")]) == 1
