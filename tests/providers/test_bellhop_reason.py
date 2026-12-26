import os
from pathlib import Path

import pytest

from fixtures.provider_fixture import SHOWN
from fleet_cycle.test_cycle_cli import installed
from fleet_cycle.test_restart import town
from providers.test_provider_command import BACK, OUT, Switch, switch
from providers.test_provider_return import TICK, scheduled, time_is_over
from slimemold.cli import main
from slimemold.providers import bellhop_reason
from slimemold.providers.bellhop_reason import PROBE, TEXT, supported

__all__ = ["installed", "switch", "town"]

WAITS = f"it waits for its provider: anthropic is out until {SHOWN}"


def fake_bellhop(directory: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> Path:
    tool = directory / "bellhop"
    tool.write_text(f"#!/bin/sh\n{script}\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    return tool


def test_a_bellhop_that_answers_with_the_text_knows_the_key_and_reads_a_config_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = tmp_path / "seen"
    fake_bellhop(
        tmp_path,
        monkeypatch,
        f'{{ echo "$@"; cat "$XDG_CONFIG_HOME/bellhop/config.toml"; echo "$XDG_CONFIG_HOME"; '
        f'echo "$XDG_STATE_HOME"; echo "$BELLHOP_RUNTIME_DIR"; }} > {seen}\n'
        f"""echo '{{"error": {{"message": "cannot launch '"'probe'"': {TEXT} (x)"}}}}'; exit 2""",
    )
    monkeypatch.setenv("XDG_STATE_HOME", "/the/real/one")
    assert supported()
    asked, *config, config_home, state_home, runtime = seen.read_text().splitlines()
    assert asked == "launch probe --json" and "\n".join(config) + "\n" == PROBE
    assert state_home == config_home and runtime == f"{config_home}/run"
    assert not Path(config_home).exists()


@pytest.mark.parametrize(
    "script",
    [
        """echo '{"error": {"message": "agents.probe.unavailable: unknown key"}}'; exit 2""",
        "exit 1",
        "sleep 5",
    ],
)
def test_a_bellhop_that_refuses_the_key_or_does_not_answer_gets_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    monkeypatch.setattr(bellhop_reason, "WITHIN", 1)
    fake_bellhop(tmp_path, monkeypatch, script)
    assert not supported()


def test_a_waiting_agent_says_why_until_it_has_its_command_again(
    switch: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bellhop_reason, "supported", lambda: True)
    assert main([*OUT, "--yes"]) == 0
    assert switch.entry("cedar")["unavailable"] == WAITS
    assert "command" not in switch.entry("cedar")
    assert "unavailable" not in switch.entry("alder")
    assert main([*BACK, "--yes"]) == 0
    assert "unavailable" not in switch.entry("cedar") and "command" in switch.entry("cedar")


def test_the_clock_drops_the_reason_on_return_and_keeps_it_for_who_still_waits(
    switch: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bellhop_reason, "supported", lambda: True)
    scheduled(switch)
    assert main([*OUT, "--yes"]) == 0
    assert main(["provider", "out", "router", "--until", SHOWN, "--yes"]) == 0
    path = switch.town.installed.home / ".config/bellhop/config.toml"
    before = path.read_text()
    time_is_over(switch, "router")
    assert main(TICK) == 0
    assert switch.entry("cedar")["unavailable"] == WAITS
    assert "unavailable" not in switch.entry("alder")
    rendered = path.read_text()
    assert rendered != before and switch.sync() == 0
    assert path.read_text() == rendered
    time_is_over(switch, "anthropic")
    assert main(TICK) == 0
    assert "unavailable" not in path.read_text() and "command" in switch.entry("cedar")


def test_a_bellhop_that_does_not_know_the_key_never_gets_it(
    switch: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main([*OUT, "--yes"]) == 0
    assert "unavailable" not in switch.entry("cedar") and "command" not in switch.entry("cedar")
