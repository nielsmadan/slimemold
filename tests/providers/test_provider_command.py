import json
import os
import sqlite3
import sys
import time
import tomllib
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest

from fixtures.provider_fixture import SHOWN, UNTIL, strengths
from fleet_cycle.test_restart import Town, this_minute, town
from sessions.test_terminal import BEGAN
from slimemold.cli import main
from slimemold.fleet_cycle import cycle_force, restart
from slimemold.fleet_cycle.cycle_record import Asked
from slimemold.providers import provider_out, provider_plan, provider_started, provider_switch
from slimemold.providers.provider_record import NAME, load, save
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.tick import Work

__all__ = ["this_minute", "town"]

OWN = 'harness = "claude"\nmodel = "big"\neffort = "high"\n'
OUT = ("provider", "out", "anthropic", "--until", SHOWN)
FORCE = ("--force", "--no-session")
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
            self.write(path, OWN)
        strengths(self.directory / "agents", strong="anthropic big high, router router/m low")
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


def sessions_began_since(switch: Switch, monkeypatch: pytest.MonkeyPatch) -> None:
    history = provider_started.load(switch.directory)
    aged = {name: [(at - 3600, on) for at, on in found] for name, found in history.items()}
    provider_started.save(switch.directory, aged)
    began = time.time() - 1800
    for module in (provider_plan, provider_switch):
        monkeypatch.setattr(module, "started", lambda text: began)


