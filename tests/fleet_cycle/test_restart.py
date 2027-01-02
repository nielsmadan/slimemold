import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from fixtures.cycle_wire import CLOCK, SOCKET, Reply, Wire, answer
from fixtures.provider_fixture import WAITS, waits
from fixtures.rules_fixture import install_list
from fleet_cycle.test_cycle_cli import CLOSE, KEEP, LIST, Installed, install, without_admin_list
from sessions.test_terminal import BEGAN, STARTED, Bound, store
from slimemold.adapters.codex.codex_exit import CodexGeneration
from slimemold.cli import main
from slimemold.commands import common as _cmd_common
from slimemold.config import service_policy
from slimemold.diagnostics.alerts import forced_alerts, lock
from slimemold.diagnostics.queries import outcome_class
from slimemold.fleet_cycle import cycle_force, restart, restart_record
from slimemold.fleet_cycle.cycle_record import LOCK
from slimemold.fleet_cycle.cycle_shutdown import Console
from slimemold.fleet_cycle.restart import at_once, spread
from slimemold.fleet_cycle.restart_record import CONTINUES_FOR, Round, slot_at
from slimemold.runtime.layout import Agent
from slimemold.runtime.self_exit import Process
from slimemold.runtime.store import NAME as HISTORY
from slimemold.runtime.store import events_after
from slimemold.scheduler.clock_io import DeferredStart, Services
from slimemold.scheduler.journal import Intent, Journal, tick_lock
from slimemold.scheduler.schedule import Cron, Job, Slot
from slimemold.scheduler.tick import Dispatch, TickExpired, Work
from slimemold.sessions import terminal

