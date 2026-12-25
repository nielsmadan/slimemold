import json
import os
import tomllib
from datetime import datetime
from types import SimpleNamespace

import pytest

from provider_fixture import SHOWN, UNTIL
from slimemold import provider_out, restart
from slimemold.cli import main
from slimemold.provider_record import NAME, load
from slimemold.self_exit import Process
from test_restart import Town, this_minute, town
from test_terminal import BEGAN

__all__ = ["this_minute", "town"]

OWN = 'harness = "claude"\nmodel = "m"\neffort = "high"\n'
PI = '\n[alternative]\nharness = "pi"\nmodel = "router/m"\neffort = "low"\n'
OUT = ("provider", "out", "anthropic", "--until", SHOWN)
BACK = ("provider", "back", "anthropic")
ALONE = (
    "still running, left alone; it can use what is left of the allowance until its turn ends, "
    "and once its session has ended it cannot start until its provider is back"
)


class Switch:
    def __init__(self, town: Town) -> None:
        self.town = town
        self.directory = town.installed.home / ".config/slimemold"
        self.started: dict[str, str] = {}
        config = self.directory / "config.toml"
        homes = 'claude = "/homes/claude"\npi = "/homes/pi"\ncodex = "/homes/codex"\n'
        config.write_text(config.read_text() + homes)
        for path in ("leads/alder", "leads/birch"):
            self.write(path, OWN + PI)
        rung = town.wire.before

        def before(argv: list[str]) -> None:
            if argv[:2] == ["bellhop", "launch"]:
                entry = self.entry(argv[2])
                assert entry.get("command"), f"{argv[2]} was started without a command"
                self.started[argv[2]] = str(entry["harness"])
                town.harness[argv[2]] = str(entry["harness"])
            rung(argv)

        town.wire.before = before
        assert self.sync() == 0

    def write(self, path: str, text: str) -> None:
        (self.directory / "agents" / path / "agent.toml").write_text(text)

    def sync(self) -> int:
        return main(["sync", "--config", str(self.directory / "config.toml")])

    def entry(self, agent: str) -> dict[str, object]:
        path = self.town.installed.home / ".config/bellhop/config.toml"
        found = tomllib.loads(path.read_text())["agents"][agent]
        assert isinstance(found, dict)
        return found


@pytest.fixture
def switch(town: Town, capsys: pytest.CaptureFixture[str]) -> Switch:
    found = Switch(town)
    capsys.readouterr()
    return found


