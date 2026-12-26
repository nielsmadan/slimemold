import fcntl
import json
import os
import sys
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
from slimemold.runtime import resource_sample
from slimemold.runtime.resource_sample import ProcessReading, Sample


def test_minute_reading_through_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reading = ProcessReading(11, 1, 150_000_000, 20_000_000, 8192, "worker", 501)
    sample = Sample("example-boot", 180, 180.0, "normal", (reading,), {}, ())
    monkeypatch.setattr(resource_sample, "collect", lambda: sample)
    monkeypatch.setattr(resource_owners, "owners", lambda *_: ({}, ()))
    monkeypatch.setattr(resource_cases, "pin_owned", lambda *_: None)
    root = ["--state-dir", str(tmp_path)]
    assert cli.main(["resources", "sample", *root]) == 0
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
