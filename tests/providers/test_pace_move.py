import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from fixtures.provider_fixture import SHOWN, UNTIL, strengths
from fleet_cycle.test_restart import this_minute, town
from providers.test_pace_notices import Bellhop as NoticeBellhop
from providers.test_provider_command import BACK, OUT, Switch, switch
from providers.test_provider_return import scheduled
from slimemold.cli import main
from slimemold.commands import clock as cli_clock
from slimemold.fleet_cycle import restart
from slimemold.providers import (
    pace,
    pace_config,
    pace_move,
    pace_notices,
    provider_plan,
    provider_record,
    provider_return,
    provider_started,
)
from slimemold.providers.placement import Seat
from slimemold.reviews import work
from slimemold.scheduler.clock_io import BOARD_SECONDS, CLOCK, JSON, Services
from slimemold.scheduler.tick import TickClock, tick
from slimemold.sessions import terminal

__all__ = ["switch", "this_minute", "town"]

TICK = ["tick", "--as-clock", "--apply"]
ZONE = ZoneInfo("Europe/Berlin")
RESET = int(datetime(2026, 1, 10, 10, tzinfo=ZONE).timestamp())
CONFIG = """zone = "Europe/Berlin"
[subscriptions.anthropic]
provider = "claude"
account = "blue"
weekly = "week"
[subscriptions.openai]
provider = "codex"
account = "green"
weekly = "week"
[subscriptions.router]
provider = "pi"
account = "red"
weekly = "week"
"""
MOVE = '[move]\nat = "03:50"\nlatest = "05:00"\n'


class Clock:
    def __init__(self, switch: Switch, patch: pytest.MonkeyPatch) -> None:
        self.switch = switch
        self.config = switch.directory / "pace.toml"
        self.config.write_text(CONFIG + MOVE)
        self.settings = pace_config.parse_settings(self.config.read_text())
        self.state = switch.town.state
        self.now = 0.0
        self.readings: dict[str, pace.Standing] = {}
        patch.setattr(time, "time", lambda: self.now)
        patch.setattr(cli_clock, "tick", partial(tick, clock=TickClock(now=lambda: self.now)))
        patch.setattr(pace, "refresh", lambda *args, **kwargs: None)
        patch.setattr(pace, "standings", lambda *args: self.readings)
        patch.setenv("XDG_CONFIG_HOME", str(switch.directory.parent))
        patch.setenv("XDG_STATE_HOME", str(self.state.parent.parent))
        self.set(4, 29)

    def set(self, day: int, used: float, *, hour: int = 3, minute: int = 50) -> None:
        self.now = datetime(2026, 1, day, hour, minute, tzinfo=ZONE).timestamp()
        share = pace.day(self.settings, self.now, RESET) * 100 / 7
        self.readings = {
            name: pace.Standing(
                name, "ok", True, value, share - value, RESET, int(self.now), None, None
            )
            for name, value in {"anthropic": used, "openai": 31, "router": 5}.items()
        }

    def events(self) -> list[dict[str, object]]:
        return self.switch.town.events("pace-move")


@pytest.fixture
def clock(switch: Switch, monkeypatch: pytest.MonkeyPatch) -> Clock:
    strengths(
        switch.directory / "agents",
        strong="anthropic big high, openai gpt high, router router/m low",
    )
    scheduled(switch)
    return Clock(switch, monkeypatch)


def files(home: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in home.rglob("*") if path.is_file()}