@pytest.fixture
def switch(
    town: Town, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Switch:
    # The sessions of the test town all begin at one moment that lies ahead of the clock.
    monkeypatch.setattr(provider_plan, "started", lambda text: None)
    monkeypatch.setattr(provider_switch, "started", lambda text: None)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    found = Switch(town)
    capsys.readouterr()
    return found


def test_out_moves_the_running_agents_and_leaves_one_without_a_row_alone(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    town = switch.town
    assert main([*OUT, "--yes"]) == 0
    printed = capsys.readouterr().out.splitlines()
    assert printed[0].startswith(f"anthropic is out until {SHOWN} (since ")
    assert printed[1:] == [
        "On another provider while their own is out: alder (router), birch (router)",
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


def test_an_agent_with_every_provider_out_waits_until_one_of_them_is_back(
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
    switch.write("leads/dusk", OWN)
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
    switch.write("stewards/cedar", OWN)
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
        "  alder (running on claude): claude big high -> pi router/m low",
        "Would change at their next start:",
        "  birch (not running): claude big high -> pi router/m low",
        "Could not start until a provider is back:",
        "  cedar (running on claude): has no row in strengths.toml; its session is left alone",
        "  dusk (not running): has no row in strengths.toml",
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


@pytest.fixture
def three(switch: Switch, capsys: pytest.CaptureFixture[str]) -> Switch:
    strengths(
        switch.directory / "agents",
        strong="anthropic big high, openai gpt high, router router/m low",
    )
    assert switch.sync() == 0
    assert main([*OUT, "--yes"]) == 0
    assert switch.started == {"alder": "codex", "birch": "pi"}
    switch.started.clear()
    capsys.readouterr()
    return switch


def test_only_agents_whose_present_provider_goes_out_are_asked(
    three: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["provider", "out", "openai", "--until", SHOWN, "--yes"]) == 0
    assert three.started == {"alder": "pi"}
    assert "birch (" not in capsys.readouterr().out.split("alder (router), birch (router)")[1]
    three.started.clear()
    assert main(["provider", "back", "openai", "--yes"]) == 0
    assert three.started == {}
    assert sorted(load(three.directory).moved.values()) == ["openai", "router"]


def test_an_agent_back_home_is_asked_when_the_provider_it_still_runs_on_goes_out(
    three: Switch,
) -> None:
    assert main([*BACK, "--yes"]) == 0
    assert three.started == {}
    assert main(["provider", "out", "openai", "--until", SHOWN, "--yes"]) == 0
    assert three.started == {"alder": "claude"}
    assert load(three.directory).moved == {}


def test_back_asks_a_session_that_had_no_open_provider_until_now(
    three: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions_began_since(three, monkeypatch)
    for provider in ("router", "openai"):
        three.town.stubborn.add("birch")
        three.town.wire.seen.add("new-birch")
        assert main(["provider", "out", provider, "--until", SHOWN, "--yes"]) in (0, 3)
        three.town.passed += 40 * 60
    three.town.stubborn.clear()
    three.started.clear()
    assert load(three.directory).waiting.keys() == {"alder", "birch", "cedar", "dusk"}
    assert main(["provider", "back", "openai", "--yes"]) == 0
    assert three.started["birch"] == "codex"


def test_a_session_left_on_a_provider_is_asked_once_its_agent_has_a_place_again(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    router_out = ["provider", "out", "router", "--until", SHOWN, "--yes"]
    assert main(router_out) == 0
    assert main([*OUT, "--yes"]) == 0
    assert f"alder: left out: {ALONE}" in capsys.readouterr().out
    assert switch.started == {}
    assert main(["provider", "back", "router", "--yes"]) == 0
    assert switch.started == {"alder": "pi", "birch": "pi"}


def test_an_agent_that_came_up_just_before_the_entries_were_written_is_asked(
    switch: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    town = switch.town
    town.down("birch")
    real = provider_out.take_out

    def late(source: provider_out.Source, *args: object) -> provider_out.Synced:
        town.up("birch", "late-birch")
        return real(source, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(provider_out, "take_out", late)
    assert main([*OUT, "--yes"]) == 0
    assert switch.started == {"alder": "pi", "birch": "pi"}


def test_an_agent_still_starting_on_the_provider_is_named_and_the_run_unfinished(
    switch: Switch, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    town = switch.town
    town.down("birch")
    write = town.write

    def starting() -> None:
        write()
        db = town.installed.home / ".local/state/bellhop/bellhop.sqlite"
        with closing(sqlite3.connect(db)) as store, store:
            store.execute(
                "INSERT INTO bindings (agent, harness, state) VALUES ('birch', 'claude', 'starting')"
            )

    with monkeypatch.context() as patch:
        patch.setattr(town, "write", starting)
        starting()
        assert main([*OUT, "--yes"]) == 3
    assert "birch: not reached: it was just starting on a provider" in capsys.readouterr().out
    assert switch.started == {"alder": "pi"}


def test_out_also_starts_who_waited_for_a_provider_whose_time_is_over(
    switch: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main([*OUT, "--yes"]) == 0
    sessions_began_since(switch, monkeypatch)
    switch.town.down("cedar")
    switch.started.clear()
    record = load(switch.directory)
    over = replace(record.out["anthropic"], since=1000, until=2000)
    save(switch.directory, replace(record, out={"anthropic": over}))
    assert main(["provider", "out", "router", "--until", SHOWN, "--yes"]) == 0
    assert switch.started == {"cedar": "claude", "alder": "claude", "birch": "claude"}
    assert load(switch.directory).returned == ()


def test_a_session_that_may_be_on_either_provider_is_named_and_not_asked(
    switch: Switch, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    town = switch.town
    switch.write("leads/alder", 'harness = "pi"\nmodel = "router/m"\neffort = "low"\n')
    strengths(switch.directory / "agents", strong="router router/m low, second second/m low")
    town.harness["alder"] = "pi"
    town.write()
    monkeypatch.setattr(provider_plan, "started", lambda text: 1000.0)
    assert switch.sync() == 0
    capsys.readouterr()
    assert main(["provider", "out", "router", "--until", SHOWN, "--yes"]) == 0
    printed = capsys.readouterr().out
    assert "alder: left out: its session may run on a provider that is out" in printed
    assert "run: slimemold restart alder --apply" in printed
    assert switch.started == {} and "alder" not in town.wire.history
    assert load(switch.directory).moved == {"alder": "second"}


@pytest.mark.parametrize("command", [("out", "router", "--until", SHOWN), ("back", "router")])
def test_an_agent_left_down_by_an_interrupted_restart_is_started_as_well(
    switch: Switch, monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...]
) -> None:
    def stop(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(restart.Group, "settle", stop)
        assert main(["restart", "alder", "--apply"]) == 130
    assert "alder" not in switch.town.agents and switch.started == {}
    assert main(["provider", *command, "--yes"]) == 0
    assert switch.started == {"alder": "claude"}


def test_with_force_out_ends_a_session_that_does_not_answer_and_starts_its_agent(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    town = switch.town
    town.stubborn |= {"alder", "cedar"}
    town.wire.seen |= {"old-alder", "old-cedar"}
    assert main([*OUT, "--yes", *FORCE]) == 0
    assert town.closed == ["alder"] and town.passed >= 270
    assert switch.started == {"alder": "pi", "birch": "pi"}
    assert town.agents["cedar"][0] == "old-cedar"
    assert (
        "alder: restarted (session new-alde), its old session was ended by force"
        in capsys.readouterr().out
    )
    [request] = town.events("provider-request")
    [forced] = town.events("cycle-forced")
    assert request["ending"] == "force"
    assert (forced["agent"], forced["rung"], forced["during"]) == ("alder", "confirmed", "restart")


def test_with_force_back_ends_a_session_that_does_not_answer(switch: Switch) -> None:
    town = switch.town
    assert main(["provider", "out", "router", "--until", SHOWN, "--yes"]) == 0
    assert main([*OUT, "--yes", *FORCE]) == 0
    assert town.closed == []
    town.stubborn.add("alder")
    town.wire.seen.add("old-alder")
    assert main(["provider", "back", "router", "--yes", *FORCE]) == 0
    assert town.closed == ["alder"] and switch.started == {"alder": "pi", "birch": "pi"}


def test_force_leaves_a_session_that_may_not_have_seen_its_notice_and_names_the_next_step(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    switch.town.stubborn.add("alder")
    assert main([*OUT, "--yes", *FORCE]) == 3
    assert switch.town.closed == []
    printed = capsys.readouterr().out
    assert "run: slimemold restart alder --apply --force-unseen" in printed


def test_a_preview_with_force_names_the_sessions_it_could_end_and_ends_nobody(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    switch.town.stubborn.add("alder")
    switch.town.wire.seen.add("old-alder")
    switch.town.down("birch")
    assert main([*OUT, *FORCE, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["could_end"] == ["alder"]
    assert main([*OUT, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["could_end"] == []
    assert main([*OUT, *FORCE]) == 0
    printed = capsys.readouterr().out.splitlines()
    [head] = [number for number, line in enumerate(printed) if line.startswith("With --force")]
    assert "cannot be undone" in printed[head]
    assert printed[head + 1].startswith("  alder ") and not printed[head + 2].startswith("  ")
    assert switch.town.closed == [] and switch.town.wire.launched() == []
    assert not (switch.directory / NAME).exists()


def test_a_preview_does_not_say_that_an_agent_it_only_starts_could_be_ended(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    switch.town.down("cedar")
    assert main([*OUT, "--yes"]) == 0
    capsys.readouterr()
    assert main([*BACK, *FORCE, "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert "cedar" in found["starts"] and found["could_end"] == []


def once(town: Town, tool: str, act: Callable[[str], None]) -> None:
    before, done = town.wire.before, [False]

    def hooked(argv: list[str]) -> None:
        before(argv)
        if argv[:2] == ["bellhop", tool] and not done[0]:
            done[0] = True
            act(argv[2])

    town.wire.before = hooked


@pytest.mark.parametrize("ending", [(), FORCE])
def test_a_session_that_came_up_meanwhile_on_an_open_provider_is_not_asked(
    switch: Switch, capsys: pytest.CaptureFixture[str], ending: tuple[str, ...]
) -> None:
    town = switch.town

    def swap(agent: str) -> None:
        other = {"alder": "birch", "birch": "alder"}[agent]
        town.down(other)
        town.harness[other] = "pi"
        town.stubborn.add(other)
        town.wire.seen.add("came-up")
        town.up(other, "came-up")

    once(town, "launch", swap)
    assert main([*OUT, "--yes", *ending]) == 0
    assert town.closed == [] and len(switch.started) == 1
    assert "already restarted: another session of it came up" in capsys.readouterr().out
    assert "came-up" in {session for session, *_ in town.agents.values()}


@pytest.mark.parametrize("ending", [(), FORCE])
def test_an_agent_to_be_started_that_came_up_by_itself_is_not_asked(
    switch: Switch, capsys: pytest.CaptureFixture[str], ending: tuple[str, ...]
) -> None:
    town = switch.town
    strengths(switch.directory / "agents", none="router router/z low, second second/z low")
    assert switch.sync() == 0
    for agent in ("alder", "birch", "cedar"):
        town.down(agent)
    assert main([*OUT, "--yes"]) == 0

    def others_up(launched: str) -> None:
        for agent in {"alder", "birch", "cedar"} - {launched} - town.agents.keys():
            town.stubborn.add(agent)
            town.wire.seen.add(f"up-{agent}")
            town.up(agent, f"up-{agent}")

    once(town, "launch", others_up)
    capsys.readouterr()
    assert main([*BACK, "--yes", *ending]) == 0
    assert town.closed == []
    assert capsys.readouterr().out.count(": started: another session of it came up") == 2
    assert not (switch.directory / NAME).exists()


def test_force_is_refused_when_no_calling_session_is_found_unless_nobody_is_to_be_spared(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    town = switch.town
    town.stubborn.add("alder")
    town.wire.seen.add("old-alder")
    assert main([*OUT, "--yes", "--force"]) == 2
    refused = capsys.readouterr().err
    assert "without detaching it" in refused and "--no-session" not in refused
    assert not (switch.directory / NAME).exists() and town.closed == []
    assert main([*OUT, "--force"]) == 0
    assert "--yes would be refused now: no agent's session was found" in capsys.readouterr().out
    assert main([*OUT, "--yes", *FORCE]) == 0
    assert town.closed == ["alder"]


def test_force_spares_the_session_that_calls_whatever_else_is_said(switch: Switch) -> None:
    town = switch.town
    town.stubborn |= {"alder", "birch"}
    town.wire.seen |= {"old-alder", "old-birch"}
    town.installed.table[os.getpid()] = Process(town.agents["birch"][1], BEGAN, "python")
    assert main([*OUT, "--yes", *FORCE]) == 0
    assert town.closed == ["alder"]


PI = 'harness = "pi"\nmodel = "{}/m"\neffort = "low"\n'


@pytest.mark.parametrize(
    ("changes", "asked"),
    [
        ([[1000, None], [1010, "router"]], True),
        ([[1000, None], [1010, "router"], [6000, None], [6010, "second"]], True),
        ([[1000, None], [1010, "second"], [6000, None], [6010, "router"]], False),
        ([[1000, None], [4995, "router"]], False),
        ([[6000, None], [6010, "router"]], False),
        ([], False),
    ],
)
def test_a_pi_session_is_asked_only_if_it_was_started_on_the_provider_and_never_ended(
    switch: Switch,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changes: list[object],
    asked: bool,
) -> None:
    town = switch.town
    strengths(switch.directory / "agents", strong="anthropic big high, router router/m low")
    switch.write("leads/alder", PI.format("router"))
    assert switch.sync() == 0
    town.harness["alder"] = "pi"
    town.write()
    for module in (provider_plan, provider_switch):
        monkeypatch.setattr(module, "started", lambda text: 5000.0)
    (switch.directory / provider_started.NAME).write_text(json.dumps({"alder": changes}))
    (switch.directory / provider_started.NAME).chmod(0o600)
    town.stubborn.add("alder")
    town.wire.seen.add("old-alder")
    command = ["provider", "out", "router", "--until", SHOWN, *FORCE]
    capsys.readouterr()
    assert main(command) == 0
    assert ("Asked, but not ended even with --force" in capsys.readouterr().out) == asked
    assert main([*command, "--yes"]) == (3 if asked else 0)
    assert town.closed == []
    assert ("alder" in town.wire.history) == asked
    assert ("since pi serves several providers" in capsys.readouterr().out) == asked


def test_a_late_session_on_the_provider_that_is_out_is_asked_but_never_ended(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    town = switch.town
    swapped = []

    def swap(agent: str) -> None:
        other = {"alder": "birch", "birch": "alder"}[agent]
        swapped.append(other)
        town.down(other)
        town.stubborn.add(other)
        town.wire.seen.add("came-up")
        town.up(other, "came-up")

    once(town, "launch", swap)
    assert main([*OUT, "--yes", *FORCE]) == 3
    assert town.closed == []
    assert f"{swapped[0]} (came-up): asked to save and exit" in capsys.readouterr().out


def test_nobody_is_asked_once_the_time_of_the_provider_is_over(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    def an_hour_passes(agent: str) -> None:
        switch.town.passed += 3600

    once(switch.town, "launch", an_hour_passes)
    until = datetime.fromtimestamp(time.time() + 1800).strftime("%Y-%m-%d %H:%M")
    assert main(["provider", "out", "anthropic", "--until", until, "--yes"]) == 0
    [first] = switch.started
    [other] = {"alder", "birch"} - {first}
    assert switch.town.wire.history.keys() == {first}
    assert f"{other}: left out: the time of its provider was over" in capsys.readouterr().out


@pytest.mark.parametrize("ends", [200, 300])
def test_nobody_is_ended_once_the_time_of_the_provider_is_over(
    switch: Switch, capsys: pytest.CaptureFixture[str], ends: int
) -> None:
    town = switch.town
    town.stubborn.add("alder")
    town.wire.seen.add("old-alder")
    minute = time.time() // 60 * 60 + 120
    town.passed = minute - ends - time.time()
    until = datetime.fromtimestamp(minute).strftime("%Y-%m-%d %H:%M")
    begun = town.passed
    assert main(["provider", "out", "anthropic", "--until", until, "--yes", *FORCE]) == (
        3 if ends < 270 else 0
    )
    assert town.passed - begun >= 270
    assert town.closed == ([] if ends < 270 else ["alder"])
    assert ("since the time of its provider is over" in capsys.readouterr().out) == (ends < 270)


def test_the_time_is_looked_at_again_right_before_the_end(
    switch: Switch, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    town = switch.town
    town.stubborn.add("alder")
    town.wire.seen.add("old-alder")
    established = cycle_force.established

    def slow(item: Asked, edges: cycle_force.Edges) -> object:
        found = established(item, edges)
        town.passed += 3600
        return found

    monkeypatch.setattr(cycle_force, "established", slow)
    until = datetime.fromtimestamp(time.time() + 1800).strftime("%Y-%m-%d %H:%M")
    assert main(["provider", "out", "anthropic", "--until", until, "--yes", *FORCE]) == 3
    assert town.closed == []
    assert "it still runs: the time of its provider is over" in capsys.readouterr().out


def test_a_session_is_accounted_for_when_the_time_ends_while_others_are_left_alone(
    switch: Switch, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    town = switch.town
    town.stubborn.add("alder")
    town.wire.seen.add("old-alder")
    leave_all = restart.Group.leave_all

    def slow(group: restart.Group, staying: Sequence[Work]) -> None:
        leave_all(group, staying)
        town.passed += 3600

    monkeypatch.setattr(restart.Group, "leave_all", slow)
    until = datetime.fromtimestamp(time.time() + 1800).strftime("%Y-%m-%d %H:%M")
    assert main(["provider", "out", "anthropic", "--until", until, "--yes", *FORCE]) == 3
    assert town.closed == []
    assert "alder: not restarted" in capsys.readouterr().out