NOW = int(time.time() // 60)


class Bellhop(Wire):
    def __init__(self, town: "Town", *agents: str) -> None:
        super().__init__(*agents)
        self.town = town
        self.codex: set[str] = set()

    def inventory(self, argv: list[str]) -> Reply:
        reply = super().inventory(argv)
        found = json.loads(reply.stdout)
        for row in found.get("agents", ()):
            row["harness"] = "codex" if row["agent"] in self.codex else row["harness"]
        for row in found.get("sessions", ()):
            row["harness"] = "codex" if row["agent"] in self.codex else "claude"
        return answer(argv, found)

    def launch(self, argv: list[str]) -> Reply:
        try:
            return super().launch(argv)
        finally:
            self.settle()
            binding = self.agents[argv[2]]
            if binding:
                binding["cause"] = argv[argv.index("--cause") + 1]
            if binding and binding["state"] == "live":
                self.town.up(argv[2], str(binding["session_id"]))


class Town:
    def __init__(self, installed: Installed) -> None:
        self.installed = installed
        self.state = installed.state
        self.journal = Journal(installed.state)
        self.agents: dict[str, tuple[str, int]] = {}
        self.stubborn: set[str] = set()
        self.passed = 0.0
        self.closed: list[str] = []
        self.up_at_once: list[set[str]] = []
        self.sleeping: Callable[[], None] = lambda: None
        self.wire = Bellhop(self, "alder", "birch", "cedar", "dusk")
        self.wire.before = self.rung
        self.next_pid = 1000
        self.harness: dict[str, str] = {}

    def define(self, *paths: str) -> None:
        root = self.installed.home / ".config/slimemold"
        (root / "work").mkdir(exist_ok=True)
        for path in paths:
            folder = root / "agents" / path
            folder.mkdir(parents=True)
            (folder / "agent.toml").write_text('harness = "claude"\nmodel = "m"\neffort = "high"\n')
            self.wire.agents.setdefault(folder.name, None)

    def schedule(self, *rows: tuple[str, str, int]) -> Path:
        root = self.installed.home / ".config/slimemold"
        path = root / "jobs.schedule"
        path.write_text(
            "".join(
                json.dumps({"agent": agent, "action": action, "cron": cron(offset)}) + "\n"
                for agent, action, offset in rows
            )
        )
        config = root / "config.toml"
        if "schedule_file" not in config.read_text():
            config.write_text('schedule_file = "jobs.schedule"\n' + config.read_text())
        return path

    def up(self, agent: str, session: str) -> None:
        self.next_pid += 10
        pid = self.next_pid
        self.agents[agent] = (session, pid)
        self.installed.table[pid + 1] = Process(1, BEGAN, "zsh")
        self.installed.table[pid] = Process(pid + 1, BEGAN, "claude")
        self.wire.running(agent, session, str((self.wire.agents.get(agent) or {}).get("cause")))
        self.write()

    def down(self, agent: str) -> None:
        session, pid = self.agents.pop(agent)
        self.installed.table.pop(pid, None)
        self.installed.table.pop(pid + 1, None)
        self.wire.stopped(agent, session)
        self.write()

    def write(self) -> None:
        db = self.installed.home / ".local/state/bellhop/bellhop.sqlite"
        db.unlink(missing_ok=True)
        rows: list[Bound] = [
            (
                agent,
                self.harness.get(agent, "claude"),
                sid,
                "live",
                f"-S {SOCKET} {agent}:%{pid}",
                pid,
                pid if self.harness.get(agent) == "codex" else None,
                STARTED,
            )
            for agent, (sid, pid) in self.agents.items()
        ]
        store(db, *rows)

    def rung(self, argv: list[str]) -> None:
        if argv[:2] != ["bellhop", "send"]:
            return
        agent = next(name for name, (sid, _) in self.agents.items() if sid == argv[2])
        if agent not in self.stubborn:
            self.down(agent)
            self.up_at_once.append(set(self.agents))

    def tmux(self, argv: list[str]) -> "subprocess.CompletedProcess[str]":
        assert argv[:3] == ["tmux", "-S", SOCKET]
        panes = {f"%{pid}": (agent, pid + 1) for agent, (_, pid) in self.agents.items()}
        if argv[3:] == LIST:
            text = "".join(f"{pane} {root} ${root} work\n" for pane, (_, root) in panes.items())
            return subprocess.CompletedProcess(argv, 0, text, "")
        pane = argv[5]
        agent, root = panes[pane]
        assert argv[7:] == [f"#{{==:#{{pane_pid}},{root}}}", CLOSE.format(pane), KEEP]
        self.closed.append(agent)
        self.down(agent)
        return subprocess.CompletedProcess(argv, 0, "closed\n", "")

    def sleep(self, seconds: float) -> None:
        self.passed += seconds
        self.sleeping()

    def events(self, name: str) -> list[dict[str, object]]:
        page = events_after(self.state / HISTORY, 0, name)
        assert page.problems == []
        return [dict(record.entry.body) for record in page.records]

    def results(self) -> dict[object, object]:
        return {event["target"]: event["status"] for event in self.events("restart-result")}

    def daily(self, agent: str, offset: int) -> Slot:
        return Slot(Job(agent, "restart", Cron.parse(cron(offset))), NOW + offset)


def cron(offset: int) -> str:
    at = datetime.fromtimestamp(NOW * 60) + timedelta(minutes=offset)
    return f"{at.minute} {at.hour} * * *"


@pytest.fixture(autouse=True)
def this_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.modules[__name__], "NOW", int(time.time() // 60))


@pytest.fixture
def town(tmp_path: Path, marker_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Town:
    installed = install(tmp_path, marker_dir, monkeypatch)
    installed.marker.unlink()
    installed.config('["alder", "birch", "cedar"]')
    installed.table = {1: Process(0, BEGAN, "init"), os.getpid(): Process(1, BEGAN, "python")}
    monkeypatch.setattr(_cmd_common, "processes", lambda: dict(installed.table))
    found = Town(installed)
    found.define("leads/alder", "leads/birch", "stewards/cedar", "leads/dusk")
    for agent in ("alder", "birch", "cedar"):
        found.up(agent, f"old-{agent}")
    monkeypatch.setattr("slimemold.scheduler.clock_io.subprocess.run", found.wire)
    monkeypatch.setattr(terminal, "command", found.tmux)
    monkeypatch.setattr(
        _cmd_common,
        "cycle_console",
        lambda wait: Console(
            print, lambda: time.time() + found.passed, lambda: found.passed, found.sleep, wait
        ),
    )
    return found


def test_one_agent_saves_exits_and_is_started_again(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    schedule = town.schedule(("alder", "restart", 60), ("birch", "restart", 60))
    before = schedule.read_bytes()
    assert main(["restart", "alder", "--apply"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "alder (old-alde): asked to save and exit",
        "alder: restarted (session new-alde)",
        "1 of 1 agents have a fresh session.",
    ]
    assert town.wire.launched() == ["alder"] and town.closed == []
    assert town.agents["birch"][0] == "old-birch"
    assert schedule.read_bytes() == before
    assert not (town.state / restart_record.NAME).exists()
    assert town.results() == {"alder": "restarted"}
    [body] = [str(message["body"]) for message in town.wire.history["alder"]]
    assert body.startswith("Scheduled restart alder__") and "for session old-alder" in body


def test_the_history_says_who_asked(town: Town, monkeypatch: pytest.MonkeyPatch) -> None:
    town.installed.table[900] = Process(1, BEGAN, "/bin/zsh")
    town.installed.table[os.getpid()] = Process(900, BEGAN, "python")
    monkeypatch.setattr(service_policy, "service_user", lambda: "keeper")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True, fileno=lambda: 0))
    monkeypatch.setattr(os, "ttyname", lambda fd: "/dev/ttys007")
    assert main(["restart", "alder", "--apply"]) == 0
    [event] = town.events("restart-request")
    assert event["asked_by"] == {"user": "keeper", "terminal": "/dev/ttys007", "through": ["zsh"]}
    assert event["agents"] == ["alder"] and event["all"] is False


def test_with_force_an_agent_that_does_not_comply_is_ended_and_started_again(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.stubborn.add("alder")
    town.wire.seen.add("old-alder")
    assert main(["restart", "alder", "--apply", "--force"]) == 0
    printed = capsys.readouterr().out.splitlines()
    assert town.closed == ["alder"] and town.passed >= 270
    assert printed[-2:] == [
        "alder: restarted (session new-alde), its old session was ended by force",
        "1 of 1 agents have a fresh session.",
    ]
    page = events_after(town.state / HISTORY, 0, "cycle-forced")
    [alert] = forced_alerts(page)
    assert "alder (old-alde) was ended by force" in alert.text and "(restart " in alert.text
    assert (town.state / "restart.forced.json").exists()
    assert not (town.state / cycle_force.NAME).exists()


def test_without_force_a_session_that_stays_is_left_alone_and_the_next_step_is_named(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.stubborn.add("alder")
    town.wire.seen.add("old-alder")
    assert main(["restart", "--all", "--apply"]) == 3
    printed = capsys.readouterr().out
    assert "alder: not restarted: it was asked and still runs after 270 seconds" in printed
    assert "run: slimemold restart alder --apply --force" in printed
    assert town.closed == [] and town.agents["alder"][0] == "old-alder"
    assert town.wire.launched() == ["cedar", "birch"]

    assert main(["restart", "alder", "--apply", "--force"]) == 0
    assert town.closed == ["alder"] and town.agents["alder"][0] == "new-alder"
    assert town.wire.launched() == ["cedar", "birch", "alder"]


def test_an_agent_left_alone_that_exits_later_is_started_by_the_clock(town: Town) -> None:
    town.schedule(("birch", "restart", 60))
    town.stubborn.add("alder")
    assert main(["restart", "alder", "--apply"]) == 3
    town.down("alder")
    assert main(["tick", "--as-clock", "--apply"]) == 0
    assert town.agents["alder"][0] == "new-alder" and town.closed == []


def test_force_leaves_a_session_that_never_had_its_notice_and_names_the_next_step(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.stubborn.add("alder")
    assert main(["restart", "alder", "--apply", "--force"]) == 3
    assert "or with --force-unseen to end it anyway" in capsys.readouterr().out
    assert town.closed == [] and town.agents["alder"][0] == "old-alder"


def test_a_session_whose_notice_cannot_be_delivered_is_still_given_its_time(town: Town) -> None:
    town.stubborn.add("alder")
    town.wire.rejecting.add("old-alder")
    asked = town.wire.before

    def reject(argv: list[str]) -> None:
        town.wire.rejecting.add("old-alder")
        asked(argv)

    town.wire.before = reject
    assert main(["restart", "alder", "--apply", "--force-unseen"]) == 0
    assert town.closed == ["alder"] and town.passed >= 270
    [event] = town.events("cycle-forced")
    assert event["rung"] == "unseen"


def test_a_session_is_not_ended_when_no_notice_could_be_stored(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    del town.wire.joined["alder"]
    assert main(["restart", "alder", "--apply"]) == 3
    assert town.agents["alder"][0] == "old-alder" and town.closed == []
    assert "not restarted: it was not asked: no matching Callboard" in capsys.readouterr().out


def test_a_named_agent_that_is_not_running_is_started(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.down("alder")
    assert main(["restart", "alder", "--apply"]) == 0
    assert "alder: started (session new-alde)" in capsys.readouterr().out
    assert "send" not in [call[1] for call in town.wire.calls]


def test_all_leaves_agents_that_do_not_run_or_are_not_allowed_alone(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.down("birch")
    town.up("dusk", "old-dusk")
    assert main(["restart", "--all", "--apply"]) == 0
    assert town.results() == {
        "alder": "restarted",
        "birch": "not-running",
        "cedar": "restarted",
        "dusk": "left-out",
    }
    assert town.agents["dusk"][0] == "old-dusk"
    assert capsys.readouterr().out.splitlines()[-1] == "2 of 2 agents have a fresh session."


def test_all_restarts_everyone_while_the_others_keep_running(town: Town) -> None:
    assert main(["restart", "--all", "--apply"]) == 0
    assert sorted(town.wire.launched()) == ["alder", "birch", "cedar"]
    assert [len(up) for up in town.up_at_once] == [2, 2, 2]
    assert {sid for sid, _ in town.agents.values()} == {"new-alder", "new-birch", "new-cedar"}


def test_all_stops_when_an_agent_does_not_come_back_and_continues_when_run_again(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.wire.starting = {"alder": "refused"}
    launch = town.wire.launch

    def refusing(argv: list[str]) -> Reply:
        town.wire.starting = {"alder": "refused"}
        return launch(argv)

    town.wire.launch = refusing  # type: ignore[method-assign]
    assert main(["restart", "--all", "--apply"]) == 3
    assert town.results() == {
        "alder": "not-back",
        "birch": "not-reached",
        "cedar": "not-reached",
        "dusk": "left-out",
    }
    assert len({asked["key"] for asked in town.wire.launches}) == 3
    assert "Not finished: alder (not back), cedar (not reached)" in capsys.readouterr().out
    assert town.agents["birch"][0] == "old-birch"

    town.wire.launch = launch  # type: ignore[method-assign]
    assert main(["restart", "--all", "--apply"]) == 0
    assert {sid for sid, _ in town.agents.values()} == {"new-alder", "new-birch", "new-cedar"}
    assert not (town.state / restart_record.NAME).exists()


def interrupt_after(town: Town, stage: str) -> None:
    before = town.wire.before

    def interrupted(argv: list[str]) -> None:
        before(argv)
        if argv[:2] == ["bellhop", stage]:
            town.wire.before = before
            raise KeyboardInterrupt

    town.wire.before = interrupted


def test_an_interrupted_command_run_again_starts_the_agent_that_has_left(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    interrupt_after(town, "send")
    assert main(["restart", "alder", "--apply"]) == 130
    assert "interrupted" in capsys.readouterr().err and "alder" not in town.agents
    assert main(["restart", "alder", "--apply"]) == 0
    assert town.wire.launched() == ["alder"]
    assert town.agents["alder"][0] == "new-alder"
    assert restart_record.open_slots(town.state, time.time()) == []


def test_an_interrupted_all_does_not_restart_the_finished_agents_twice(town: Town) -> None:
    before, sends = town.wire.before, []

    def second(argv: list[str]) -> None:
        before(argv)
        if argv[:2] == ["bellhop", "send"]:
            sends.append(argv[2])
            if len(sends) == 2:
                raise KeyboardInterrupt

    town.wire.before = second
    assert main(["restart", "--all", "--apply"]) == 130
    town.wire.before = before
    assert main(["restart", "--all", "--apply"]) == 0
    assert sorted(town.wire.launched()) == ["alder", "birch", "cedar"]
    assert len(town.agents) == 3


def test_a_tick_starts_the_agent_whose_command_died(town: Town) -> None:
    town.schedule()
    interrupt_after(town, "send")
    assert main(["restart", "alder", "--apply"]) == 130
    assert main(["tick", "--as-clock", "--apply"]) == 0
    assert town.agents["alder"][0] == "new-alder"
    assert main(["tick", "--as-clock", "--apply"]) == 0
    assert town.wire.launched() == ["alder"]


def test_a_daily_restart_due_now_counts_as_done(town: Town) -> None:
    town.schedule(("alder", "restart", 3), ("birch", "restart", 60))
    assert main(["restart", "alder", "--apply"]) == 0
    assert town.journal.fired(town.daily("alder", 3))
    assert main(["tick", "--as-clock", "--apply"]) == 0
    assert town.wire.launched() == ["alder"]


def test_a_daily_restart_later_in_the_day_still_runs(town: Town) -> None:
    town.schedule(("alder", "restart", 60))
    assert main(["restart", "alder", "--apply"]) == 0
    assert not town.journal.fired(town.daily("alder", 60))
    town.schedule(("alder", "restart", 4))
    town.wire.becoming.clear()
    assert main(["tick", "--as-clock", "--apply"]) == 0
    assert town.wire.launched() == ["alder", "alder"]


def test_a_restart_the_clock_has_under_way_is_waited_for_and_reported(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    daily = town.daily("alder", 0)
    town.state.mkdir(parents=True, exist_ok=True)
    held = tick_lock(town.state)
    held.__enter__()

    def clock_finishes() -> None:
        town.sleeping = lambda: None
        town.down("alder")
        town.up("alder", "clock-alder")
        town.journal.finish(daily, "clock-alder")
        held.__exit__(None, None, None)

    town.sleeping = clock_finishes
    assert main(["restart", "alder", "--apply"]) == 0
    printed = capsys.readouterr().out
    assert "The clock is at work; waiting" in printed
    assert "alder: already restarted" in printed
    assert town.wire.launched() == [] and town.agents["alder"][0] == "clock-alder"


def test_an_unfinished_scheduled_restart_is_completed_not_doubled(town: Town) -> None:
    town.schedule(("alder", "restart", -10))
    daily = town.daily("alder", -10)
    town.journal.save(daily, Intent("restart", "old-alder", True, "cb_0123456789ab"))
    assert main(["restart", "alder", "--apply"]) == 0
    assert town.journal.fired(daily)
    assert main(["tick", "--as-clock", "--apply"]) == 0
    assert town.wire.launched() == ["alder"]


def test_a_second_restart_at_the_same_time_is_refused(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.state.mkdir(parents=True, exist_ok=True)
    with lock(town.state / LOCK):
        assert main(["restart", "alder", "--apply"]) == 2
    assert "another restart is running" in capsys.readouterr().err
    assert town.wire.calls == []


@pytest.mark.parametrize("extra", [[], ["--apply"]])
def test_an_unknown_name_is_refused(
    town: Town, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    assert main(["restart", "elm", *extra]) == 2
    assert "refused: elm is not an agent of" in capsys.readouterr().err
    assert town.wire.calls == []


def test_a_named_agent_that_is_not_allowed_is_refused(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["restart", "dusk", "--apply"]) == 2
    assert "dusk is not among the allowed clock_recipients" in capsys.readouterr().err
    assert town.wire.calls == []


def test_a_pause_is_respected_and_named(town: Town, capsys: pytest.CaptureFixture[str]) -> None:
    town.installed.marker.write_text("held")
    assert main(["restart", "--all", "--apply"]) == 2
    assert "refused: starts are still paused (pause marker present)" in capsys.readouterr().err
    assert town.wire.calls == []


def test_a_pause_set_meanwhile_ends_nobody(town: Town, capsys: pytest.CaptureFixture[str]) -> None:
    town.stubborn.update(("alder", "birch", "cedar"))

    def pause() -> None:
        town.installed.marker.write_text("held")

    town.sleeping = pause
    assert main(["restart", "--all", "--apply"]) == 3
    assert town.closed == []
    assert town.results() == {
        "alder": "not-restarted",
        "birch": "not-reached",
        "cedar": "not-reached",
        "dusk": "left-out",
    }
    assert "starts are paused (pause marker present)" in capsys.readouterr().out


@pytest.mark.parametrize("arguments", [["alder"], ["--all"]])
def test_without_apply_nothing_happens(
    town: Town, capsys: pytest.CaptureFixture[str], arguments: list[str]
) -> None:
    assert main(["restart", *arguments]) == 0
    printed = capsys.readouterr().out
    assert "alder" in printed and "This was a preview; nothing was done." in printed
    assert town.wire.calls == [] and not town.state.exists()


def test_the_preview_of_all_shows_groups_and_who_is_left_out(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.down("birch")
    assert main(["restart", "--all", "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["groups"] == [["alder"], ["cedar"]]
    assert {row["agent"]: row["result"] for row in found["agents"]} == {
        "birch": "not running",
        "dusk": "left out",
    }
    assert (found["apply"], found["finished"], found["held"]) == (False, None, None)


def test_json_keeps_progress_off_stdout(town: Town, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["restart", "alder", "--apply", "--json"]) == 0
    printed = capsys.readouterr()
    found = json.loads(printed.out)
    assert found["finished"] is True and found["agents"] == [
        {
            "agent": "alder",
            "result": "restarted",
            "detail": None,
            "earlier_session": "old-alder",
            "session": "new-alder",
            "forced": False,
        }
    ]
    assert "asked to save and exit" in printed.err


def test_it_refuses_without_a_terminal(
    town: Town, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert main(["restart", "alder", "--apply"]) == 2
    assert "standard input is not a terminal" in capsys.readouterr().err
    assert town.wire.calls == []


def test_it_refuses_inside_an_agents_session(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.installed.table[os.getpid()] = Process(town.agents["birch"][1], BEGAN, "python")
    assert main(["restart", "alder", "--apply"]) == 2
    assert (
        "agent birch is not listed under callers in /etc/slimemold/restart.toml; "
        "run it yourself from a terminal" in capsys.readouterr().err
    )


def test_scheduled_work_due_between_groups_is_done(town: Town) -> None:
    town.define("leads/elm")
    config = town.installed.home / ".config/slimemold/config.toml"
    config.write_text(config.read_text().replace('"cedar"]', '"cedar", "dusk"]'))
    policy = town.installed.home.parent / "etc/slimemold/clock.toml"
    policy.write_text(policy.read_text().replace('"cedar"]', '"cedar", "dusk"]'))
    town.schedule(("dusk", "launch", 0))
    assert main(["restart", "--all", "--apply"]) == 0
    assert sorted(town.wire.launched()) == ["alder", "birch", "cedar", "dusk"]


def agent(name: str, group: str) -> Agent:
    return Agent(name, "claude", "m", "high", None, "", group=group)


def test_the_members_of_a_small_group_are_spread_over_the_order() -> None:
    leads = [agent(f"lead-{n}", "leads") for n in range(9)]
    stewards = [agent(f"steward-{n}", "stewards") for n in range(3)]
    order = spread([*leads, *stewards])
    places = [order.index(one.name) for one in stewards]
    assert [place // at_once(len(order)) for place in places] == [0, 2, 3]
    assert sorted(order) == sorted(one.name for one in (*leads, *stewards))


@pytest.mark.parametrize(("count", "size"), [(1, 1), (3, 1), (4, 2), (6, 3), (40, 3)])
def test_never_more_than_half_and_never_more_than_three_at_once(count: int, size: int) -> None:
    assert at_once(count) == size


def test_a_record_an_hour_old_begins_a_new_restart(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    old = Round("a" * 32, 1000, True, {"alder": (10,)})
    assert (
        restart_record.joined(old, journal, 1000 + CONTINUES_FOR - 1, "b" * 32, everyone=True)
        == old
    )
    fresh = restart_record.joined(old, journal, 1000 + CONTINUES_FOR, "b" * 32, everyone=True)
    assert fresh == Round("b" * 32, 1000 + CONTINUES_FOR, True)


def test_a_damaged_record_stops_the_command_and_not_the_clock(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.schedule()
    restart_record.save(town.state, Round("a" * 32, 1000, True))
    (town.state / restart_record.NAME).write_text("{")
    assert main(["restart", "alder", "--apply"]) == 1
    assert "unreadable restart record" in capsys.readouterr().err
    assert main(["tick", "--as-clock", "--apply"]) == 0
    assert '"status": "ignored"' in capsys.readouterr().out


def test_an_expired_or_unbegun_slot_is_not_continued(tmp_path: Path) -> None:
    journal, now = Journal(tmp_path), NOW * 60.0
    asked = Intent("restart", "old", True, "cb_0123456789ab")
    for name, minute in (("late", NOW - 40), ("recent", NOW - 20)):
        journal.save(slot_at(name, minute), asked)
    begun = {"late": (NOW - 40,), "recent": (NOW - 20,), "unbegun": (NOW,)}
    found = restart_record.unfinished(Round("a" * 32, 0, True, begun), journal, now)
    assert [slot.job.agent for slot in found] == ["recent"]


def test_the_log_classes_a_result() -> None:
    assert [outcome_class(raw) for raw in ("restarted", "not-back", "not-running")] == [
        "ok",
        "error",
        "skipped",
    ]
    assert CLOCK == "slimemold-clock"


def test_a_notice_that_arrives_late_still_gets_its_minute(town: Town) -> None:
    town.stubborn.add("alder")

    def arrives_late() -> None:
        if town.passed >= 250:
            town.wire.seen.add("old-alder")

    town.sleeping = arrives_late
    assert main(["restart", "alder", "--apply", "--force"]) == 0
    [event] = town.events("cycle-forced")
    assert event["rung"] == "confirmed" and event["shown_for"] in range(60, 90)


def test_a_restart_the_clock_has_asked_for_is_joined_without_a_second_notice(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.stubborn.add("alder")
    daily = town.daily("alder", 4)
    town.schedule(("alder", "restart", 4))
    asked = Intent("restart", "old-alder", True, "cb_0123456789ab")
    town.journal.save(daily, asked)
    assert main(["restart", "alder", "--apply", "--force-unseen"]) == 0
    assert f"already asked by {daily.key}" in capsys.readouterr().out
    assert "alder" not in town.wire.history and town.journal.fired(daily)
    assert town.wire.launched() == ["alder"]


def test_a_new_session_in_the_same_process_is_not_a_restart(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    def cleared(argv: list[str]) -> None:
        if argv[:2] == ["bellhop", "send"]:
            pid = town.agents["alder"][1]
            town.agents["alder"] = ("other-alder", pid)
            town.wire.running("alder", "other-alder")
            town.write()

    town.wire.before = cleared
    assert main(["restart", "alder", "--apply"]) == 3
    assert "its session changed inside the same process" in capsys.readouterr().out
    assert town.wire.launched() == []


def test_bellhop_failing_for_a_moment_does_not_end_the_wait(town: Town) -> None:
    town.stubborn.add("alder")
    listings = 0
    before = town.wire.before

    def failing(argv: list[str]) -> None:
        nonlocal listings
        before(argv)
        listings += argv[:2] == ["bellhop", "sessions"]
        town.wire.unlisted = argv[:2] == ["bellhop", "sessions"] and listings in (3, 4)
        if listings == 6 and "alder" in town.agents and town.agents["alder"][0] == "old-alder":
            town.down("alder")

    town.wire.before = failing
    assert main(["restart", "alder", "--apply"]) == 0
    assert town.closed == [] and town.agents["alder"][0] == "new-alder"


def test_the_tick_that_finishes_a_restart_counts_the_daily_one_as_done(town: Town) -> None:
    town.schedule(("alder", "restart", 2))
    slot = slot_at("alder", NOW)
    town.journal.save(slot, Intent("restart", "older", True, "cb_0123456789ab"))
    restart_record.save(town.state, Round("a" * 32, NOW * 60, False, {"alder": (NOW,)}))
    assert main(["tick", "--as-clock", "--apply"]) == 0
    assert town.journal.fired(slot) and town.journal.fired(town.daily("alder", 2))
    assert town.wire.launched() == [] and town.agents["alder"][0] == "old-alder"


def test_the_clock_sends_nothing_to_an_agent_under_restart(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    journal.save(slot_at("alder", NOW), Intent("restart", "old", True, "cb_0123456789ab"))
    restart_record.save(tmp_path, Round("a" * 32, NOW * 60, False, {"alder": (NOW,)}))
    assert restart_record.under_way(tmp_path, "alder", NOW * 60)
    assert not restart_record.under_way(tmp_path, "birch", NOW * 60)
    assert not restart_record.under_way(tmp_path, "alder", (NOW + 40) * 60)


def test_all_brings_back_an_agent_an_old_restart_left_down(town: Town) -> None:
    town.down("alder")
    minute = NOW - 120
    town.journal.save(
        slot_at("alder", minute), Intent("restart", "old-alder", True, "cb_0123456789ab")
    )
    restart_record.save(town.state, Round("a" * 32, minute * 60, False, {"alder": (minute,)}))
    assert main(["restart", "--all", "--apply"]) == 0
    assert town.agents["alder"][0] == "new-alder" and len(town.agents) == 3


def test_a_clock_that_never_lets_go_leaves_everyone_alone(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    with tick_lock(town.state):
        assert main(["restart", "--all", "--apply"]) == 3
    printed = capsys.readouterr().out
    assert "The clock is at work; waiting up to 600 seconds for it." in printed
    assert "alder: not reached: the clock was still at work after 600 seconds" in printed
    assert 600 <= town.passed < 700
    assert "send" not in [call[1] for call in town.wire.calls]


def test_a_group_that_takes_too_long_ends_the_command(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.stubborn.update(("alder", "birch", "cedar"))

    def expire() -> None:
        raise TickExpired("it took longer than 25 minutes")

    town.sleeping = expire
    assert main(["restart", "--all", "--apply"]) == 3
    assert "alder: not back: it took longer than 25 minutes" in capsys.readouterr().out
    assert town.closed == [] and len(town.agents) == 3


def test_without_an_admin_list_the_installed_list_decides_and_must_be_there(
    town: Town, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    without_admin_list(town.installed)
    assert main(["restart", "alder", "--apply"]) == 1
    assert "recipients.toml: missing" in capsys.readouterr().err and town.wire.calls == []
    install_list(town.installed.home / ".config/slimemold", tmp_path, "alder")
    assert main(["restart", "--all", "--apply"]) == 0
    assert town.wire.launched() == ["alder"]
    assert town.results()["birch"] == "left-out"


def test_all_leaves_an_agent_alone_that_ended_before_its_turn(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    def other_ends(argv: list[str]) -> None:
        if argv[:2] == ["bellhop", "send"] and "birch" in town.agents and argv[2] == "old-alder":
            town.down("birch")
        town.rung(argv)

    town.wire.before = other_ends
    assert main(["restart", "--all", "--apply"]) == 0
    assert "birch: not running: it ended before its turn" in capsys.readouterr().out
    assert town.wire.launched() == ["alder", "cedar"] and "birch" not in town.agents


def test_an_agent_started_since_an_old_restart_and_stopped_again_is_left_alone(town: Town) -> None:
    town.down("alder")
    minute = NOW - 120
    asked = Intent("restart", "older", True, "cb_0123456789ab")
    town.journal.save(slot_at("alder", minute), asked)
    town.journal.finish(slot_at("alder", minute + 60), "old-alder")
    restart_record.save(town.state, Round("a" * 32, minute * 60, True, {"alder": (minute,)}))
    assert main(["restart", "--all", "--apply"]) == 0
    assert town.results()["alder"] == "not-running" and "alder" not in town.agents


def test_a_pause_set_while_the_clock_is_waited_for_asks_nobody(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    held = tick_lock(town.state)
    held.__enter__()

    def pause_then_let_go() -> None:
        if not town.installed.marker.exists():
            town.installed.marker.write_text("held")
            held.__exit__(None, None, None)

    town.sleeping = pause_then_let_go
    assert main(["restart", "alder", "--apply"]) == 3
    assert "alder: not reached: starts are paused" in capsys.readouterr().out
    assert town.agents["alder"][0] == "old-alder" and town.wire.history == {}


@pytest.mark.parametrize("force", [(), ("--force",), ("--force-unseen",)])
def test_an_agent_that_waits_for_its_provider_is_neither_asked_nor_ended(
    town: Town, capsys: pytest.CaptureFixture[str], force: tuple[str, ...]
) -> None:
    waits(town.installed.home / ".config/slimemold", "alder")
    town.stubborn.add("alder")
    town.wire.seen.add("old-alder")
    assert main(["restart", "alder", "--apply", *force]) == 3
    assert f"alder: not restarted: {WAITS}" in capsys.readouterr().out
    assert main(["restart", "--all", "--apply", *force]) == 0
    assert f"alder: left out: {WAITS}" in capsys.readouterr().out
    assert town.agents["alder"][0] == "old-alder" and town.closed == []
    assert "alder" not in town.wire.history
    assert town.wire.launched() == ["birch", "cedar"]
    assert town.passed < 10


def test_an_agent_whose_provider_goes_out_after_the_notice_is_not_started(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    def goes_out(argv: list[str]) -> None:
        town.rung(argv)
        if argv[:2] == ["bellhop", "send"]:
            waits(town.installed.home / ".config/slimemold", "alder")

    town.wire.before = goes_out
    assert main(["restart", "alder", "--apply"]) == 3
    assert f"alder: not back: {WAITS}" in capsys.readouterr().out
    assert town.wire.launched() == [] and town.passed < 100


def test_a_restart_with_an_unreadable_record_does_nothing_and_names_the_way_out(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    waits(town.installed.home / ".config/slimemold", "alder").joinpath(
        "provider-out.json"
    ).write_text("{")
    assert main(["restart", "--all", "--apply"]) == 1
    assert "or remove it and run `slimemold sync`" in capsys.readouterr().err
    assert town.wire.history == {} and town.wire.launched() == []


def test_a_pause_set_after_the_notice_starts_nobody(town: Town) -> None:
    def pause(argv: list[str]) -> None:
        town.rung(argv)
        if argv[:2] == ["bellhop", "send"]:
            town.installed.marker.write_text("held")

    town.wire.before = pause
    assert main(["restart", "alder", "--apply"]) == 3
    assert town.results() == {"alder": "not-back"} and town.wire.launched() == []


@pytest.mark.parametrize("complies", [True, False])
def test_an_unanswered_ring_does_not_give_the_agent_up(
    town: Town, capsys: pytest.CaptureFixture[str], complies: bool
) -> None:
    def unanswered(argv: list[str]) -> None:
        if argv[:2] == ["bellhop", "send"]:
            if complies and "alder" in town.agents:
                town.down("alder")
            raise subprocess.TimeoutExpired(argv, 12)

    town.wire.before = unanswered
    status = main(["restart", "alder", "--apply"])
    if complies:
        assert status == 0 and town.agents["alder"][0] == "new-alder"
    else:
        assert status == 3 and town.passed >= 270
        assert "may not have reached it" in capsys.readouterr().out


def test_a_changed_session_in_the_same_process_is_not_taken_for_done_later(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.schedule(("birch", "restart", 60))
    cleared = False

    def clear(argv: list[str]) -> None:
        nonlocal cleared
        if argv[:2] == ["bellhop", "send"] and argv[2] == "old-alder" and not cleared:
            cleared = True
            pid = town.agents["alder"][1]
            town.agents["alder"] = ("other-alder", pid)
            town.wire.running("alder", "other-alder")
            town.write()
        else:
            town.rung(argv)

    town.wire.before = clear
    assert main(["restart", "--all", "--apply"]) == 3
    assert town.results()["alder"] == "not-restarted"
    for kind in ("pending", "old-harness"):
        assert list((town.state / kind).iterdir()) == []
    assert main(["tick", "--as-clock", "--apply"]) == 0
    assert main(["restart", "--all", "--apply"]) == 0
    assert town.agents["alder"][0] == "new-alder"


def test_a_history_that_cannot_be_written_is_a_failure(town: Town) -> None:
    (town.state).mkdir(parents=True, exist_ok=True)
    (town.state / HISTORY).write_text("not a database")
    assert main(["restart", "alder", "--apply"]) == 1
    assert town.agents["alder"][0] == "new-alder"


def test_a_named_restart_does_not_end_an_unfinished_all(town: Town) -> None:
    minute = NOW - 1
    town.journal.finish(slot_at("birch", minute), "old-birch")
    restart_record.save(town.state, Round("a" * 32, NOW * 60, True, {"birch": (minute,)}))
    assert main(["restart", "alder", "--apply"]) == 0
    assert (town.state / restart_record.NAME).exists()
    assert main(["restart", "--all", "--apply"]) == 0
    assert town.wire.launched() == ["alder", "cedar"]


GENERATION = CodexGeneration(41, "/run/tmux/fleet:%1", 42, 43)


def test_an_older_restart_stays_on_record_until_its_codex_server_has_gone(
    town: Town, monkeypatch: pytest.MonkeyPatch
) -> None:
    older, gone = slot_at("alder", NOW - 10), slot_at("alder", NOW - 11)
    asked = Intent("restart", "older", True, "cb_0123456789ab")
    town.journal.save(older, replace(asked, generation=GENERATION))
    town.journal.save(gone, asked)
    monkeypatch.setattr(Services, "gone", lambda self, generation: False)
    assert main(["restart", "alder", "--apply"]) == 0
    assert town.agents["alder"][0] == "new-alder"
    assert town.journal.pending(older) is not None and not town.journal.fired(older)
    assert town.journal.fired(gone)


def test_an_older_codex_restart_without_evidence_stays_on_record(
    town: Town, monkeypatch: pytest.MonkeyPatch
) -> None:
    town.wire.codex.add("alder")
    monkeypatch.setattr(Services, "generation", lambda self, agent, sid: GENERATION)
    monkeypatch.setattr(Services, "gone", lambda self, generation: True)
    monkeypatch.setattr(Services, "gone_in_round", lambda self, asked: asked)
    unproven, on_claude = slot_at("alder", NOW - 10), slot_at("alder", NOW - 11)
    asked = Intent("restart", "older", True, "cb_0123456789ab")
    town.journal.save(unproven, asked)
    town.journal.note_harness(on_claude, replace(asked, harness="claude"))
    town.journal.save(on_claude, asked)
    assert main(["restart", "alder", "--apply"]) == 0
    assert town.agents["alder"][0] == "new-alder"
    assert town.journal.pending(unproven) is not None and not town.journal.fired(unproven)
    assert town.journal.fired(on_claude)


@pytest.mark.parametrize("stubborn", [True, False])
def test_a_codex_agent_is_started_once_its_server_has_gone(
    town: Town, monkeypatch: pytest.MonkeyPatch, stubborn: bool
) -> None:
    town.wire.codex.add("alder")
    town.stubborn.update({"alder"} if stubborn else ())
    town.wire.seen.add("old-alder")
    ended: list[float] = []

    def gone(self: Services, generation: CodexGeneration) -> bool:
        if "alder" not in town.agents and not ended:
            ended.append(town.passed)
        return bool(ended) and town.passed >= ended[0] + 15

    monkeypatch.setattr(Services, "generation", lambda self, agent, sid: GENERATION)
    monkeypatch.setattr(Services, "gone", gone)
    monkeypatch.setattr(
        Services, "gone_in_round", lambda self, asked: {g for g in asked if gone(self, g)}
    )
    assert main(["restart", "alder", "--apply", "--force"]) == 0
    assert town.agents["alder"][0] == "new-alder" and town.passed >= ended[0] + 15
    assert town.closed == (["alder"] if stubborn else [])


def test_a_codex_agent_whose_server_stays_is_not_started(
    town: Town, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    town.wire.codex.add("alder")
    monkeypatch.setattr(Services, "generation", lambda self, agent, sid: GENERATION)
    monkeypatch.setattr(Services, "gone", lambda self, generation: False)
    monkeypatch.setattr(Services, "gone_in_round", lambda self, asked: set())
    assert main(["restart", "alder", "--apply"]) == 3
    assert town.wire.launched() == [] and "alder:" in capsys.readouterr().out


def test_a_session_that_exits_while_bellhop_is_asked_is_looked_at_again(town: Town) -> None:
    town.wire.unreachable.add("alder")

    def exits() -> None:
        town.wire.unreachable.discard("alder")
        if town.agents["alder"][0] == "old-alder":
            town.down("alder")

    town.sleeping = exits
    assert main(["restart", "alder", "--apply"]) == 0
    assert town.agents["alder"][0] == "new-alder" and town.wire.launched() == ["alder"]


def test_a_binding_that_stays_unclear_is_reported(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.wire.unreachable.add("alder")
    assert main(["restart", "alder", "--apply"]) == 3
    assert "alder: not restarted: live binding not confirmed" in capsys.readouterr().out
    assert town.wire.history == {} and town.passed == 20


@pytest.mark.parametrize("lost", ["bellhop", "callboard"])
def test_the_first_notice_still_counts_when_a_second_cannot_be_sent(town: Town, lost: str) -> None:
    town.schedule(("birch", "restart", 60))
    town.stubborn.add("alder")
    assert main(["restart", "alder", "--apply"]) == 3
    if lost == "bellhop":
        town.wire.unreachable.add("alder")
        assert main(["restart", "alder", "--apply", "--force"]) == 3
        town.wire.unreachable.clear()
    else:
        route = town.wire.joined.pop("alder")
        assert main(["restart", "alder", "--apply", "--force"]) == 3
        town.wire.joined["alder"] = route
    assert town.agents["alder"][0] == "old-alder"
    town.down("alder")
    assert main(["tick", "--as-clock", "--apply"]) == 0
    assert town.agents["alder"][0] == "new-alder" and town.wire.launched() == ["alder"]


def test_all_brings_back_an_agent_that_obeyed_an_earlier_notice(town: Town) -> None:
    town.stubborn.add("alder")
    assert main(["restart", "alder", "--apply"]) == 3
    town.wire.unreachable.add("alder")
    assert main(["restart", "alder", "--apply", "--force"]) == 3
    town.wire.unreachable.clear()
    town.down("alder")
    assert main(["restart", "--all", "--apply"]) == 0
    assert town.agents["alder"][0] == "new-alder"


def test_an_agent_left_alone_that_exits_is_replaced_before_the_next_group(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.schedule(("dusk", "restart", 60))
    town.stubborn.update(("alder", "cedar"))
    up_when_birch_was_asked: list[bool] = []

    def sleeping() -> None:
        if town.passed > 300 and town.agents.get("alder", ("",))[0] == "old-alder":
            town.down("alder")

    def asked(argv: list[str]) -> None:
        if argv[:3] == ["bellhop", "send", "old-birch"]:
            up_when_birch_was_asked.append("alder" in town.agents)
        town.rung(argv)

    town.sleeping, town.wire.before = sleeping, asked
    assert main(["restart", "--all", "--apply"]) == 3
    printed = capsys.readouterr().out
    assert up_when_birch_was_asked == [True] and town.agents["alder"][0] == "new-alder"
    assert "alder: already restarted: it exited after it was left alone" in printed
    assert printed.splitlines()[-1].startswith(
        "2 of 3 agents have a fresh session. Not finished: cedar"
    )


def test_an_agent_that_leaves_while_another_is_started_is_not_called_running(
    town: Town, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(restart, "at_once", lambda count: 2)
    town.stubborn.add("cedar")
    town.wire.before = lambda argv: (
        town.down("cedar")
        if town.passed >= 270
        and argv[:2] == ["bellhop", "sessions"]
        and town.agents.get("cedar", ("",))[0] == "old-cedar"
        else town.rung(argv)
    )
    assert main(["restart", "--all", "--apply"]) == 0
    assert town.results()["cedar"] == "restarted"


def test_a_tick_asks_nobody_because_of_the_record(town: Town) -> None:
    town.schedule(("birch", "restart", 60))
    town.journal.save(slot_at("alder", NOW), Intent("restart", "old-alder"))
    restart_record.save(town.state, Round("a" * 32, NOW * 60, False, {"alder": (NOW,)}))
    assert main(["tick", "--as-clock", "--apply"]) == 0
    assert town.wire.history == {} and town.agents["alder"][0] == "old-alder"


@pytest.mark.parametrize("words", [[], ["--force"]])
def test_a_pause_ends_the_wait_for_sessions(
    town: Town, capsys: pytest.CaptureFixture[str], words: list[str]
) -> None:
    town.stubborn.add("alder")

    def pause() -> None:
        if town.passed > 30:
            town.installed.marker.write_text("held")

    town.sleeping = pause
    assert main(["restart", "alder", "--apply", *words]) == 3
    assert town.passed < 60 and town.closed == []
    assert (
        "alder: not restarted: starts are paused (pause marker present); it was asked and still "
        "runs, so it was left alone" in capsys.readouterr().out
    )


def test_a_pause_ends_the_wait_before_a_forced_end(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    town.stubborn.add("alder")

    def pause() -> None:
        if town.passed >= 250:
            town.wire.seen.add("old-alder")
        if town.passed > 275:
            town.installed.marker.write_text("held")

    town.sleeping = pause
    assert main(["restart", "alder", "--apply", "--force"]) == 3
    assert 275 < town.passed < 300 and town.closed == []
    assert "it was asked and still runs, so it was left alone" in capsys.readouterr().out


def test_a_pause_ends_the_wait_for_the_clock(
    town: Town, capsys: pytest.CaptureFixture[str]
) -> None:
    def pause() -> None:
        town.installed.marker.write_text("held")

    town.sleeping = pause
    with tick_lock(town.state):
        assert main(["restart", "alder", "--apply"]) == 3
    assert town.passed < 30 and town.wire.history == {}
    assert "alder: not reached: starts are paused" in capsys.readouterr().out


def test_a_session_that_exits_as_the_pause_comes_is_started_after_it(town: Town) -> None:
    town.schedule(("birch", "restart", 60))
    town.stubborn.add("alder")

    def pause() -> None:
        if town.passed > 30 and "alder" in town.agents:
            town.down("alder")
            town.installed.marker.write_text("held")

    town.sleeping = pause
    assert main(["restart", "alder", "--apply"]) == 3
    assert town.results() == {"alder": "not-back"} and town.wire.launched() == []
    town.installed.marker.unlink()
    assert main(["tick", "--as-clock", "--apply"]) == 0
    assert town.agents["alder"][0] == "new-alder" and town.wire.launched() == ["alder"]


def test_restart_records_deferred_start_without_counting_as_failure(
    town: Town, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    orig_reconcile = Dispatch.reconcile

    def fake_reconcile(self: Dispatch, *args: object, **kwargs: object) -> object:
        calls.append(1)
        if len(calls) <= 4:
            raise DeferredStart("usage limit", reason="usage_limit")
        return orig_reconcile(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Dispatch, "reconcile", fake_reconcile)
    town.down("alder")
    assert main(["restart", "alder", "--apply"]) == 0
    # DeferredStart must not trip START_TRIES (3); all 4 deferred tries run before succeeding.
    assert len(calls) >= 5
    assert town.results() == {"alder": "started"}


def test_check_once_records_deferred_not_error_on_deferred_start() -> None:
    logged: list[tuple[Slot, object]] = []
    finished: list[tuple[str, str, str | None]] = []

    class StubDispatch:
        def reconcile(self, *_a: object, **_kw: object) -> object:
            raise DeferredStart("busy", reason="start_in_progress")

    class StubLog:
        def slot(self, slot: Slot, outcome: object) -> None:
            logged.append((slot, outcome))

    class StubGroup:
        dispatch = StubDispatch()
        desk = SimpleNamespace(console=SimpleNamespace(now=lambda: 100.0))
        log = StubLog()

        def finish(self, agent: str, status: str, reason: str | None) -> None:
            finished.append((agent, status, reason))

    slot = Slot(Job("alder", "launch", Cron.parse("* * * * *")), 10)
    work = Work(slot, Intent("launch", None))
    restart.check_once(StubGroup(), work)  # type: ignore[arg-type]
    assert len(logged) == 1
    assert logged[0][1].status == "deferred"  # type: ignore[attr-defined]
    assert finished == [("alder", "not back", "busy")]


def as_agent(town: Town, agent: str, monkeypatch: pytest.MonkeyPatch, *, tty: bool = False) -> None:
    pid = town.agents[agent][1]
    town.installed.table[os.getpid()] = Process(pid, BEGAN, "python")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: tty, fileno=lambda: 0))


@pytest.mark.parametrize(
    ("options", "ending"),
    [
        pytest.param([], None, id="gentle"),
        pytest.param(["--force"], "force", id="force"),
        pytest.param(["--force-unseen"], "force-unseen", id="force-unseen"),
    ],
)
def test_a_listed_agent_restarts_one_other_agent_and_records_caller_and_option(
    town: Town,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    ending: str | None,
) -> None:
    as_agent(town, "cedar", monkeypatch)
    monkeypatch.setattr(service_policy, "installed_restart_callers", lambda: frozenset({"cedar"}))
    if ending is not None:
        town.stubborn.add("alder")
        if ending == "force":
            town.wire.seen.add("old-alder")
    assert main(["restart", "alder", "--apply", *options]) == 0
    assert town.agents["alder"][0] == "new-alder"
    [event] = town.events("restart-request")
    assert event["asked_by"]["agent"] == "cedar"  # type: ignore[index]
    assert event["target"] == "alder"
    assert event["ending"] == ending
    capsys.readouterr()
    assert main(["log", "--state-dir", str(town.state), "--json"]) == 0
    entries = json.loads(capsys.readouterr().out)["entries"]
    row = next(entry for entry in entries if entry["action"] == "restart-request")
    assert row["by"] == "cedar" and row["target"] == "alder" and row["ending"] == ending


def test_a_listed_agent_cannot_restart_all_itself_unlisted_or_while_paused(
    town: Town, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    as_agent(town, "cedar", monkeypatch)
    monkeypatch.setattr(service_policy, "installed_restart_callers", lambda: frozenset({"cedar"}))

    assert main(["restart", "--all", "--apply"]) == 2
    assert "agent cedar may restart one other agent, not --all" in capsys.readouterr().err

    assert main(["restart", "cedar", "--apply"]) == 2
    assert "agent cedar may not restart itself; name another agent" in capsys.readouterr().err

    town.up("dusk", "old-dusk")
    assert main(["restart", "dusk", "--apply"]) == 2
    assert "dusk is not among the allowed clock_recipients" in capsys.readouterr().err

    town.installed.marker.write_text("paused\n")
    assert main(["restart", "alder", "--apply"]) == 2
    assert "starts are still paused" in capsys.readouterr().err
    assert town.agents["alder"][0] == "old-alder"


def test_without_a_grant_an_agent_is_refused_and_cannot_use_a_terminal(
    town: Town, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    expected = (
        "agent cedar is not listed under callers in /etc/slimemold/restart.toml; "
        "run it yourself from a terminal"
    )
    as_agent(town, "cedar", monkeypatch, tty=False)
    assert main(["restart", "alder", "--apply"]) == 2
    assert expected in capsys.readouterr().err

    as_agent(town, "cedar", monkeypatch, tty=True)
    assert main(["restart", "alder", "--apply"]) == 2
    assert expected in capsys.readouterr().err


def test_an_unlisted_agent_with_a_grant_present_is_refused_and_can_still_preview(
    town: Town, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    as_agent(town, "birch", monkeypatch)
    monkeypatch.setattr(service_policy, "installed_restart_callers", lambda: frozenset({"cedar"}))
    assert main(["restart", "alder", "--apply"]) == 2
    assert (
        "agent birch is not listed under callers in /etc/slimemold/restart.toml"
        in capsys.readouterr().err
    )
    assert main(["restart", "alder"]) == 0
    assert "This was a preview; nothing was done." in capsys.readouterr().out


def test_a_broken_grant_refuses_agents_without_blocking_a_person_or_the_clock(
    town: Town, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken() -> frozenset[str]:
        raise ValueError("unknown restart policy keys: extra")

    monkeypatch.setattr(service_policy, "installed_restart_callers", broken)
    as_agent(town, "cedar", monkeypatch)
    assert main(["restart", "alder", "--apply"]) == 2
    err = capsys.readouterr().err
    assert "the restart grant could not be read (unknown restart policy keys: extra)" in err
    assert main(["restart", "alder"]) == 0
    capsys.readouterr()

    town.installed.table[os.getpid()] = Process(1, BEGAN, "python")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True, fileno=lambda: 0))
    assert main(["restart", "alder", "--apply"]) == 0
    assert town.agents["alder"][0] == "new-alder"

    town.schedule(("birch", "restart", 60))
    assert main(["tick", "--as-clock", "--apply"]) == 0


def test_an_unknown_caller_is_refused_separately_from_no_agent(
    town: Town, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    town.installed.table[os.getpid()] = Process(99999, BEGAN, "python")
    monkeypatch.setattr(service_policy, "installed_restart_callers", lambda: frozenset({"cedar"}))
    assert main(["restart", "alder", "--apply"]) == 2
    assert "it could not be established who is calling" in capsys.readouterr().err


def test_a_grant_revoked_while_waiting_on_the_lock_is_refused(
    town: Town, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    as_agent(town, "cedar", monkeypatch)
    answers = iter((frozenset({"cedar"}), frozenset()))
    monkeypatch.setattr(service_policy, "installed_restart_callers", lambda: next(answers))
    assert main(["restart", "alder", "--apply"]) == 2
    assert (
        "agent cedar is not listed under callers in /etc/slimemold/restart.toml"
        in capsys.readouterr().err
    )
    assert town.agents["alder"][0] == "old-alder"


def test_a_second_caller_or_a_caller_under_restart_gets_cycle_busy(
    town: Town, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    as_agent(town, "cedar", monkeypatch)
    monkeypatch.setattr(service_policy, "installed_restart_callers", lambda: frozenset({"cedar"}))
    monkeypatch.setattr(_cmd_common, "CYCLE_LOCK_WAIT", 0.05)
    town.state.mkdir(parents=True, exist_ok=True)
    with lock(town.state / LOCK):
        assert main(["restart", "alder", "--apply"]) == 2
    assert (
        "a cycle command, an attach start or another restart is running; try again in a moment"
        in capsys.readouterr().err
    )


def test_a_side_session_beside_a_listed_agent_is_refused(
    town: Town, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    town.up("cedar-go-1", "side-cedar")
    as_agent(town, "cedar-go-1", monkeypatch)
    monkeypatch.setattr(service_policy, "installed_restart_callers", lambda: frozenset({"cedar"}))
    assert main(["restart", "alder", "--apply"]) == 2
    assert (
        "agent cedar-go-1 is not listed under callers in /etc/slimemold/restart.toml"
        in capsys.readouterr().err
    )
    assert town.agents["alder"][0] == "old-alder"


def test_a_dispatched_worker_is_refused_even_with_a_listed_agent(
    town: Town, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = "spore-0123456789abcdef0123456789abcdef"
    town.up(worker, "worker-sess")
    as_agent(town, worker, monkeypatch)
    monkeypatch.setattr(service_policy, "installed_restart_callers", lambda: frozenset({"cedar"}))
    assert main(["restart", "alder", "--apply"]) == 2
    assert (
        f"agent {worker} is not listed under callers in /etc/slimemold/restart.toml"
        in capsys.readouterr().err
    )
    assert town.agents["alder"][0] == "old-alder"


def test_a_nearer_unlisted_session_below_a_listed_ancestor_is_refused(
    town: Town, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # alder is alphabetically first and listed; worker is nearer in the process chain
    worker = "spore-abcdef0123456789abcdef0123456789"
    town.up(worker, "nested-worker")
    alder_pid = town.agents["alder"][1]
    worker_pid = town.agents[worker][1]
    town.installed.table[worker_pid] = Process(alder_pid, BEGAN, "claude")
    town.installed.table[os.getpid()] = Process(worker_pid, BEGAN, "python")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False, fileno=lambda: 0))
    monkeypatch.setattr(service_policy, "installed_restart_callers", lambda: frozenset({"alder"}))
    assert main(["restart", "birch", "--apply"]) == 2
    assert (
        f"agent {worker} is not listed under callers in /etc/slimemold/restart.toml"
        in capsys.readouterr().err
    )
    assert town.agents["birch"][0] == "old-birch"


def test_a_held_single_target_is_still_named_in_restart_request_and_log(
    town: Town, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    as_agent(town, "cedar", monkeypatch)
    monkeypatch.setattr(service_policy, "installed_restart_callers", lambda: frozenset({"cedar"}))
    monkeypatch.setattr(Services, "provider_hold", lambda self, agent: "provider out")
    assert main(["restart", "alder", "--apply"]) == 3
    [event] = town.events("restart-request")
    assert event["agents"] == [] and event["target"] == "alder"
    assert event["asked_by"]["agent"] == "cedar"  # type: ignore[index]
    capsys.readouterr()
    assert main(["log", "--state-dir", str(town.state), "--json"]) == 0
    entries = json.loads(capsys.readouterr().out)["entries"]
    row = next(entry for entry in entries if entry["action"] == "restart-request")
    assert row["by"] == "cedar" and row["target"] == "alder" and row["ending"] is None