def test_three_nights_through_the_commands(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    switch = clock.switch
    home = switch.town.installed.home
    before = files(home)
    capsys.readouterr()
    assert main(["pace", "move"]) == 0
    preview = capsys.readouterr().out
    assert "anthropic  -0.4 points" in preview and "alder  anthropic -> router" in preview
    assert files(home) == before
    assert main(TICK) == 0
    assert switch.entry("alder")["harness"] == switch.entry("birch")["harness"] == "pi"
    assert switch.entry("cedar")["harness"] == "claude"
    assert not (switch.directory / provider_record.NAME).exists()
    record = switch.directory / pace_move.NAME
    assert record.stat().st_mode & 0o777 == 0o600
    first = record.read_bytes()
    clock.set(4, 1, hour=4, minute=31)
    assert main(TICK) == 0 and record.read_bytes() == first
    assert len(clock.events()) == 1
    assert switch.sync() == 0 and switch.entry("alder")["harness"] == "pi"
    clock.set(5, 42, hour=4, minute=58)
    assert main(TICK) == 0 and switch.entry("alder")["harness"] == "pi"
    clock.set(6, 50)
    assert main(TICK) == 0 and switch.entry("alder")["harness"] == "claude"
    assert switch.town.wire.calls == []
    assert [row["night"] for row in clock.events()] == ["2026-01-04", "2026-01-05", "2026-01-06"]
    capsys.readouterr()
    assert main(["log"]) == 0
    body = json.loads(capsys.readouterr().out)
    nights = [event for event in body["entries"] if event["action"] == "pace-move"]
    assert [row["changes"] for row in nights] == [
        {name: {"from": "router", "to": "anthropic"} for name in ("alder", "birch")},
        {},
        {name: {"from": "anthropic", "to": "router"} for name in ("alder", "birch")},
    ]
    assert nights[-1]["room_after_next_day"]["anthropic"] == pytest.approx(200 / 7 - 29)


def test_a_missed_window_and_a_preview_of_the_tick_leave_entries_alone(clock: Clock) -> None:
    for hour, minute in [(3, 49), (5, 0), (12, 0)]:
        clock.set(4, 29, hour=hour, minute=minute)
        assert main(TICK) == 0
    clock.set(5, 45)
    assert main(["tick", "--as-clock"]) == 0
    assert clock.events() == [] and clock.switch.entry("alder")["harness"] == "claude"
    assert main(TICK) == 0 and clock.switch.entry("alder")["harness"] == "pi"


def test_a_move_and_notices_follow_the_running_session_then_its_next_start(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch = clock.switch
    town = switch.town
    clock.config.write_text(
        CONFIG + MOVE + '[notices]\nexempt = ["birch", "cedar"]\nskip_at_stop = ["alder"]\n'
    )
    clock.readings["anthropic"] = replace(clock.readings["anthropic"], level="stop")
    clock.readings["router"] = replace(
        clock.readings["router"], level="slow", used=18, room=100 / 7 - 18
    )
    provider_started.save(switch.directory, {"alder": [(int(clock.now) - 3600, "anthropic")]})
    notices = NoticeBellhop()
    call = Services.call

    def deliver(services: Services, *args: str, timeout: float = BOARD_SECONDS) -> JSON:
        if args[:2] == ("bellhop", "send"):
            return notices.call(*args)
        return call(services, *args, timeout=timeout)

    monkeypatch.setattr(Services, "call", deliver)
    monkeypatch.setattr(pace_notices, "processes", town.installed.table.copy)
    assert main(TICK) == 0
    assert switch.entry("alder")["harness"] == "pi"
    [home] = town.events("pace-notice")
    assert (home["session_id"], home["subscription"], home["level"]) == (
        "old-alder",
        "anthropic",
        "stop",
    )

    town.down("alder")
    clock.now += 300
    monkeypatch.setattr(provider_plan, "started", lambda _: clock.now)
    due = datetime.fromtimestamp(clock.now)
    schedule = {"agent": "alder", "action": "launch", "cron": f"{due.minute} {due.hour} * * *"}
    (switch.directory / "jobs.schedule").write_text(json.dumps(schedule))
    assert main(TICK) == 0
    assert switch.started == {"alder": "pi"}
    _, away = town.events("pace-notice")
    assert (away["session_id"], away["subscription"], away["level"]) == (
        "new-alder",
        "router",
        "slow",
    )
    assert notices.pushes == ["old-alder", "new-alder"]


def test_a_stale_figure_becoming_known_at_0405_can_still_move_agents(clock: Clock) -> None:
    clock.readings["anthropic"] = replace(clock.readings["anthropic"], known=False, room=None)
    assert main(TICK) == 0 and clock.switch.entry("alder")["harness"] == "claude"
    assert main(TICK) == 0 and len(clock.events()) == 1
    clock.set(4, 29, hour=4, minute=5)
    assert main(TICK) == 0 and clock.switch.entry("alder")["harness"] == "pi"
    assert [row["decided"] for row in clock.events()] == [False, True]
    assert clock.events()[0]["changes"] == {}
    assert main(TICK) == 0 and len(clock.events()) == 2


def test_unknown_until_the_cutoff_freezes_only_its_agents(clock: Clock) -> None:
    switch = clock.switch
    switch.write("stewards/cedar", 'harness = "codex"\nmodel = "gpt"\neffort = "high"\n')
    assert switch.sync() == 0
    clock.readings["openai"] = replace(clock.readings["openai"], known=False, used=100, room=None)
    assert main(TICK) == 0 and switch.entry("alder")["harness"] == "pi"
    assert switch.entry("cedar")["harness"] == "codex"
    assert switch.town.events("provider-request") == []
    assert main(TICK) == 0 and len(clock.events()) == 1
    clock.set(4, 29, hour=5, minute=0)
    assert main(TICK) == 0 and switch.entry("cedar")["harness"] == "codex"
    assert len(clock.events()) == 1


def test_a_partial_decision_is_logged_once_more_when_every_figure_is_known(clock: Clock) -> None:
    clock.readings["openai"] = replace(clock.readings["openai"], known=False, room=None)
    assert main(TICK) == 0
    clock.set(4, 29, hour=4, minute=5)
    assert main(TICK) == 0
    first, last = clock.events()
    assert first["changes"] and last["changes"] == {} and last["decided"] is True
    assert clock.switch.entry("alder")["harness"] == "pi"


def test_a_broken_config_is_reported_once_by_the_usage_reader(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.config.write_text(CONFIG + '[move]\nat = "noon"\n')
    assert main(TICK) == 0
    assert clock.events() == []
    [error] = capsys.readouterr().err.splitlines()
    assert "pace" in error and "HH:MM" in error


def test_without_the_table_there_is_no_move_or_automatic_out(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.config.write_text(CONFIG)
    clock.set(4, 100)
    assert main(TICK) == 0
    assert clock.events() == [] and clock.switch.town.events("provider-request") == []
    assert not (clock.switch.directory / pace_move.NAME).exists()
    capsys.readouterr()
    assert main(["pace", "move"]) == 0
    assert capsys.readouterr().out == "The nightly move is off.\n"


def test_status_and_work_explain_the_move(
    clock: Clock, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(TICK) == 0
    capsys.readouterr()
    assert main(["provider", "status"]) == 0
    text = capsys.readouterr().out
    assert (
        "alder, birch (anthropic -> router, -0.4 points" in text and "starts on pi router/m" in text
    )
    assert main(["provider", "status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["nightly"]["places"]["alder"]["room_after_next_day"] == pytest.approx(
        200 / 7 - 29
    )
    assert status["affected_agents"][0]["next_start"]["provider"] == "router"

    def offline(*args: object, **kwargs: object) -> None:
        raise OSError("no session reporter")

    table = clock.switch.town.installed.table
    monkeypatch.setattr(work, "processes", table.copy)
    monkeypatch.setattr(terminal, "processes", table.copy)
    monkeypatch.setattr(terminal, "command", offline)
    assert main(["work", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["providers"]["nightly"] == status["nightly"]


@pytest.mark.parametrize("finish", ["tick", "sync"])
def test_a_crash_after_the_decision_recovers_it_without_deciding_twice(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, finish: str
) -> None:
    def full(*args: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(provider_return, "replace_file", full)
        assert main(TICK) == 1
    switch = clock.switch
    assert switch.entry("alder")["harness"] == "claude"
    assert pace_move.load(switch.directory).unfinished
    clock.set(4, 1, hour=4)
    assert (main(TICK) if finish == "tick" else switch.sync()) == 0
    assert switch.entry("alder")["harness"] == "pi"
    assert not pace_move.load(switch.directory).unfinished
    assert len(clock.events()) == 1


@pytest.mark.parametrize("finish", ["expiry", "back"])
def test_an_outage_overrides_a_nightly_place_until_it_ends(clock: Clock, finish: str) -> None:
    switch = clock.switch
    assert main(TICK) == 0
    assert main(["provider", "out", "router", "--until", SHOWN, "--yes"]) == 0
    assert {switch.entry(name)["harness"] for name in ("alder", "birch")} == {"claude", "codex"}
    assert switch.sync() == 0
    assert {switch.entry(name)["harness"] for name in ("alder", "birch")} == {"claude", "codex"}
    clock.set(5, 1)
    assert main(TICK) == 0
    assert pace_move.load(switch.directory).destinations == {"alder": "router", "birch": "router"}
    if finish == "back":
        assert main(["provider", "back", "router", "--yes"]) == 0
    else:
        clock.now = float(UNTIL)
        assert main(TICK) == 0
    assert switch.entry("alder")["harness"] == switch.entry("birch")["harness"] == "pi"
    assert switch.town.wire.sent() == []


@pytest.mark.parametrize("automatic", [False, True])
def test_an_outage_at_home_keeps_the_nightly_places(clock: Clock, automatic: bool) -> None:
    switch = clock.switch
    assert main(TICK) == 0
    if automatic:
        clock.set(4, 100, hour=12)
        assert main(TICK) == 0
        clock.set(4, 100, hour=12, minute=55)
        assert main(TICK) == 0
    else:
        assert main([*OUT, "--yes"]) == 0
    assert switch.started == {"alder": "pi", "birch": "pi"}
    assert provider_record.load(switch.directory).moved == {}
    assert switch.sync() == 0
    assert switch.entry("alder")["harness"] == switch.entry("birch")["harness"] == "pi"


def test_an_out_provider_with_room_gets_no_new_places(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    switch = clock.switch
    assert main(["provider", "out", "router", "--until", SHOWN, "--yes"]) == 0
    clock.readings["openai"] = replace(clock.readings["openai"], used=18)
    capsys.readouterr()
    assert main(["pace", "move", "--json"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["out"] == ["router"]
    assert preview["changes"]["alder"]["to"] == "openai"
    assert main(TICK) == 0
    assert switch.entry("alder")["harness"] == switch.entry("birch")["harness"] == "codex"
    assert clock.events()[0]["changes"] == preview["changes"]


def test_adding_an_agent_to_stay_sends_it_home_on_the_next_night(clock: Clock) -> None:
    switch = clock.switch
    assert main(TICK) == 0
    clock.config.write_text(CONFIG + MOVE + 'stay = ["alder"]\n')
    assert switch.sync() == 0 and switch.entry("alder")["harness"] == "pi"
    clock.set(5, 45)
    assert main(TICK) == 0
    assert switch.entry("alder")["harness"] == "claude"
    assert switch.entry("birch")["harness"] == "pi"


def test_a_broken_pace_file_does_not_block_back_or_lose_the_nightly_place_on_sync(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    switch = clock.switch
    assert main(TICK) == 0
    assert main(["provider", "out", "router", "--until", SHOWN, "--yes"]) == 0
    clock.config.write_text("[move\n")
    capsys.readouterr()
    assert main(["provider", "back", "router", "--yes", "--json"]) == 0
    printed = capsys.readouterr()
    assert "Could not note the hold for router" in printed.err
    assert json.loads(printed.out)["finished"]
    assert switch.entry("alder")["harness"] == "pi"
    assert switch.sync() == 0
    assert "Keeping the nightly places" in capsys.readouterr().out
    assert switch.entry("alder")["harness"] == "pi"


def test_the_clock_takes_a_full_provider_out_once_and_respects_a_manual_back(clock: Clock) -> None:
    switch = clock.switch
    clock.set(4, 100, hour=12)
    assert main(TICK) == 0
    out = provider_record.load(switch.directory).out["anthropic"]
    assert (out.by, out.until) == (CLOCK, RESET)
    assert switch.town.wire.launched() == ["alder"]
    assert switch.town.closed == []
    clock.set(4, 100, hour=12, minute=55)
    assert main(TICK) == 0
    assert switch.town.wire.launched() == ["alder", "birch"]
    [request] = switch.town.events("provider-request")
    assert request["ending"] is None and request["until"] == RESET
    assert isinstance(request["asked_by"], dict) and request["asked_by"]["agent"] == CLOCK
    assert main([*BACK, "--yes"]) == 0
    clock.set(4, 100, hour=13, minute=0)
    assert main(TICK) == 0
    assert provider_record.load(switch.directory).out == {}
    clock.set(4, 98, hour=13, minute=5)
    assert main(TICK) == 0
    clock.set(4, 100, hour=13, minute=10)
    assert main(TICK) == 0
    assert provider_record.load(switch.directory).out["anthropic"].since == clock.now


def test_a_hand_recorded_outage_keeps_its_time_and_author(clock: Clock) -> None:
    switch = clock.switch
    assert main([*OUT, "--yes"]) == 0
    before = provider_record.load(switch.directory)
    clock.set(4, 100, hour=10)
    assert main(TICK) == 0
    assert provider_record.load(switch.directory) == before
    assert len(switch.town.events("provider-request")) == 1


def test_full_providers_are_taken_out_together_before_any_agent_is_started(clock: Clock) -> None:
    switch = clock.switch
    clock.set(4, 100, hour=12)
    clock.readings["openai"] = replace(clock.readings["openai"], used=100)
    assert main(TICK) == 0
    assert provider_record.load(switch.directory).out.keys() == {"anthropic", "openai"}
    assert switch.entry("alder")["harness"] == switch.entry("birch")["harness"] == "pi"
    assert switch.started == {"alder": "pi"}
    assert {row["provider"] for row in switch.town.events("provider-request")} == {
        "anthropic",
        "openai",
    }


def test_a_clock_cut_short_before_the_first_notice_resumes_without_a_second_outage(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stop(*args: object) -> None:
        raise KeyboardInterrupt

    clock.set(4, 100, hour=12)
    with monkeypatch.context() as patch:
        patch.setattr(restart.Group, "notified", stop)
        with pytest.raises(KeyboardInterrupt):
            main(TICK)
    town = clock.switch.town
    assert town.wire.launched() == []
    clock.set(4, 100, hour=12, minute=55)
    assert main(TICK) == 0 and town.wire.launched() == ["alder"]
    clock.set(4, 100, hour=13, minute=0)
    assert main(TICK) == 0 and town.wire.launched() == ["alder", "birch"]
    assert len(town.events("provider-request")) == 1


def test_sync_puts_the_agents_back_after_the_rule_is_removed(clock: Clock) -> None:
    switch = clock.switch
    assert main(TICK) == 0 and switch.entry("alder")["harness"] == "pi"
    clock.config.write_text(CONFIG)
    assert switch.sync() == 0 and switch.entry("alder")["harness"] == "claude"
    assert not (switch.directory / pace_move.NAME).exists()


def test_a_session_that_never_replies_does_not_hold_up_the_next_tick(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch = clock.switch
    town = switch.town
    town.stubborn.add("alder")
    town.down("cedar")
    switch.write("stewards/cedar", 'harness = "pi"\nmodel = "router/m"\neffort = "low"\n')
    assert switch.sync() == 0
    clock.set(4, 100, hour=12)
    monkeypatch.setattr(time, "sleep", lambda seconds: pytest.fail(f"waited for {seconds}s"))
    assert main(TICK) == 0
    assert town.wire.launched() == []
    clock.set(4, 100, hour=12, minute=55)
    due = datetime.fromtimestamp(clock.now)
    schedule = {"agent": "cedar", "action": "launch", "cron": f"{due.minute} {due.hour} * * *"}
    (switch.directory / "jobs.schedule").write_text(json.dumps(schedule))
    assert main(TICK) == 0
    assert town.wire.launched() == ["cedar", "birch"]
    assert town.agents["alder"][0] == "old-alder" and town.closed == []
    assert len(town.wire.history["alder"]) == 1
    town.down("alder")
    clock.set(4, 100, hour=13, minute=0)
    assert main(TICK) == 0 and town.wire.launched() == ["cedar", "birch", "alder"]


def test_the_daily_restart_still_runs_when_a_clock_notice_is_open(clock: Clock) -> None:
    switch = clock.switch
    town = switch.town
    town.stubborn.add("alder")
    clock.set(4, 100)
    assert main(TICK) == 0
    assert town.wire.launched() == []
    clock.set(4, 100, hour=4, minute=0)
    due = datetime.fromtimestamp(clock.now)
    schedule = {"agent": "alder", "action": "restart", "cron": f"{due.minute} {due.hour} * * *"}
    (switch.directory / "jobs.schedule").write_text(json.dumps(schedule))
    town.stubborn.clear()
    assert main(TICK) == 0 and town.wire.launched() == ["alder", "birch"]
    assert len(town.events("provider-request")) == 1
    assert any(
        event["status"] == "fired" and str(event["key"]).startswith("alder__")
        for event in town.events("slot")
    )


def test_full_monthly_window_puts_provider_out_until_monthly_reset() -> None:
    now = datetime(2027, 1, 15, 12, 0, tzinfo=UTC).timestamp()
    month_reset = int(datetime(2027, 2, 1, 5, 0, tzinfo=UTC).timestamp())
    items = {
        "gold": pace.Standing(
            "gold", "stop", True, 100.0, -48.4, month_reset, int(now), None, None, "monthly"
        )
    }
    assert pace_move.full(items, now) == {"gold": month_reset}


def test_tonight_takes_tighter_tomorrow_room_across_weekly_and_monthly(tmp_path: Path) -> None:
    config = """zone = "UTC"
[subscriptions.gold]
provider = "opencode-go"
account = "account-go"
weekly = "weekly"
monthly = "monthly"
[move]
"""
    settings = pace_config.parse_settings(config)
    now = datetime(2027, 1, 15, 4, 0, tzinfo=UTC).timestamp()
    # 04:00 is before 05:00 day_start, so today is day 1 of week (14.29%) and day 14 of 31 (45.16%).
    # Weekly 20% used -> today -5.71, tomorrow +8.57.
    # Monthly 49% used -> today -3.84, tomorrow -0.61.
    # Weekly is tighter today, but monthly is tighter tomorrow.
    doc = {
        "version": 1,
        "kind": "usage_limits",
        "diagnostic": None,
        "results": [
            {
                "provider": "opencode-go",
                "scope": "subscription",
                "identity": None,
                "status": "ok",
                "fetched_at": "2027-01-15T03:55:00Z",
                "cached": True,
                "stale": False,
                "data": {
                    "plan": "Go",
                    "account_label": None,
                    "windows": [
                        {
                            "key": "weekly",
                            "label": "Weekly",
                            "used_percent": 20.0,
                            "duration_minutes": 10080,
                            "resets_at": "2027-01-21T05:00:00Z",
                        },
                        {
                            "key": "monthly",
                            "label": "Monthly",
                            "used_percent": 49.0,
                            "duration_minutes": None,
                            "resets_at": "2027-02-01T05:00:00Z",
                        },
                    ],
                },
                "diagnostic": None,
                "account": {
                    "id": "account-go",
                    "label": "Go",
                    "provider": "opencode-go",
                    "origin": "added",
                },
            }
        ],
    }
    limits = tmp_path / "limits.json"
    limits.write_text(json.dumps(doc))
    pace.refresh(tmp_path, replace(settings, command=("cat", str(limits))), os.environ, lambda: now)
    assert pace.standings(tmp_path, settings, now)["gold"].window == "weekly"
    tonight = pace_move.tonight(settings, tmp_path, now, preview=True)
    assert tonight is not None
    assert tonight.room["gold"] == pytest.approx(15 * 100 / 31 - 49.0)


def test_the_nightly_move_leaves_agents_on_a_subscription_being_used_up(clock: Clock) -> None:
    clock.set(4, 99)
    clock.readings["anthropic"] = replace(clock.readings["anthropic"], use_up=True)
    tonight = pace_move.tonight(clock.settings, clock.state, clock.now)
    assert tonight is not None
    seat = Seat("alder", "anthropic", "low", ("anthropic", "openai"))
    _, event = tonight.decide([seat], pace_move.State(), ())
    assert event["changes"] == {}


def test_default_out_at_skips_98_triggers_at_99_and_does_not_repeat_at_100(clock: Clock) -> None:
    switch = clock.switch
    clock.set(4, 98, hour=12)
    assert main(TICK) == 0
    assert not (switch.directory / provider_record.NAME).exists()

    clock.set(4, 99, hour=12, minute=5)
    assert main(TICK) == 0
    out = provider_record.load(switch.directory).out["anthropic"]
    assert (out.by, out.until) == (CLOCK, RESET)
    first_since = out.since

    clock.set(4, 100, hour=12, minute=55)
    assert main(TICK) == 0
    after = provider_record.load(switch.directory).out["anthropic"]
    assert (after.since, after.until) == (first_since, RESET)
    assert len(switch.town.events("provider-request")) == 1


def test_manual_back_at_99_stays_held_when_reading_moves_to_100(clock: Clock) -> None:
    switch = clock.switch
    clock.set(4, 99, hour=12)
    assert main(TICK) == 0
    assert provider_record.load(switch.directory).out["anthropic"].until == RESET

    assert main([*BACK, "--yes"]) == 0
    assert pace_move.load(switch.directory).held == {"anthropic": RESET}

    clock.set(4, 100, hour=12, minute=55)
    assert main(TICK) == 0
    assert provider_record.load(switch.directory).out == {}
    assert pace_move.load(switch.directory).held == {"anthropic": RESET}


def test_out_at_100_keeps_99_open_and_triggers_at_100(clock: Clock) -> None:
    switch = clock.switch
    clock.config.write_text(CONFIG + MOVE + "out_at = 100\n")
    clock.set(4, 99, hour=12)
    assert main(TICK) == 0
    assert not (switch.directory / provider_record.NAME).exists()

    clock.set(4, 100, hour=12, minute=5)
    assert main(TICK) == 0
    out = provider_record.load(switch.directory).out["anthropic"]
    assert (out.by, out.until) == (CLOCK, RESET)


def test_use_up_defers_outage_until_leave_is_reached(tmp_path: Path) -> None:
    now = datetime(2026, 1, 10, 6, 0, tzinfo=UTC).timestamp()
    reset = int(datetime(2026, 1, 10, 10, 0, tzinfo=UTC).timestamp())
    config_zero = """zone = "UTC"
[subscriptions.gold]
provider = "claude"
account = "a"
weekly = "week"
[use_up]
hours = 6
leave = 0
[move]
"""
    settings = pace_config.parse_settings(config_zero)
    assert settings.move is not None
    sub = settings.subscriptions["gold"]
    pace.save(
        tmp_path,
        pace.State(
            {"gold": pace.Entry(pace.source(sub), (pace.Figure(99.0, reset, int(now), None),))}, {}
        ),
    )
    items = pace.standings(tmp_path, settings, now)
    assert items["gold"].use_up
    assert pace_move.full(items, now, out_at=settings.move.out_at) == {}

    pace.save(
        tmp_path,
        pace.State(
            {"gold": pace.Entry(pace.source(sub), (pace.Figure(100.0, reset, int(now), None),))}, {}
        ),
    )
    items = pace.standings(tmp_path, settings, now)
    assert not items["gold"].use_up
    assert pace_move.full(items, now, out_at=settings.move.out_at) == {"gold": reset}

    config_half = config_zero.replace("leave = 0", "leave = 0.5")
    settings_half = pace_config.parse_settings(config_half)
    assert settings_half.move is not None
    half_dir = tmp_path / "half"
    half_dir.mkdir()
    pace.save(
        half_dir,
        pace.State(
            {"gold": pace.Entry(pace.source(sub), (pace.Figure(99.4, reset, int(now), None),))}, {}
        ),
    )
    items = pace.standings(half_dir, settings_half, now)
    assert items["gold"].use_up
    assert pace_move.full(items, now, out_at=settings_half.move.out_at) == {}

    pace.save(
        half_dir,
        pace.State(
            {"gold": pace.Entry(pace.source(sub), (pace.Figure(99.5, reset, int(now), None),))}, {}
        ),
    )
    items = pace.standings(half_dir, settings_half, now)
    assert not items["gold"].use_up
    assert pace_move.full(items, now, out_at=settings_half.move.out_at) == {"gold": reset}
