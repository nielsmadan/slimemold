import json
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from fixtures.cycle_wire import answer
from fixtures.provider_fixture import SHOWN, UNTIL, outages, strengths
from fleet_cycle.test_restart import Town, this_minute, town
from providers.test_provider_command import BACK, OUT, OWN, Switch, switch
from slimemold.cli import main
from slimemold.commands import clock_jobs as _cmd_clock_jobs
from slimemold.commands import common as _cmd_common
from slimemold.config.sync import Rendering, load_settings
from slimemold.diagnostics import alerts
from slimemold.providers import provider_record, provider_return, provider_started
from slimemold.providers.provider_plan import outage_object, outage_summary
from slimemold.providers.provider_record import NAME, Record, load, save
from slimemold.providers.provider_return import Side, Sides, after_return
from slimemold.runtime.layout import load_agents
from slimemold.scheduler.clock_io import DeferredStart, ServiceError, Services

__all__ = ["switch", "this_minute", "town"]

TICK = ["tick", "--as-clock", "--apply"]
SIDES = provider_return.NAME


def time_is_over(switch: Switch, *providers: str) -> None:
    record = load(switch.directory)
    out = {
        name: replace(outage, since=1000, until=2000) if name in providers else outage
        for name, outage in record.out.items()
    }
    save(switch.directory, replace(record, out=out))


def scheduled(switch: Switch) -> None:
    switch.town.schedule().unlink()
    assert switch.sync() == 0


@pytest.fixture
def away(switch: Switch, capsys: pytest.CaptureFixture[str]) -> Switch:
    scheduled(switch)
    assert main([*OUT, "--yes"]) == 0
    switch.started.clear()
    capsys.readouterr()
    return switch


def waiting_messages(monkeypatch: pytest.MonkeyPatch, town: Town, messages: int | None) -> None:
    inventory = town.wire.inventory

    def counted(argv: list[str]) -> "subprocess.CompletedProcess[str]":
        found = json.loads(inventory(argv).stdout)
        for row in found.get("agents", ()) if messages is not None else ():
            row["waiting"] = messages
        return answer(argv, found)

    monkeypatch.setattr(town.wire, "inventory", counted)


def events(town: Town) -> list[tuple[object, object]]:
    return [(e["status"], e.get("target")) for e in town.events("provider-return")]


def test_the_first_tick_after_the_time_puts_everybody_back_and_interrupts_nobody(
    away: Switch,
) -> None:
    town = away.town
    asked = {agent: len(sent) for agent, sent in town.wire.history.items()}
    assert main(TICK) == 0
    assert events(town) == [] and away.entry("alder")["harness"] == "pi"
    time_is_over(away, "anthropic")
    assert main(TICK) == 0
    [event] = town.events("provider-return")
    assert (event["status"], event["providers"]) == ("back", ["anthropic"])
    assert event["agents"] == ["alder", "birch", "cedar", "dusk"]
    assert away.entry("alder")["harness"] == "claude" and "command" in away.entry("dusk")
    assert town.agents["alder"][0] == "new-alder"
    assert {agent: len(sent) for agent, sent in town.wire.history.items()} == asked
    assert not (away.directory / NAME).exists()
    assert main(TICK) == 0
    assert len(events(town)) == 1


def test_a_changed_definition_keeps_nobody_and_is_not_put_into_effect(away: Switch) -> None:
    away.write("leads/alder", OWN.replace('"big"', '"newer"'))
    away.write("leads/birch", "not a definition")
    time_is_over(away, "anthropic")
    assert main(TICK) == 0
    command = away.entry("alder")["command"]
    assert isinstance(command, list) and "big" in command and "newer" not in command
    assert away.entry("birch")["harness"] == "claude"


def test_only_the_agents_whose_provider_is_back_return(away: Switch) -> None:
    assert main(["provider", "out", "router", "--until", OUT[-1], "--yes"]) == 0
    assert load(away.directory).waiting.keys() == {"alder", "birch", "cedar", "dusk"}
    time_is_over(away, "router")
    assert main(TICK) == 0
    assert load(away.directory).moved == {"alder": "router", "birch": "router"}
    assert load(away.directory).waiting.keys() == {"cedar", "dusk"}
    assert away.entry("alder")["harness"] == "pi" and "command" not in away.entry("cedar")


