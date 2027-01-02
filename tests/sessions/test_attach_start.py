import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from datetime import datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fixtures.cycle_wire import answer
from fixtures.provider_fixture import waits
from fixtures.rules_fixture import install_list
from fleet_cycle.test_cycle_cli import Installed, install
from sessions.test_terminal import BEGAN, STARTED, Bound, store
from slimemold.adapters.codex.codex_exit import CodexGeneration
from slimemold.cli import main
from slimemold.commands import sessions as _cmd_sessions
from slimemold.config import service_policy
from slimemold.diagnostics.alerts import lock
from slimemold.fleet_cycle import cycle_record, cycle_request_start, restart_record
from slimemold.fleet_cycle.cycle_record import LOCK, Cycle
from slimemold.fleet_cycle.cycle_record import Asked as CycleAsked
from slimemold.fleet_cycle.cycle_request_start import NAME as REQUESTED
from slimemold.runtime.layout import Engine
from slimemold.runtime.self_exit import Process
from slimemold.runtime.store import NAME as HISTORY
from slimemold.runtime.store import events_after
from slimemold.scheduler.clock_io import DeferredStart, Snapshot
from slimemold.scheduler.journal import Intent, Journal
from slimemold.scheduler.schedule import Cron, Job, Slot
from slimemold.sessions import attach_start, fork_attach, terminal

SOCKET = "/srv/tmux/fleet"
BIRCH: Bound = ("birch", "claude", "0b0b-live", "live", f"-S {SOCKET} birch:%2", 200, None, STARTED)
ALDER: Bound = ("alder", "claude", "new-alder", "live", f"-S {SOCKET} alder:%1", 300, None, STARTED)
PANES = {"%1": "%1 1300 $1 alder", "%2": "%2 1200 $2 birch"}


class Desk:
    def __init__(self, installed: Installed) -> None:
        self.installed = installed
        self.path = installed.home / ".local/state/bellhop/bellhop.sqlite"
        self.bound: list[Bound] = [BIRCH]
        self.execs: list[list[str]] = []
        self.at = 0.0
        self.comes_up = True
        self.while_waiting: Callable[[], None] = lambda: None
        self.timeouts: list[float] = []
        self.causes: dict[str, str] = {"birch": "launch"}
        self.probe_takes = 0.0
        installed.table.update(
            {
                1200: Process(1, BEGAN, "zsh"),
                200: Process(1200, BEGAN, "claude"),
            }
        )
        self.write()

    def write(self) -> None:
        self.path.unlink(missing_ok=True)
        store(self.path, *self.bound)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE bindings ADD COLUMN cause TEXT")
            db.executemany(
                "UPDATE bindings SET cause = ? WHERE agent = ?",
                [(cause, agent) for agent, cause in self.causes.items()],
            )

    def tmux(
        self, argv: Sequence[str], timeout: float = terminal.STATE_TIMEOUT
    ) -> "subprocess.CompletedProcess[str]":
        self.timeouts.append(timeout)
        self.at += self.probe_takes if argv[0] == "tmux" and self.comes_up else 0
        if argv[0] == "hooklinesinker":
            nothing = '{"protocol": 1, "sessions": [], "problems": []}'
            return subprocess.CompletedProcess(list(argv), 0, nothing, "")
        assert list(argv[:5]) == ["tmux", "-S", SOCKET, "list-panes", "-a"]
        live = [bound[0] for bound in self.bound]
        listed = [line for pane, line in PANES.items() if line.split()[-1] in live]
        if argv[-1] == terminal.ATTACHED_FORMAT:
            listed = [f"{line.split()[0]} 0" for line in listed]
        return subprocess.CompletedProcess(list(argv), 0, "\n".join(listed) + "\n", "")

    def launched(self, argv: list[str]) -> None:
        if "--cause" in argv:
            self.causes.setdefault("alder", argv[argv.index("--cause") + 1])
        if argv[:2] == ["bellhop", "launch"] and self.comes_up:
            self.bound.append(ALDER)
            self.installed.table.update(
                {1300: Process(1, BEGAN, "zsh"), 300: Process(1300, BEGAN, "claude")}
            )
            self.write()

    def sleep(self, seconds: float) -> None:
        self.at += seconds
        self.while_waiting()

    def edges(self, history: Path) -> attach_start.Edges:
        return attach_start.Edges(
            say=print,
            note=partial(_cmd_sessions.attach_note, history, time.time),
            now=time.time,
            elapsed=lambda: self.at,
            sleep=self.sleep,
        )