def test_out_moves_the_running_agents_and_leaves_one_without_an_alternative_alone(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    town = switch.town
    assert main([*OUT, "--yes"]) == 0
    printed = capsys.readouterr().out.splitlines()
    assert printed[0].startswith(f"anthropic is out until {SHOWN} (since ")
    assert printed[1:] == [
        "On their alternative while a provider is out: alder, birch",
        "Cannot start while a provider is out: cedar, dusk",
        f"cedar: left out: {ALONE}",
        "alder (old-alde): asked to save and exit",
        "alder: restarted (session new-alde)",
        "birch (old-birc): asked to save and exit",
        "birch: restarted (session new-birc)",
        "2 of 2 agents have a fresh session.",
    ]
    assert switch.started == {"alder": "pi", "birch": "pi"}
    assert town.agents["cedar"][0] == "old-cedar" and "cedar" not in town.wire.history
    [request] = town.events("provider-request")
    assert request["agents"] == ["alder", "birch"] and request["provider"] == "anthropic"


def test_running_it_again_asks_nobody_twice(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([*OUT, "--yes"]) == 0
    since = load(switch.directory).out["anthropic"].since
    capsys.readouterr()
    assert main([*OUT, "--yes"]) == 0
    assert "asked" not in capsys.readouterr().out
    assert switch.town.wire.launched() == ["alder", "birch"]
    assert load(switch.directory).out["anthropic"].since == since


def test_back_starts_who_waited_and_lets_the_moved_ones_finish(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    town = switch.town
    assert main([*OUT, "--yes"]) == 0
    town.down("cedar")
    switch.started.clear()
    capsys.readouterr()
    assert main([*BACK, "--yes"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "anthropic is back.",
        "Back on their own provider: alder, birch, cedar, dusk",
        f"dusk: left out: it {restart.NOT_ALLOWED}; start it yourself",
        "cedar: not running; starting it",
        "cedar: started (session new-ceda)",
        "1 of 1 agents have a fresh session.",
    ]
    assert switch.started == {"cedar": "claude"}
    assert town.agents["alder"][0] == "new-alder"
    assert switch.entry("alder")["harness"] == "claude"
    assert not (switch.directory / NAME).exists()


def test_an_agent_that_did_not_come_back_is_started_by_running_back_again(
    switch: Switch, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    town = switch.town
    monkeypatch.setenv("HOME", str(town.installed.home))
    monkeypatch.delenv("XDG_STATE_HOME")
    assert main([*OUT, "--yes"]) == 0
    town.down("cedar")
    town.installed.marker.write_text("held")
    assert main([*BACK, "--yes"]) == 3
    assert "cedar: not reached: starts are paused" in capsys.readouterr().out
    assert main(["provider", "status", "--config", str(switch.directory / "config.toml")]) == 0
    assert (
        "cedar: its provider is back, but it has not started"
        in capsys.readouterr().out.splitlines()
    )
    assert switch.sync() == 0
    town.installed.marker.unlink()
    assert main([*BACK, "--yes"]) == 0
    assert town.agents["cedar"][0] == "new-cedar"
    assert not (switch.directory / NAME).exists()


def test_a_session_that_does_not_answer_is_reported_and_left_running(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    town = switch.town
    town.stubborn.add("alder")
    town.wire.seen.add("old-alder")
    assert main([*OUT, "--yes"]) == 3
    printed = capsys.readouterr().out
    assert "alder: not restarted: it was asked and still runs after 270 seconds" in printed
    assert "slimemold restart alder --apply --force" in printed
    assert town.agents["alder"][0] == "old-alder" and town.closed == []
    assert switch.started == {"birch": "pi"}
    town.stubborn.clear()
    town.passed += 40 * 60
    assert main([*OUT, "--yes"]) == 0
    assert switch.started == {"birch": "pi", "alder": "pi"}
    assert town.wire.launched() == ["birch", "alder"]


def test_an_agent_whose_alternative_is_out_too_waits_until_one_of_them_is_back(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    town = switch.town
    assert main([*OUT, "--yes"]) == 0
    capsys.readouterr()
    assert main(["provider", "out", "router", "--until", SHOWN, "--yes"]) == 0
    assert (
        "Cannot start while a provider is out: alder, birch, cedar, dusk" in capsys.readouterr().out
    )
    town.down("alder")
    switch.started.clear()
    assert main(["provider", "back", "router", "--yes"]) == 0
    assert switch.started == {"alder": "pi"}
    assert load(switch.directory).waiting.keys() == {"cedar", "dusk"}


@pytest.mark.parametrize("stage", ["exited", "asked"])
def test_an_interrupted_switch_is_finished_by_running_it_again(
    switch: Switch, stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    town = switch.town
    with monkeypatch.context() as patch:

        def stop(*args: object, **kwargs: object) -> None:
            raise KeyboardInterrupt

        method = "settle" if stage == "exited" else "exits"
        patch.setattr(restart.Group, method, stop)
        assert main([*OUT, "--yes"]) == 130
    assert switch.started == {}
    assert load(switch.directory).moved == {"alder": "router", "birch": "router"}
    assert main([*OUT, "--yes"]) == 0
    assert switch.started == {"alder": "pi", "birch": "pi"}
    assert len(town.wire.history["alder"]) == 1


def test_the_session_that_gives_the_command_is_not_asked_to_exit(
    switch: Switch, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    town = switch.town
    town.installed.table[os.getpid()] = Process(town.agents["alder"][1], BEGAN, "python")
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: False, fileno=lambda: 0))
    assert main([*OUT, "--yes"]) == 0
    assert "alder: left out: its session gave this command" in capsys.readouterr().out
    assert town.agents["alder"][0] == "old-alder"
    assert switch.started == {"birch": "pi"}
    assert load(switch.directory).out["anthropic"].by == "alder"
    [request] = town.events("provider-request")
    asked_by = request["asked_by"]
    assert isinstance(asked_by, dict) and asked_by["agent"] == "alder"


def test_an_agent_the_clock_may_not_message_is_named_and_not_asked(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    town = switch.town
    switch.write("leads/dusk", OWN + PI)
    town.up("dusk", "old-dusk")
    assert switch.sync() == 0
    assert main([*OUT, "--yes"]) == 0
    assert f"dusk: left out: it {restart.NOT_ALLOWED}; it changes" in capsys.readouterr().out
    assert switch.entry("dusk")["harness"] == "pi"
    assert town.agents["dusk"][0] == "old-dusk" and "dusk" not in town.wire.history


def test_while_starts_are_paused_the_provider_is_recorded_and_nobody_is_asked(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    town = switch.town
    town.installed.marker.write_text("held")
    assert main([*OUT, "--yes"]) == 3
    assert "alder: not reached: starts are paused" in capsys.readouterr().out
    assert load(switch.directory).moved.keys() == {"alder", "birch"}
    assert town.wire.history == {}
    town.installed.marker.unlink()
    assert main([*OUT, "--yes"]) == 0
    assert switch.started == {"alder": "pi", "birch": "pi"}


def test_a_restart_under_way_is_joined_without_a_second_notice(
    switch: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    town = switch.town
    with monkeypatch.context() as patch:
        patch.setattr(
            restart.Group, "exits", lambda *args: (_ for _ in ()).throw(KeyboardInterrupt)
        )
        assert main(["restart", "alder", "--apply"]) == 130
    assert main([*OUT, "--yes"]) == 0
    assert switch.started == {"alder": "pi", "birch": "pi"}
    assert len(town.wire.history["alder"]) == 1


@pytest.mark.parametrize("command", [OUT, BACK])
def test_changed_definitions_are_refused_before_anybody_is_touched(
    switch: Switch, capsys: pytest.CaptureFixture[str], command: tuple[str, ...]
) -> None:
    switch.write("stewards/cedar", OWN + PI)
    before = switch.entry("alder")
    assert main([*command]) == 0
    assert "--yes would be refused now: the agent definitions" in capsys.readouterr().out
    assert main([*command, "--yes"]) == 2
    assert "run it first" in capsys.readouterr().err
    assert switch.entry("alder") == before
    assert switch.town.wire.history == {} and not (switch.directory / NAME).exists()


def test_the_previews_name_who_would_be_asked_started_or_left_alone(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    town = switch.town
    town.down("birch")
    assert main([*OUT]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"With anthropic out until {SHOWN}:",
        "Would be asked to save and exit now, and started again:",
        "  alder (running on claude): claude m high -> pi router/m low",
        "Would change at their next start:",
        "  birch (not running): claude m high -> pi router/m low",
        "Could not start until a provider is back:",
        "  cedar (running on claude): has no alternative; its session is left alone",
        "  dusk (not running): has no alternative",
        "This is a preview; nothing was done. Add --yes to do it.",
    ]
    assert town.wire.history == {} and not (switch.directory / NAME).exists()
    assert main([*OUT, "--yes"]) == 0
    town.down("cedar")
    capsys.readouterr()
    assert main([*BACK, "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert (found["apply"], found["already_out_until"]) == (False, UNTIL)
    assert found["starts"] == ["cedar"]
    assert [row["agent"] for row in found["left_alone"]] == ["dusk"]
    assert [row["agent"] for row in found["changes"]] == ["alder", "birch", "cedar", "dusk"]
    assert load(switch.directory).out.keys() == {"anthropic"}


def test_json_keeps_progress_off_stdout(switch: Switch, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([*OUT, "--yes", "--json"]) == 0
    printed = capsys.readouterr()
    found = json.loads(printed.out)
    assert found["moved"] == {"alder": "router", "birch": "router"}
    assert {row["agent"]: row["result"] for row in found["agents"]} == {
        "cedar": "left out",
        "alder": "restarted",
        "birch": "restarted",
    }
    assert (found["apply"], found["until"], found["finished"]) == (True, UNTIL, True)
    assert "alder (old-alde): asked to save and exit" in printed.err


def test_a_bellhop_config_of_another_instance_is_refused_before_anything_is_recorded(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = switch.directory / "config.toml"
    config.write_text(config.read_text().replace("../bellhop/config.toml", "other/bellhop.toml"))
    assert switch.sync() == 0
    assert main([*OUT, "--yes"]) == 2
    assert "bellhop_config does not match" in capsys.readouterr().err
    assert not (switch.directory / NAME).exists()


@pytest.mark.parametrize("readable", [True, False])
def test_a_forced_restart_spares_an_agent_whose_provider_goes_out_meanwhile(
    switch: Switch, capsys: pytest.CaptureFixture[str], readable: bool
) -> None:
    town = switch.town
    town.stubborn.add("cedar")
    town.wire.seen.add("old-cedar")

    def goes_out() -> None:
        if town.passed > 200 and not (switch.directory / NAME).exists():
            source = provider_out.Source(
                switch.directory / "config.toml",
                lambda: datetime.now().timestamp(),
                town.installed.home,
            )
            provider_out.take_out(source, "anthropic", UNTIL, "alder")
            if not readable:
                (switch.directory / NAME).write_text("{")

    town.sleeping = goes_out
    assert main(["restart", "cedar", "--apply", "--force"]) == 3
    assert "cedar: not restarted: it still runs and was left alone" in capsys.readouterr().out
    assert town.closed == [] and town.agents["cedar"][0] == "old-cedar"