@pytest.mark.parametrize(("messages", "starts"), [(3, True), (None, True), (0, False)])
def test_an_agent_the_schedule_never_starts_is_started_when_messages_wait(
    away: Switch, monkeypatch: pytest.MonkeyPatch, messages: int | None, starts: bool
) -> None:
    town = away.town
    town.down("cedar")
    waiting_messages(monkeypatch, town, messages)
    time_is_over(away, "anthropic")
    assert main(TICK) == 0
    assert away.started == ({"cedar": "claude"} if starts else {})
    assert [target for status, target in events(town) if status == "starting"] == (
        ["cedar"] if starts else []
    )
    assert main(TICK) == 0
    assert town.wire.launched().count("cedar") == int(starts)
    assert not (away.directory / NAME).exists()


@pytest.mark.parametrize(("messages", "starts"), [(3, True), (None, False), (0, False)])
def test_an_agent_with_a_time_in_the_schedule_starts_before_it_only_for_messages(
    switch: Switch, monkeypatch: pytest.MonkeyPatch, messages: int | None, starts: bool
) -> None:
    later = datetime.now() + timedelta(hours=2)
    switch.write("stewards/cedar", f'{OWN.replace("big", "m")}restart = "{later:%H:%M}"\n')
    scheduled(switch)
    assert main([*OUT, "--yes"]) == 0
    switch.town.down("cedar")
    switch.started.clear()
    waiting_messages(monkeypatch, switch.town, messages)
    time_is_over(switch, "anthropic")
    assert main(TICK) == 0
    assert switch.started == ({"cedar": "claude"} if starts else {})
    assert "command" in switch.entry("cedar")


def test_an_agent_that_could_not_be_started_stays_on_record_and_fails_the_run(
    away: Switch,
) -> None:
    town = away.town
    town.down("cedar")
    town.wire.starting["cedar"] = "refused"
    time_is_over(away, "anthropic")
    assert main(TICK) == 1
    assert ("error", "cedar") in events(town)
    assert load(away.directory).returned == ("cedar",)