@pytest.fixture
def desk(tmp_path: Path, marker_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Desk:
    installed = install(tmp_path, marker_dir, monkeypatch)
    installed.marker.unlink()
    installed.state.mkdir(parents=True, exist_ok=True)
    for name in ("alder", "birch"):
        folder = installed.home / ".config/slimemold/agents" / name
        folder.mkdir(parents=True)
        (folder / "AGENTS.md").write_text("You are an agent.\n")
        (folder / "agent.toml").write_text('harness = "claude"\nmodel = "m"\neffort = "high"\n')
    found = Desk(installed)
    installed.wire.before = found.launched
    installed.wire.stopped("alder", "0a0a-old")
    installed.wire.running("birch", "0b0b-live")
    monkeypatch.setenv("XDG_STATE_HOME", str(installed.home / ".local/state"))
    monkeypatch.setattr(terminal, "command", found.tmux)
    monkeypatch.setattr(terminal, "processes", lambda timeout=3: dict(installed.table))
    monkeypatch.setattr(os, "execvp", lambda file, argv: found.execs.append([file, *argv]))
    monkeypatch.setattr(_cmd_sessions, "attach_edges", found.edges)
    return found


def attach(desk: Desk, *more: str) -> int:
    config = desk.installed.home / ".config/slimemold/config.toml"
    return main(["attach", *more, "--config", str(config)])


def records(desk: Desk) -> list[Mapping[str, object]]:
    page = events_after(desk.installed.state / HISTORY, 0, "attach-start")
    return [record.entry.body for record in page.records]


def noted(desk: Desk) -> list[tuple[object, object]]:
    return [(body["target"], body["status"]) for body in records(desk)]


def opened(desk: Desk, session: str) -> list[list[str]]:
    return [["tmux", "tmux", "-S", SOCKET, "attach-session", "-t", session]]


PROMPT = (
    "Operator attaching. The operator is attaching to this session from a terminal to talk to "
    "you. Carry on with what you are doing; if you have nothing in flight, wait for the "
    "operator's message and do not end your session in the meantime. Consult your standing "
    "instructions. No task is assigned by this notification."
)


def test_an_agent_that_is_not_running_is_started_once_as_the_clock_and_attached(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    attach(desk, "alder")
    assert desk.execs == opened(desk, "$1")
    wire = desk.installed.wire
    (asked,) = wire.launches
    assert asked["agent"] == "alder" and asked["prompt"] == PROMPT
    cause = re.fullmatch(r"attach ([0-9a-f]{8})", asked["cause"])
    key = re.fullmatch(r"attach:alder:([0-9a-f]{32})", asked["key"])
    assert cause and key and key[1].startswith(cause[1])
    assert wire.waited == [True]
    assert wire.envs[-1]["HOME"] == str(desk.installed.home)
    assert capsys.readouterr().out == (
        "slimemold attach: alder is not running; starting it and attaching once it is ready "
        "(up to 150 seconds)\n"
    )
    assert noted(desk) == [("alder", "requested"), ("alder", "running")]
    assert {body["cause"] for body in records(desk)} == {asked["cause"]}


def test_an_agent_with_a_live_session_is_attached_without_a_start(desk: Desk) -> None:
    attach(desk, "birch")
    assert desk.execs == opened(desk, "$2")
    assert desk.installed.wire.calls == []
    assert not (desk.installed.state / HISTORY).exists()


def unreachable(desk: Desk) -> None:
    desk.installed.wire.running("alder", "elsewhere")
    desk.installed.wire.unreachable.add("alder")


def stray(desk: Desk) -> None:
    desk.installed.wire.agents["alder"] = None
    desk.installed.wire.stray["alder"] = "unbound"


@pytest.mark.parametrize(
    ("unclear", "shown"),
    [
        (lambda desk: desk.installed.wire.bound("alder", "starting", "harness"), "unresolved"),
        (lambda desk: desk.installed.wire.bound("alder", "failed", "stopped"), "unresolved"),
        (unreachable, "live binding not confirmed reachable"),
        (stray, "inconsistent session binding"),
    ],
)
def test_an_unclear_binding_is_not_started_and_says_what_to_do(
    desk: Desk,
    capsys: pytest.CaptureFixture[str],
    unclear: Callable[[Desk], None],
    shown: str,
) -> None:
    unclear(desk)
    assert attach(desk, "alder") == attach_start.REFUSED
    err = capsys.readouterr().err
    assert err.startswith(
        f"slimemold attach: alder was not started: its Bellhop binding is unclear ({shown}"
    )
    assert 'as "If an agent stays unclear" in docs/user/pausing-and-stopping.md describes' in err
    assert desk.installed.wire.launches == [] and desk.execs == []


def test_bellhop_that_cannot_be_asked_starts_nothing(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.installed.wire.unlisted = True
    assert attach(desk, "alder") == attach_start.REFUSED
    assert "alder was not started: Bellhop could not be asked about it (" in capsys.readouterr().err
    assert desk.installed.wire.launches == []


def test_a_session_someone_else_started_meanwhile_is_attached_without_a_second_start(
    desk: Desk,
) -> None:
    desk.installed.wire.running("alder", "new-alder")
    desk.while_waiting = lambda: desk.launched(["bellhop", "launch"])
    attach(desk, "alder")
    assert desk.installed.wire.launches == []
    assert desk.execs == opened(desk, "$1")


@pytest.mark.parametrize("waiting", [(), ("alder",)])
def test_a_running_session_that_never_becomes_attachable_times_out_without_a_start(
    desk: Desk, capsys: pytest.CaptureFixture[str], waiting: tuple[str, ...]
) -> None:
    waits(desk.installed.home / ".config/slimemold", *waiting)
    desk.installed.wire.running("alder", "new-alder")
    assert attach(desk, "alder") == attach_start.TIMED_OUT
    assert capsys.readouterr().err == (
        "slimemold attach: alder: running, but not attachable within 150 seconds; "
        "see slimemold sessions\n"
    )
    assert desk.installed.wire.launches == [] and desk.execs == []


def test_a_launch_that_failed_before_the_session_was_ready_is_started_again(
    desk: Desk,
) -> None:
    desk.installed.wire.bound(
        "alder", "failed", "start failed: the agent's tmux pane closed before it was ready"
    )
    attach(desk, "alder")
    assert desk.installed.wire.launched() == ["alder"]
    assert desk.execs == opened(desk, "$1")


def test_paused_starts_refuse_with_the_start_check_status(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.installed.marker.write_text("held")
    assert attach(desk, "alder") == attach_start.PAUSED
    assert capsys.readouterr().err == (
        "slimemold attach: alder was not started: starts are still paused (pause marker "
        "present); lift the pause first\n"
    )
    assert desk.installed.wire.calls == []
    assert not (desk.installed.state / HISTORY).exists()


def test_a_pause_that_cannot_be_checked_refuses_with_the_start_check_status(
    desk: Desk, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = service_policy.StartDecision("unavailable", "cannot check pause marker: no access")
    monkeypatch.setattr(service_policy, "pause_decision", lambda marker: unknown)
    assert attach(desk, "alder") == attach_start.UNAVAILABLE
    assert capsys.readouterr().err == (
        "slimemold attach: alder was not started: the pause could not be checked (cannot check "
        "pause marker: no access); repair that first\n"
    )
    assert desk.installed.wire.calls == []


def test_a_clock_policy_that_cannot_be_read_refuses_with_the_start_check_status(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    (desk.installed.home.parent / "etc/slimemold/clock.toml").unlink()
    assert attach(desk, "alder") == attach_start.UNAVAILABLE
    assert capsys.readouterr().err.startswith(
        "slimemold attach: alder was not started: the clock policy could not be read ("
    )
    assert desk.installed.wire.calls == []


def test_a_start_the_launchers_start_check_refuses_ends_as_a_failed_launch(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.installed.wire.starting["alder"] = "refused"
    desk.comes_up = False
    assert attach(desk, "alder") == attach_start.FAILED
    reason = (
        "bellhop launch: cannot launch 'alder': start failed: tmux new-session failed: no space"
    )
    assert capsys.readouterr().err == f"slimemold attach: alder: the start failed: {reason}\n"
    assert desk.installed.wire.launched() == ["alder"] and desk.execs == []
    assert noted(desk) == [("alder", "requested"), ("alder", "failed")]
    assert records(desk)[-1]["reason"] == reason


def test_a_session_that_never_becomes_attachable_times_out_and_is_left_running(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.comes_up = False
    assert attach(desk, "alder") == attach_start.TIMED_OUT
    assert capsys.readouterr().err == (
        "slimemold attach: alder: not attachable within 150 seconds; it may still be "
        "starting: see slimemold sessions\n"
    )
    assert desk.at == attach_start.WAIT
    assert desk.installed.wire.launched() == ["alder"] and desk.execs == []
    assert noted(desk) == [("alder", "requested"), ("alder", "timed-out")]
    assert records(desk)[-1]["reason"] == "not attachable within 150 seconds"


def test_a_start_request_without_a_clear_reply_is_still_waited_for(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.installed.wire.starting["alder"] = "reply lost"
    attach(desk, "alder")
    assert desk.execs == opened(desk, "$1")
    assert capsys.readouterr().out.splitlines()[-1] == (
        "slimemold attach: no clear reply to the start request (bellhop launch timed out; "
        "outcome unknown); waiting"
    )
    assert noted(desk) == [("alder", "requested"), ("alder", "running")]


def test_a_launch_that_stalls_uses_up_the_wait_and_says_why(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.installed.wire.starting["alder"] = "stalls"
    desk.comes_up = False
    desk.installed.wire.took = desk.sleep
    assert attach(desk, "alder") == attach_start.TIMED_OUT
    assert desk.at == attach_start.WAIT
    assert records(desk)[-1]["reason"] == (
        "not attachable within 150 seconds after no clear reply to the start request "
        "(bellhop launch timed out; outcome unknown)"
    )
    assert "it may still be starting" in capsys.readouterr().err


def test_an_interrupt_during_the_wait_says_the_start_was_requested(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.comes_up = False

    def interrupted() -> None:
        raise KeyboardInterrupt

    desk.while_waiting = interrupted
    assert attach(desk, "alder") == attach_start.INTERRUPTED
    assert capsys.readouterr().err == (
        "slimemold attach: alder: interrupted; the start was requested, so the session may "
        "still come up: see slimemold sessions\n"
    )
    assert noted(desk) == [("alder", "requested"), ("alder", "interrupted")]
    assert desk.execs == []


def test_an_interrupt_before_the_request_starts_nothing(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(argv: list[str]) -> None:
        if argv[:2] == ["bellhop", "agents"]:
            raise KeyboardInterrupt

    desk.installed.wire.before = interrupted
    assert attach(desk, "alder") == attach_start.INTERRUPTED
    assert capsys.readouterr().err == (
        "slimemold attach: alder was not started: interrupted before anything was started\n"
    )
    assert desk.installed.wire.launches == []


def test_a_history_that_cannot_be_written_does_not_stop_the_start(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    (desk.installed.state / HISTORY).mkdir()
    attach(desk, "alder")
    assert desk.execs == opened(desk, "$1")
    assert "slimemold attach: the run history was not written: " in capsys.readouterr().err


def test_no_terminal_means_no_start(
    desk: Desk, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert attach(desk, "alder") == attach_start.REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: alder was not started: standard input is not a terminal; run it "
        "yourself from one\n"
    )
    assert desk.installed.wire.calls == []


def test_a_start_from_inside_an_agents_session_is_refused(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.installed.table[os.getpid()] = Process(200, BEGAN, "python")
    assert attach(desk, "alder") == attach_start.REFUSED
    assert "started from inside an agent's session (birch)" in capsys.readouterr().err
    assert desk.installed.wire.calls == []


def allow(desk: Desk, configured: str, installed: str) -> None:
    desk.installed.config(configured)
    policy = desk.installed.home.parent / "etc/slimemold/clock.toml"
    _, marker = policy.read_text().split("\n", 1)
    policy.write_text(f"clock_recipients = {installed}\n{marker}")


UNLISTED = [
    ('["birch"]', '["alder", "birch"]'),
    ('["alder", "birch"]', '["birch"]'),
    ('["alder"]', '["birch"]'),
    ("[]", '["birch"]'),
]


@pytest.mark.parametrize(("configured", "installed"), UNLISTED)
def test_an_agent_the_clock_may_not_message_is_started_as_the_clock(
    desk: Desk, configured: str, installed: str
) -> None:
    allow(desk, configured, installed)
    attach(desk, "alder")
    assert desk.execs == opened(desk, "$1")
    assert [asked["agent"] for asked in desk.installed.wire.launches] == ["alder"]
    (launch,) = [call for call in desk.installed.wire.calls if call[:2] == ["bellhop", "launch"]]
    assert launch[launch.index("--from") + 1] == "slimemold-clock"
    assert noted(desk) == [("alder", "requested"), ("alder", "running")]


def test_an_agent_only_another_config_names_is_not_started(
    desk: Desk, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.installed.config('["alder", "birch", "cedar"]')
    config = desk.installed.home / ".config/slimemold/config.toml"
    other = tmp_path / "other"
    shutil.copytree(config.parent / "agents/alder", other / "agents/cedar")
    shutil.copy(config, other)
    assert main(["attach", "cedar", "--config", str(other / "config.toml")]) == attach_start.REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: cedar was not started: it is not an agent of the clock's own sync "
        f"config, {config}\n"
    )
    assert desk.installed.wire.calls == []
    assert not (desk.installed.state / HISTORY).exists()


def test_a_sync_config_for_another_bellhop_starts_nothing(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    config = desk.installed.home / ".config/slimemold/config.toml"
    config.write_text(config.read_text().replace("../bellhop/", "../other-bellhop/"))
    assert attach(desk, "alder") == attach_start.REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: alder was not started: bellhop_config does not match the current "
        "bellhop instance\n"
    )
    assert desk.installed.wire.calls == []


def test_a_running_cycle_command_holds_the_start(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    with lock(desk.installed.state / LOCK):
        assert attach(desk, "alder") == attach_start.REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: alder was not started: a cycle command, another attach start "
        "or a restart is running; try again in a moment\n"
    )
    assert desk.installed.wire.calls == []


def test_the_clocks_start_after_a_requested_shutdown_holds_the_start(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    (desk.installed.state / REQUESTED).write_text("{}\n")
    assert attach(desk, "alder") == attach_start.REFUSED
    assert "the clock is starting the fleet after a shutdown on request" in capsys.readouterr().err
    assert desk.installed.wire.calls == []


def test_a_second_attach_while_the_first_waits_starts_nothing(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.comes_up = False
    second: list[int] = []

    def again() -> None:
        if not second:
            second.append(attach(desk, "alder"))
            desk.comes_up = True
            desk.launched(["bellhop", "launch"])

    desk.while_waiting = again
    attach(desk, "alder")
    assert second == [attach_start.REFUSED]
    assert desk.installed.wire.launched() == ["alder"]
    assert desk.execs == opened(desk, "$1")
    assert "another attach start or a restart is running" in capsys.readouterr().err


def schedule(desk: Desk, row: str) -> None:
    path = desk.installed.home / ".config/slimemold/jobs.schedule"
    path.write_text(row + "\n")
    config = desk.installed.home / ".config/slimemold/config.toml"
    config.write_text(f'schedule_file = "jobs.schedule"\n{config.read_text()}')


def minute_now() -> str:
    now = datetime.fromtimestamp(time.time())
    return f"{now.minute} {now.hour} * * *"


@pytest.mark.parametrize("action", ["launch", "restart"])
def test_a_start_the_clock_has_due_now_holds_the_start(
    desk: Desk, capsys: pytest.CaptureFixture[str], action: str
) -> None:
    schedule(desk, f'{{"agent":"alder","action":"{action}","cron":"{minute_now()}"}}')
    assert attach(desk, "alder") == attach_start.REFUSED
    assert f"the clock's scheduled {action} alder__" in capsys.readouterr().err
    assert desk.installed.wire.launches == []


@pytest.mark.parametrize(("configured", "installed"), UNLISTED)
def test_a_due_start_the_clock_may_not_make_does_not_hold_the_start(
    desk: Desk, configured: str, installed: str
) -> None:
    allow(desk, configured, installed)
    schedule(desk, f'{{"agent":"alder","action":"launch","cron":"{minute_now()}"}}')
    attach(desk, "alder")
    assert desk.execs == opened(desk, "$1")
    assert noted(desk) == [("alder", "requested"), ("alder", "running")]


GENERATION = CodexGeneration(server=11, pane="%9", pane_pid=12, terminal=13)


def pending_restart(desk: Desk, generation: CodexGeneration | None) -> None:
    pending = desk.installed.state / "pending/alder__20270115-0300.json"
    pending.parent.mkdir()
    intent = Intent("restart", "0a0a-old", message="cb_00000000000a", generation=generation)
    pending.write_text(intent.encode())


def test_a_restart_whose_old_session_is_not_confirmed_gone_holds_the_start(
    desk: Desk, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pending_restart(desk, GENERATION)
    monkeypatch.setattr(
        "slimemold.scheduler.clock_io.teardown_complete", lambda env, generation: False
    )
    assert attach(desk, "alder") == attach_start.REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: alder was not started: the clock's earlier restart of it has not "
        "finished: its old session is not confirmed gone\n"
    )
    assert desk.installed.wire.launches == []


def test_a_restart_left_on_record_whose_old_session_is_gone_does_not_hold_the_start(
    desk: Desk,
) -> None:
    pending_restart(desk, None)
    attach(desk, "alder")
    assert desk.installed.wire.launched() == ["alder"]
    assert desk.execs == opened(desk, "$1")


def test_the_menu_offers_an_agent_that_is_not_running_last_and_starts_it_on_yes(
    desk: Desk, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter(["2", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    attach(desk)
    lines = capsys.readouterr().out.splitlines()
    assert lines[1].split()[1:2] == ["birch"]
    assert lines[2].split()[1:] == ["alder", "claude", "not", "running", "start", "managed"]
    assert desk.installed.wire.launched() == ["alder"]
    assert desk.execs == opened(desk, "$1")


def test_the_menu_starts_nothing_without_a_yes(
    desk: Desk, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter(["2", ""])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert attach(desk) == 1
    assert capsys.readouterr().err.endswith("slimemold attach: alder was not started\n")
    assert desk.installed.wire.calls == [] and desk.execs == []


def test_a_shell_reading_another_bellhop_store_is_refused_before_anything_starts(
    desk: Desk, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other-state"
    store(other / "bellhop/bellhop.sqlite", BIRCH)
    monkeypatch.setenv("XDG_STATE_HOME", str(other))
    assert attach(desk, "alder") == attach_start.REFUSED
    clocks = desk.installed.home / ".local/state/bellhop/bellhop.sqlite"
    assert capsys.readouterr().err == (
        "slimemold attach: alder was not started: this shell reads Bellhop's sessions from "
        f"{other / 'bellhop/bellhop.sqlite'}, but the clock starts agents through {clocks}; "
        "run attach without a different HOME or XDG_STATE_HOME\n"
    )
    assert desk.installed.wire.calls == [] and desk.execs == []


def pane_appears_at(desk: Desk, at: float) -> None:
    desk.comes_up = False
    desk.probe_takes = 2

    def appears() -> None:
        if desk.at >= at and not desk.comes_up:
            desk.comes_up = True
            desk.launched(["bellhop", "launch"])

    desk.while_waiting = appears


def test_a_pane_verified_before_the_limit_is_attached(desk: Desk) -> None:
    pane_appears_at(desk, 145)
    attach(desk, "alder")
    assert (desk.at, desk.execs, noted(desk)[-1]) == (147, opened(desk, "$1"), ("alder", "running"))


def test_a_pane_verified_only_after_the_limit_is_neither_attached_nor_recorded_running(
    desk: Desk,
) -> None:
    pane_appears_at(desk, 149)
    assert attach(desk, "alder") == attach_start.TIMED_OUT
    assert desk.execs == []
    assert noted(desk) == [("alder", "requested"), ("alder", "timed-out")]


def test_each_readiness_probe_gets_only_the_time_left(desk: Desk) -> None:
    pane_appears_at(desk, 149)
    desk.probe_takes = 0
    attach(desk, "alder")
    assert desk.execs == opened(desk, "$1")
    assert desk.timeouts[-1] == 1


def test_a_session_someone_else_started_first_gets_a_true_prompt_and_is_recorded_as_found(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = desk.installed.wire
    forwarded: list[str] = []
    launch = wire.launch

    def sent_when_live(argv: list[str]) -> "subprocess.CompletedProcess[str]":
        current = wire.agents[argv[2]]
        if current and current["state"] == "live":
            forwarded.append(argv[argv.index("--prompt") + 1])
            return answer(argv, {"status": "ok", "message": None})
        return launch(argv)

    def another_start(argv: list[str]) -> None:
        if argv[:2] == ["bellhop", "launch"]:
            wire.running("alder", "new-alder", "scheduled fixture wake")
            desk.causes["alder"] = "scheduled fixture wake"
            desk.launched(argv)

    monkeypatch.setattr(wire, "launch", sent_when_live)
    wire.before = another_start
    attach(desk, "alder")
    assert desk.execs == opened(desk, "$1")
    assert forwarded == [PROMPT]
    assert noted(desk) == [("alder", "requested"), ("alder", "found-running")]
    assert records(desk)[-1]["found_cause"] == "scheduled fixture wake"
    assert wire.calls[-1][:2] == ["bellhop", "launch"]


def test_the_record_comes_from_the_read_that_verified_the_pane_attached_to(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    def another_start(argv: list[str]) -> None:
        if argv[:2] == ["bellhop", "launch"]:
            desk.causes["alder"] = "scheduled fixture wake"
            desk.launched(argv)

    def replaced_once_verified(timeout: float = 3) -> dict[int, Process]:
        table = dict(desk.installed.table)
        if desk.causes.get("alder") == "scheduled fixture wake":
            desk.causes["alder"] = "later fixture wake"
            desk.write()
        return table

    desk.installed.wire.before = another_start
    monkeypatch.setattr(terminal, "processes", replaced_once_verified)
    attach(desk, "alder")
    assert desk.execs == opened(desk, "$1")
    assert noted(desk)[-1] == ("alder", "found-running")
    assert records(desk)[-1]["found_cause"] == "scheduled fixture wake"


def test_every_read_gets_only_the_time_left_and_none_starts_without_any(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane_appears_at(desk, 149)
    desk.probe_takes = 0
    reads: list[tuple[str, float, float]] = []

    def tmux(
        argv: Sequence[str], timeout: float = terminal.STATE_TIMEOUT
    ) -> "subprocess.CompletedProcess[str]":
        if desk.comes_up:
            reads.append(("tmux", desk.at, timeout))
            desk.at += min(0.75, timeout)
        return desk.tmux(argv)

    def processes(timeout: float = 3) -> dict[int, Process]:
        if desk.comes_up:
            reads.append(("ps", desk.at, timeout))
            desk.at += min(0.75, timeout)
            if timeout < 0.75:
                raise subprocess.TimeoutExpired("ps", timeout)
        return dict(desk.installed.table)

    monkeypatch.setattr(terminal, "command", tmux)
    monkeypatch.setattr(terminal, "processes", processes)
    assert attach(desk, "alder") == attach_start.TIMED_OUT
    assert noted(desk)[-1] == ("alder", "timed-out")
    assert reads == [("tmux", 149, 1), ("ps", 149.75, 0.25)]
    assert desk.at == 150


def test_nothing_is_asked_of_bellhop_between_verifying_the_pane_and_attaching(
    desk: Desk,
) -> None:
    pane_appears_at(desk, 149)
    desk.probe_takes = 0
    wire = desk.installed.wire
    previous = wire.before
    after: list[list[str]] = []

    def slow(argv: list[str]) -> None:
        previous(argv)
        if desk.comes_up and argv[:2] != ["bellhop", "launch"]:
            after.append(argv)
            desk.at += 3

    wire.before = slow
    attach(desk, "alder")
    assert (desk.execs, after, desk.at) == (opened(desk, "$1"), [], 149)


@pytest.mark.parametrize("listed", ["alder", "birch"])
def test_a_due_start_holds_attach_by_the_installed_list_not_the_config_key(
    desk: Desk, tmp_path: Path, capsys: pytest.CaptureFixture[str], listed: str
) -> None:
    wrong = '["birch"]' if listed == "alder" else '["alder"]'
    allow(desk, wrong, '["alder", "birch"]')
    install_list(desk.installed.home / ".config/slimemold", tmp_path, listed)
    schedule(desk, f'{{"agent":"alder","action":"launch","cron":"{minute_now()}"}}')
    held = attach(desk, "alder") == attach_start.REFUSED
    assert held == (listed == "alder")
    assert ("is due now; let the clock start it" in capsys.readouterr().err) == held
    assert bool(desk.installed.wire.launches) != held


def test_a_damaged_list_refuses_an_attach_start_and_says_how_to_repair_it(
    desk: Desk, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = desk.installed.home / ".config/slimemold"
    install_list(directory, tmp_path, "alder").write_text("clock_recipients = []\n")
    assert attach(desk, "alder") == attach_start.REFUSED
    err = capsys.readouterr().err
    assert "was not started: recipients.toml: expected only clock_recipients" in err
    assert "--overwrite-rules" in err
    assert desk.installed.wire.launches == []


@pytest.mark.parametrize(
    ("listed", "error"),
    [("alder", "is due now"), ("birch", ""), (None, "was not started: recipients.toml: missing")],
)
def test_without_an_admin_list_attach_follows_the_installed_list_alone(
    desk: Desk,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    listed: str | None,
    error: str,
) -> None:
    allow(desk, '["alder", "birch"]', '["alder"]')
    policy = desk.installed.home.parent / "etc/slimemold/clock.toml"
    policy.write_text(f"pause_marker = {json.dumps(str(desk.installed.marker))}\n")
    if listed is not None:
        install_list(desk.installed.home / ".config/slimemold", tmp_path, listed)
    schedule(desk, f'{{"agent":"alder","action":"launch","cron":"{minute_now()}"}}')
    held = attach(desk, "alder") == attach_start.REFUSED
    assert held == bool(error)
    assert error in capsys.readouterr().err
    assert bool(desk.installed.wire.launches) != held


def test_an_unfinished_restart_of_the_agent_holds_the_start(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    minute = int(time.time() // 60)
    asked = Intent("restart", "0a0a-old", True, "cb_0123456789ab")
    Journal(desk.installed.state).save(restart_record.slot_at("alder", minute), asked)
    restart_record.save(
        desk.installed.state,
        restart_record.Round("a" * 32, minute * 60, False, {"alder": (minute,)}),
    )
    assert attach(desk, "alder") == attach_start.REFUSED
    assert "an interrupted `slimemold restart` of it is not finished" in capsys.readouterr().err
    assert desk.installed.wire.launched() == []


FORKED = terminal.Opened((SOCKET, "=fork-birch-1"), "Fork of birch.", "/fixture/bin/tmux")
Asked = tuple[str, fork_attach.Tools, fork_attach.Edges, Callable[[], object], bool]


@pytest.fixture
def forked(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> list[Asked]:
    asked: list[Asked] = []

    def open_fork(
        agent: str,
        tools: fork_attach.Tools,
        edges: fork_attach.Edges,
        look: Callable[[], object],
        *,
        new: bool,
    ) -> terminal.Opened:
        asked.append((agent, tools, edges, look, new))
        return FORKED

    def stub_original(
        agent: str, _config: Path, *, engines: tuple[Engine, ...] = ()
    ) -> fork_attach.Original:
        return fork_attach.Original(
            agent,
            "claude-opus-5-6",
            "high",
            desk.installed.home / f"{agent}.md",
            desk.installed.home,
            engines=engines,
        )

    monkeypatch.setattr(fork_attach, "original", stub_original)
    monkeypatch.setattr(fork_attach, "open_fork", open_fork)
    return asked


@pytest.fixture
def looking(forked: list[Asked], monkeypatch: pytest.MonkeyPatch) -> None:
    returned = fork_attach.open_fork

    def open_fork(*args: Any, **more: Any) -> terminal.Opened:
        args[3]()
        return returned(*args, **more)

    monkeypatch.setattr(fork_attach, "open_fork", open_fork)


def test_a_fork_is_attached_with_the_line_that_describes_it(
    desk: Desk, forked: list[Asked], capsys: pytest.CaptureFixture[str]
) -> None:
    main(["attach", "birch", "--fork", "--new"])

    place = ["-S", SOCKET, "attach-session", "-t", "=fork-birch-1", "-E"]
    said = [";", "display-message", "-d", terminal.LINE_MILLISECONDS, "Fork of birch."]
    assert desk.execs == [["/fixture/bin/tmux", "tmux", *place, *said]]
    assert capsys.readouterr().out == "Fork of birch.\n"
    [(agent, tools, edges, look, new)] = forked
    loaded = look()
    assert isinstance(loaded, fork_attach.Original)
    assert (agent, loaded.agent, new) == ("birch", "birch", True)
    assert loaded.engines and loaded.engines[0].harness == "claude"
    home = desk.installed.home
    assert tools == fork_attach.Tools(
        "rl",
        home / ".local/share/ringleader/verified-targets.json",
        home / ".config/slimemold/launcher.toml",
    )
    assert (edges.account, edges.env["HOME"]) == (home, str(home))
    assert "XDG_STATE_HOME" not in edges.env


@pytest.mark.parametrize(
    ("xdg_value", "expected_verified"),
    [
        (None, lambda home: home / ".local/share/ringleader/verified-targets.json"),
        ("", lambda home: home / ".local/share/ringleader/verified-targets.json"),
        (
            "/custom/xdg-data",
            lambda _home: Path("/custom/xdg-data/ringleader/verified-targets.json"),
        ),
        ("rel/xdg-data", lambda _home: Path("rel/xdg-data/ringleader/verified-targets.json")),
    ],
    ids=["unset", "empty", "absolute", "relative"],
)
def test_fork_attached_forwards_only_xdg_data_home_and_codex_sqlite_home(
    desk: Desk,
    forked: list[Asked],
    monkeypatch: pytest.MonkeyPatch,
    xdg_value: str | None,
    expected_verified: Callable[[Path], Path],
) -> None:
    if xdg_value is None:
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_DATA_HOME", xdg_value)
    monkeypatch.setenv("CODEX_SQLITE_HOME", "/custom/codex-db")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/ignored/config")
    monkeypatch.setenv("UNRELATED_CALLER_VAR", "ignored")

    main(["attach", "birch", "--fork"])

    [(_agent, tools, edges, _look, _new)] = forked
    assert tools.verified == expected_verified(desk.installed.home)
    if xdg_value is None:
        assert "XDG_DATA_HOME" not in edges.env
    else:
        assert edges.env["XDG_DATA_HOME"] == xdg_value
    assert edges.env["CODEX_SQLITE_HOME"] == "/custom/codex-db"
    assert "XDG_CONFIG_HOME" not in edges.env
    assert "UNRELATED_CALLER_VAR" not in edges.env


@pytest.mark.parametrize("held", ["paused", "no terminal", "an agent's session"])
@pytest.mark.usefixtures("looking")
def test_a_new_fork_is_held_as_a_start_is(
    desk: Desk,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    held: str,
) -> None:
    match held:
        case "paused":
            desk.installed.marker.write_text("held")
        case "no terminal":
            monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
        case _:
            desk.installed.table[os.getpid()] = Process(200, BEGAN, "python")

    code = main(["attach", "birch", "--fork"])

    assert code == (attach_start.PAUSED if held == "paused" else attach_start.REFUSED)
    assert capsys.readouterr().err.startswith("slimemold attach: no fork of birch: ")
    assert desk.execs == []


@pytest.mark.usefixtures("looking")
def test_only_a_configured_agent_is_forked_by_name(
    desk: Desk, forked: list[Asked], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["attach", "nobody", "--fork"]) == attach_start.REFUSED
    assert "it is not a configured agent" in capsys.readouterr().err
    assert forked == []


def test_the_way_back_to_a_fork_does_not_ask_about_the_original(
    desk: Desk, forked: list[Asked], monkeypatch: pytest.MonkeyPatch
) -> None:
    def moved(
        agent: str, config: Path, *, engines: tuple[Engine, ...] = ()
    ) -> fork_attach.Original:
        raise attach_start.Stop(attach_start.REFUSED, "it runs on pi")

    monkeypatch.setattr(fork_attach, "original", moved)
    desk.installed.marker.write_text("held")

    main(["attach", "birch", "--fork"])

    assert len(desk.execs) == 1


@pytest.mark.parametrize(
    "options", [("--fork",), ("birch", "--new"), ("birch", "--fork", "--config", "/fixture")]
)
def test_fork_options_that_do_not_fit_together_are_refused(
    desk: Desk, forked: list[Asked], options: tuple[str, ...]
) -> None:
    assert main(["attach", *options]) == 2
    assert forked == []


def test_a_fork_opens_on_the_tmux_server_bellhop_recorded(desk: Desk) -> None:
    env = {"XDG_STATE_HOME": str(desk.installed.home / ".local/state")}
    assert fork_attach.original_socket("birch", env) == Path(SOCKET)

    with pytest.raises(attach_start.Stop, match="start it with `slimemold attach alder`"):
        fork_attach.original_socket("alder", env)
    desk.bound = [(*BIRCH[:4], None, *BIRCH[5:])]
    desk.write()
    with pytest.raises(attach_start.Stop, match="slimemold restart birch --apply"):
        fork_attach.original_socket("birch", env)


def test_attach_starts_a_stopped_agent_during_an_unissued_only_idle_restart_window(
    desk: Desk,
) -> None:
    row = {
        "agent": "alder",
        "action": "restart",
        "cron": minute_now(),
        "only_idle": True,
    }
    schedule(desk, json.dumps(row))
    attach(desk, "alder")
    assert desk.execs == opened(desk, "$1")
    assert noted(desk) == [("alder", "requested"), ("alder", "running")]


def test_attach_still_refuses_when_an_only_idle_restart_notice_was_issued(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.fromtimestamp(time.time())
    cron = f"{now.minute} {now.hour} * * *"
    row = {"agent": "alder", "action": "restart", "cron": cron, "only_idle": True}
    schedule(desk, json.dumps(row))
    slot = Slot(
        Job("alder", "restart", Cron.parse(cron), only_idle=True), int(now.timestamp() // 60)
    )
    Journal(desk.installed.state).save(slot, Intent("restart", "0a0a-old", True, "cb_0123456789ab"))
    assert attach(desk, "alder") == attach_start.REFUSED
    assert "scheduled restart" in capsys.readouterr().err
    assert desk.execs == []


ROUTING = (
    'list_command = ["/bin/true"]\narea_field = "area"\n'
    'triage_recipient = "birch"\nallowed_tags = []\n[recipients]\n'
)


def routes(desk: Desk, **projects: str) -> None:
    (desk.installed.home / ".config/slimemold/tasks.toml").write_text(
        ROUTING + "".join(f"{project} = {agent!r}\n" for project, agent in projects.items())
    )


def test_a_fork_of_a_project_names_the_agent_it_routes_to(
    desk: Desk, forked: list[Asked], capsys: pytest.CaptureFixture[str]
) -> None:
    routes(desk, forge="birch")
    main(["attach", "forge", "--fork"])
    [(agent, _, _, _, new)] = forked
    assert (agent, new) == ("birch", False)
    assert capsys.readouterr().err == ("slimemold attach: project 'forge' goes to agent 'birch'\n")


def test_a_fork_takes_the_agent_name_over_a_project_of_the_same_name(
    desk: Desk, forked: list[Asked], capsys: pytest.CaptureFixture[str]
) -> None:
    routes(desk, birch="alder")
    main(["attach", "birch", "--fork"])
    [(agent, _, _, _, _)] = forked
    assert agent == "birch"
    assert capsys.readouterr().err == ""


def test_a_fork_of_an_unknown_name_names_its_closest_names(
    desk: Desk, forked: list[Asked], capsys: pytest.CaptureFixture[str]
) -> None:
    routes(desk, widgets="birch", widgy="birch", widgit="birch", widgery="birch")
    assert main(["attach", "widgat", "--fork"]) == attach_start.REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: no fork of widgat: it is not a configured agent, "
        "and only those can be forked by name; close names: widgit, widgets, widgy\n"
    )
    assert forked == []


def test_a_fork_of_an_unknown_name_without_a_routing_file_fails_as_today(
    desk: Desk, forked: list[Asked], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["attach", "nobody", "--fork"]) == attach_start.REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: no fork of nobody: it is not a configured agent, "
        "and only those can be forked by name\n"
    )
    assert forked == []


def test_a_fork_of_an_unknown_name_says_a_routing_that_cannot_be_read(
    desk: Desk, forked: list[Asked], capsys: pytest.CaptureFixture[str]
) -> None:
    (desk.installed.home / ".config/slimemold/tasks.toml").write_text("not [toml\n")
    assert main(["attach", "aldr", "--fork"]) == attach_start.REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: no fork of aldr: it is not a configured agent, "
        "and only those can be forked by name; close names: alder; "
        "the project routing in tasks.toml could not be read\n"
    )
    assert forked == []


def test_a_fork_of_a_project_without_a_configured_agent_names_the_agent(
    desk: Desk, forked: list[Asked], capsys: pytest.CaptureFixture[str]
) -> None:
    routes(desk, ghostly="nobody")
    assert main(["attach", "ghostly", "--fork"]) == attach_start.REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: no fork of ghostly: project 'ghostly' goes to agent 'nobody', "
        "which is not a configured agent\n"
    )
    assert forked == []


def test_a_fork_refuses_an_agent_that_stopped_being_configured_while_it_waited(
    desk: Desk,
    forked: list[Asked],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def wait_then(
        agent: str,
        tools: fork_attach.Tools,
        edges: fork_attach.Edges,
        look: Callable[[], object],
        *,
        new: bool,
    ) -> terminal.Opened:
        shutil.rmtree(desk.installed.home / ".config/slimemold/agents/birch")
        look()
        raise AssertionError("the look must refuse the gone agent")

    monkeypatch.setattr(fork_attach, "open_fork", wait_then)
    assert main(["attach", "birch", "--fork"]) == attach_start.REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: no fork of birch: it is not a configured agent, "
        "and only those can be forked by name\n"
    )
    assert desk.execs == []


@pytest.mark.parametrize(
    ("reason", "expected_code"),
    [
        ("paused", attach_start.PAUSED),
        ("provider_out", attach_start.REFUSED),
        ("start_in_progress", None),
        ("lock_busy", None),
        ("binding_unclear", None),
    ],
)
def test_attach_start_waits_only_on_running_or_unclear_deferred_starts(
    tmp_path: Path, reason: str, expected_code: int | None
) -> None:
    waits: list[float] = []
    notes: list[dict[str, object]] = []
    said: list[str] = []

    class StubServices:
        def views(self, names: Sequence[str]) -> Mapping[str, Snapshot | str]:
            return {n: Snapshot(None, frozenset()) for n in names}

        def provider_hold(self, _agent: str) -> str | None:
            return None

        def gone(self, _gen: object) -> bool:
            return True

        def request_start(self, *_a: object, **_kw: object) -> None:
            raise DeferredStart(f"held: {reason}", reason=reason)

    now = [100.0]
    edges = attach_start.Edges(
        say=said.append,
        note=lambda row: notes.append(dict(row)),
        now=lambda: now[0],
        elapsed=lambda: now[0],
        sleep=lambda secs: (waits.append(secs), now.__setitem__(0, now[0] + secs))[1],  # type: ignore[func-returns-value]
    )
    records = attach_start.Records(StubServices(), (), Journal(tmp_path))
    if expected_code is not None:
        with pytest.raises(attach_start.Stop) as exc:
            attach_start.start("alder", records, lambda _l: None, edges, run_id="r1")
        assert exc.value.code == expected_code
        assert exc.value.under_way is False
        assert not waits
    else:
        place = attach_start.start(
            "alder",
            records,
            lambda _l: terminal.Verified(("/s", "%1"), "attach r1"),
            edges,
            run_id="r1",
        )
        assert place == ("/s", "%1")
        assert any(f"start deferred ({reason}:" in line for line in said)


def _arm_cycle(desk: Desk, *agents: str, cycle_id: str = "a" * 32) -> None:
    sessions = tuple(
        CycleAsked(
            name, f"{idx:08x}-old", "claude", 100 + idx, STARTED, "rung", f"cb_{idx:012x}", 0, 950
        )
        for idx, name in enumerate(agents, start=1)
    )
    cycle_record.save(desk.installed.state / cycle_record.NAME, Cycle(cycle_id, 950, sessions))
    cycle_request_start.arm(desk.installed.state / REQUESTED, cycle_id)
    cycle_request_start.save(
        desk.installed.state / REQUESTED, cycle_request_start.Note(cycle_id, int(time.time()))
    )


def test_attach_to_agent_outside_pending_cycle_proceeds_immediately(desk: Desk) -> None:
    _arm_cycle(desk, "birch")
    attach(desk, "alder")
    assert desk.execs == opened(desk, "$1")
    assert desk.installed.wire.launched() == ["alder"]


def test_attach_to_excluded_agent_in_pending_cycle_proceeds_immediately(desk: Desk) -> None:
    allow(desk, '["birch"]', '["birch"]')
    _arm_cycle(desk, "alder", "birch")
    attach(desk, "alder")
    assert desk.execs == opened(desk, "$1")
    assert desk.installed.wire.launched() == ["alder"]


def test_attach_to_eligible_agent_stays_blocked_until_note_clears_then_attaches_without_duplicate(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    _arm_cycle(desk, "alder", "birch")
    assert attach(desk, "alder") == attach_start.REFUSED
    assert "the clock is starting the fleet after a shutdown on request" in capsys.readouterr().err
    assert desk.installed.wire.calls == []

    cycle_request_start.drop(desk.installed.state / REQUESTED)
    desk.installed.wire.running("alder", "new-alder")
    desk.launched(["bellhop", "launch"])
    attach(desk, "alder")
    assert desk.execs == opened(desk, "$1")
    assert desk.installed.wire.launches == []


@pytest.mark.parametrize("problem", ["mismatched_cycle", "unreadable_cycle", "unreadable_waiting"])
def test_attach_fails_closed_when_pending_cycle_records_cannot_be_verified(
    desk: Desk, capsys: pytest.CaptureFixture[str], problem: str
) -> None:
    _arm_cycle(desk, "birch")
    if problem == "mismatched_cycle":
        cycle_record.save(desk.installed.state / cycle_record.NAME, Cycle("b" * 32, 950, ()))
    elif problem == "unreadable_cycle":
        (desk.installed.state / cycle_record.NAME).write_text("{")
    else:
        (desk.installed.state / "cycle.waiting.json").write_text("{")
    assert attach(desk, "alder") == attach_start.REFUSED
    assert "the clock is starting the fleet after a shutdown on request" in capsys.readouterr().err
    assert desk.installed.wire.calls == []


def test_attach_to_eligible_agent_in_cycle_waiting_stays_blocked(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    _arm_cycle(desk, "birch")
    waiting = Cycle(
        "c" * 32,
        900,
        (
            CycleAsked(
                "alder", "0a0a-wait", "claude", 10, STARTED, "rung", "cb_00000000000a", 0, 900
            ),
        ),
    )
    cycle_record.save(desk.installed.state / "cycle.waiting.json", waiting)
    assert attach(desk, "alder") == attach_start.REFUSED
    assert "the clock is starting the fleet after a shutdown on request" in capsys.readouterr().err
    assert desk.installed.wire.calls == []


def test_attach_waits_briefly_for_cycle_lock_release(desk: Desk) -> None:
    held = threading.Event()
    released = threading.Event()

    def hold() -> None:
        with lock(desk.installed.state / LOCK):
            held.set()
            time.sleep(0.2)
        released.set()

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(timeout=2.0)
    try:
        started = time.monotonic()
        attach(desk, "alder")
        elapsed = time.monotonic() - started
        assert released.is_set()
        assert elapsed >= 0.15
        assert desk.execs == opened(desk, "$1")
        assert noted(desk) == [("alder", "requested"), ("alder", "running")]
    finally:
        thread.join(timeout=2.0)