def test_a_command_at_work_is_left_to_finish_and_the_start_follows(
    away: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    away.town.down("cedar")
    time_is_over(away, "anthropic")
    with monkeypatch.context() as patch:
        patch.setattr(provider_return, "LOCK_SECONDS", 0)
        with provider_record.lock(away.directory):
            assert main(TICK) == 0
    assert events(away.town) == [("busy", None)]
    assert load(away.directory).waiting.keys() == {"cedar", "dusk"}
    assert main(TICK) == 0
    assert away.started == {"cedar": "claude"}


@pytest.mark.parametrize("contents", [None, "{", '{"version": 1, "agents": [{"agent": "alder"}]}'])
def test_without_what_the_last_sync_rendered_everybody_stays_and_the_run_says_what_helps(
    away: Switch, contents: str | None
) -> None:
    if contents is None:
        (away.directory / SIDES).unlink()
    else:
        (away.directory / SIDES).write_text(contents)
    time_is_over(away, "anthropic")
    before = away.entry("alder")
    assert main(TICK) == 1
    [event] = away.town.events("provider-return")
    assert event["status"] == "error" and "run `slimemold sync`" in str(event["error"])
    assert away.entry("alder") == before
    assert away.sync() == 0
    assert main(TICK) == 0
    assert away.entry("alder")["harness"] == "claude"


def test_a_return_cut_short_is_finished_by_the_next_tick(
    away: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    time_is_over(away, "anthropic")

    def full(directory: Path, record: Record) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(provider_return, "save", full)
        assert main(TICK) == 1
    assert load(away.directory).waiting.keys() == {"cedar", "dusk"}
    assert main(TICK) == 0
    assert not (away.directory / NAME).exists()


def test_a_paused_clock_puts_nobody_back(away: Switch) -> None:
    time_is_over(away, "anthropic")
    away.town.installed.marker.write_text("held")
    assert main(TICK) == 0
    assert away.entry("alder")["harness"] == "pi"
    away.town.installed.marker.unlink()
    assert main(TICK) == 0
    assert away.entry("alder")["harness"] == "claude"


def test_a_preview_of_the_tick_puts_nobody_back(away: Switch) -> None:
    time_is_over(away, "anthropic")
    assert main(["tick", "--as-clock"]) == 0
    assert away.entry("alder")["harness"] == "pi"


def test_the_digest_names_the_provider_its_time_and_its_agents(away: Switch) -> None:
    record = load(away.directory)
    until = datetime.fromtimestamp(UNTIL).strftime("%Y-%m-%d %H:%M")
    assert outage_summary(record, 3000) == (
        f"anthropic is out until {until}. Agents on another provider: alder (router), birch (router); "
        "waiting: cedar, dusk."
    )
    assert outage_summary(record, UNTIL) is None


def test_work_shows_what_is_out(away: Switch) -> None:
    since = load(away.directory).out["anthropic"].since
    by = load(away.directory).out["anthropic"].by
    assert outage_object(away.directory, 3000) == {
        "status": "ok",
        "out": [{"provider": "anthropic", "until": UNTIL, "since": since, "by": by}],
        "moved": {"alder": "router", "birch": "router"},
        "waiting": ["cedar", "dusk"],
    }
    (away.directory / NAME).write_text("{")
    assert outage_object(away.directory, 3000)["status"] == "unreadable"


def test_a_provider_that_returns_by_itself_gets_half_of_those_still_away(
    switch: Switch, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = "anthropic big high, openai gpt high, router router/m low"
    strengths(switch.directory / "agents", strong=rows)
    switch.write("stewards/cedar", 'harness = "codex"\nmodel = "gpt"\neffort = "high"\n')
    scheduled(switch)
    for provider in ("anthropic", "openai"):
        assert main(["provider", "out", provider, "--until", SHOWN, "--yes"]) == 0
    assert load(switch.directory).moved == dict.fromkeys(("alder", "birch", "cedar"), "router")
    (switch.directory / "agents/strengths.toml").write_text("not a table")
    time_is_over(switch, "openai")
    assert main(TICK) == 0
    assert sorted(load(switch.directory).moved.values()) == ["openai", "router"]
    assert "cedar" not in load(switch.directory).moved
    assert switch.entry("cedar")["harness"] == "codex"
    time_is_over(switch, "anthropic")
    assert main(TICK) == 0
    assert not (switch.directory / NAME).exists()
    assert switch.entry("alder")["harness"] == "claude"


@pytest.mark.parametrize("readable", [True, False])
def test_the_daily_digest_opens_with_the_outage(
    away: Switch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, readable: bool
) -> None:
    (away.directory / "digest.toml").write_text('room = "daily"\nat = "00:00"\n')
    if not readable:
        (away.directory / NAME).write_text("{")
    sent: list[str] = []

    def deliver(room: str, alert: alerts.Alert, *args: object, **kwargs: object) -> None:
        sent.append(alert.text)

    monkeypatch.setattr(_cmd_common, "send", deliver)
    home = away.town.installed.home
    paths = _cmd_common.ClockPaths(home, home / ".config", away.town.state, {})
    _cmd_clock_jobs.send_digest(paths, datetime(2026, 12, 26, 9))
    [text] = sent
    assert text.split("\n\n")[1].startswith(
        "anthropic is out until" if readable else "provider-out.json is unreadable"
    )


def side_file(agent: str) -> Sides:
    providers = ("anthropic", "openai", "router", "second")
    return Sides(agent, "strong", tuple(Side(name, name) for name in providers), "held", True)


def test_on_return_an_agent_keeps_its_place_and_who_was_still_to_start_stays_on_record() -> None:
    out = {**outages("anthropic"), **outages("second", until=2000)}
    before = Record(out, {"alder": "router", "birch": "openai"}, {}, ("birch",))
    fleet = [side_file("alder"), side_file("birch")]
    after, entries = after_return(before, fleet, 3000, lambda names: {})
    assert (after.moved, after.returned) == (before.moved, ("birch",))
    assert entries == ["router", "openai"]


def test_a_time_that_is_put_off_at_the_last_moment_is_respected(
    away: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = load(away.directory)
    time_is_over(away, "anthropic")
    real = provider_record.lock

    @contextmanager
    def later(directory: Path, wait: float | None = None) -> Iterator[None]:
        with real(directory, wait):
            save(directory, before)
            yield

    monkeypatch.setattr(provider_return, "lock", later)
    assert main(TICK) == 0
    assert events(away.town) == [] and load(away.directory) == before


def test_an_agent_is_started_when_bellhop_cannot_be_asked_for_its_messages(
    away: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    def silent(services: Services, names: object) -> dict[str, int]:
        raise ServiceError("no answer")

    monkeypatch.setattr(Services, "messages_waiting", silent)
    away.town.down("cedar")
    time_is_over(away, "anthropic")
    assert main(TICK) == 0
    assert away.started == {"cedar": "claude"}


@pytest.mark.parametrize("command", ["sync", "back", "out"])
def test_a_command_cut_short_before_it_wrote_the_entries_is_finished_by_the_next_tick(
    switch: Switch, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    scheduled(switch)
    if command != "out":
        assert main([*OUT, "--yes"]) == 0
    if command == "sync":
        time_is_over(switch, "anthropic")
    old = switch.entry("alder")["harness"]

    def stop(rendering: Rendering) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Rendering, "write", stop)
        if command == "sync":
            with pytest.raises(KeyboardInterrupt):
                switch.sync()
        else:
            assert main([*(OUT if command == "out" else BACK), "--yes"]) == 130
    assert switch.entry("alder")["harness"] == old and load(switch.directory).unfinished
    assert main(TICK) == 0
    assert events(switch.town)[0] == ("finished", None)
    assert switch.entry("alder")["harness"] == ("pi" if command == "out" else "claude")
    assert ("command" in switch.entry("cedar")) == (command != "out")
    assert not load(switch.directory).unfinished


def test_a_failure_that_lasts_fails_one_run_in_half_an_hour_and_is_tried_in_each(
    away: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(*args: object, **kwargs: object) -> None:
        raise ServiceError("no such directory")

    monkeypatch.setattr(provider_return, "TRY_EVERY", 10**8)
    monkeypatch.setattr(Services, "request_start", refused)
    away.town.down("cedar")
    time_is_over(away, "anthropic")
    assert [main(TICK) for _ in range(3)] == [1, 0, 0]
    assert events(away.town).count(("error", "cedar")) == 3
    monkeypatch.setattr(provider_return, "TRY_EVERY", 10**7)
    assert main(TICK) == 1


def test_a_sync_cut_short_is_finished_with_the_definitions_of_the_last_completed_one(
    switch: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    scheduled(switch)
    before = switch.entry("alder")
    assert main([*OUT, "--yes"]) == 0
    time_is_over(switch, "anthropic")
    switch.write("leads/alder", OWN.replace('"high"', '"low"'))

    def stop(rendering: Rendering) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(Rendering, "write", stop)
        assert switch.sync() == 1
    assert main(TICK) == 0
    assert switch.entry("alder") == before
    assert main([*OUT, "--yes"]) == 2
    assert switch.entry("alder") == before
    assert switch.sync() == 0
    assert switch.entry("alder") != before


def test_an_unreadable_record_fails_one_run_in_half_an_hour(
    away: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(provider_return, "TRY_EVERY", 10**8)
    (away.directory / NAME).write_text("{")
    assert [main(TICK) for _ in range(3)] == [1, 0, 0]
    assert [status for status, _ in events(away.town)] == ["error"] * 3


def test_every_change_of_an_entry_goes_into_the_history_of_its_agent(switch: Switch) -> None:
    def named(agent: str) -> list[str | None]:
        return [provider for _, provider in provider_started.load(switch.directory)[agent]]

    scheduled(switch)
    assert named("alder") == named("cedar") == [None, "anthropic"]
    assert main([*OUT, "--yes"]) == 0
    assert named("alder") == [None, "anthropic", None, "router"]
    assert named("cedar") == [None, "anthropic", None]
    time_is_over(switch, "anthropic")
    assert main(TICK) == 0
    assert named("alder") == [None, "anthropic", None, "router", None, "anthropic"]
    assert named("cedar") == [None, "anthropic", None, "anthropic"]


def test_an_only_idle_restart_does_not_mark_an_agent_as_started_by_the_schedule(
    switch: Switch,
) -> None:
    switch.write("leads/birch", OWN + 'restart = "05:10"\nrestart_only_idle = true\n')
    switch.write("leads/alder", OWN + 'restart = "05:00"\n')
    settings = load_settings(switch.directory / "config.toml")
    agents = {agent.name: agent for agent in load_agents(settings.agents_dir)}
    assert provider_return.sides(agents["birch"], settings).scheduled is False
    assert provider_return.sides(agents["alder"], settings).scheduled is True
    # Adding wake or keepalive means the schedule starts the agent when down.
    switch.write(
        "leads/birch", OWN + 'restart = "05:10"\nrestart_only_idle = true\nwake = "09:00"\n'
    )
    agents = {agent.name: agent for agent in load_agents(settings.agents_dir)}
    assert provider_return.sides(agents["birch"], settings).scheduled is True


@pytest.mark.parametrize("direction", ["switched_on", "switched_off"])
def test_put_back_refuses_when_wake_command_disagrees_in_either_direction(
    switch: Switch, direction: str
) -> None:
    scheduled(switch)
    assert main([*OUT, "--yes"]) == 0
    time_is_over(switch, "anthropic")
    bellhop = switch.directory.parent / "bellhop/config.toml"
    sides_file = switch.directory / SIDES
    wake_line = (
        'wake_command = ["/opt/bin/slimemold", "start", "--config", '
        f'"{switch.directory / "config.toml"}", "--wake", "alder"]\n'
    )
    if direction == "switched_on":
        # bellhop.toml has wake_command, saved sides.json still lacks it.
        text = bellhop.read_text(encoding="utf-8").replace(
            "[agents.alder]\n", f"[agents.alder]\n{wake_line}", 1
        )
        bellhop.write_text(text, encoding="utf-8")
    else:
        # Saved sides.json has wake_command, bellhop.toml still lacks it.
        data = json.loads(sides_file.read_text(encoding="utf-8"))
        for item in data["agents"]:
            if item["agent"] == "alder":
                item["held"] = item["held"].replace(
                    "[agents.alder]\n", f"[agents.alder]\n{wake_line}", 1
                )
                for side in item["sides"]:
                    side["entry"] = side["entry"].replace(
                        "[agents.alder]\n", f"[agents.alder]\n{wake_line}", 1
                    )
        sides_file.write_text(json.dumps(data) + "\n", encoding="utf-8")
    before_bellhop = bellhop.read_text(encoding="utf-8")
    before_record = (switch.directory / NAME).read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="run slimemold sync"):
        provider_return.put_back(switch.directory, bellhop, lambda: 3000.0, lambda _n: {})
    assert bellhop.read_text(encoding="utf-8") == before_bellhop
    assert (switch.directory / NAME).read_text(encoding="utf-8") == before_record


def test_provider_return_logs_deferred_instead_of_starting_on_deferred_start(
    away: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deferred(*_a: object, **_kw: object) -> None:
        raise DeferredStart("already starting", reason="start_in_progress")

    monkeypatch.setattr(Services, "request_start", deferred)
    away.town.down("cedar")
    time_is_over(away, "anthropic")
    assert main(TICK) == 0
    assert events(away.town).count(("deferred", "cedar")) == 1
    assert ("starting", "cedar") not in events(away.town)
