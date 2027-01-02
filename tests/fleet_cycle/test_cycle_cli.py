import argparse
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from fixtures.cycle_wire import CLOCK, ID, SOCKET, Wire
from fixtures.dispatch_fixture import Worker
from fixtures.rules_fixture import install_list
from sessions.test_terminal import BEGAN, STARTED, Bound, store
from slimemold.cli import main
from slimemold.commands import clock as _cmd_clock
from slimemold.commands import clock_jobs as _cmd_clock_jobs
from slimemold.commands import clock_service as _cmd_clock_service
from slimemold.commands import common as _cmd_common
from slimemold.commands import cycle as _cmd_cycle
from slimemold.commands import poll as _cmd_poll
from slimemold.commands import restart as _cmd_restart
from slimemold.config import clock_install, clock_service, service_policy
from slimemold.diagnostics import health
from slimemold.diagnostics.alerts import forced_alerts, lock
from slimemold.diagnostics.queries import action, outcome_class
from slimemold.fleet_cycle import cycle_request_start, cycle_shutdown, restart_record
from slimemold.fleet_cycle.cycle_record import LOCK, NAME, Asked, Cycle, load, save
from slimemold.fleet_cycle.cycle_shutdown import Console
from slimemold.fleet_cycle.cycle_start import ALONE, DONE, WAITING
from slimemold.runtime.self_exit import Process
from slimemold.runtime.store import NAME as HISTORY
from slimemold.runtime.store import Record, events_after, read, record_observation
from slimemold.scheduler import supervisor
from slimemold.scheduler.clock_io import Snapshot
from slimemold.scheduler.journal import Intent, Journal
from slimemold.sessions import terminal

ALDER: Bound = ("alder", "claude", "0a0a0a0a-aaaa", "live", None, 100, None, STARTED)
BIRCH: Bound = ("birch", "codex", "0b0b0b0b-bbbb", "live", None, 7, 200, STARTED)
RECIPIENTS = 'clock_recipients = ["alder", "birch", "cedar"]\n'


class Installed:
    def __init__(self, tmp_path: Path, marker: Path) -> None:
        self.home = tmp_path / "home"
        self.state = self.home / ".local/state/slimemold/clock"
        self.marker = marker
        self.wire = Wire("alder", "birch")
        self.reports: list[tuple[str, str]] = []
        self.table = {
            1: Process(0, BEGAN, "init"),
            os.getpid(): Process(1, BEGAN, "python"),
            100: Process(1, BEGAN, "claude"),
            200: Process(1, BEGAN, "codex"),
        }

    def config(self, recipients: str) -> None:
        path = self.home / ".config/slimemold/config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        (path.parent / "agents").mkdir(exist_ok=True)
        path.write_text(
            'agents_dir = "agents"\nprompt_dir = "prompts"\nwrapper_dir = "wrap"\n'
            'bellhop_config = "../bellhop/config.toml"\ndefault_cwd = "work"\n'
            f"clock_recipients = {recipients}\n[homes]\n"
        )

    def configure(self, *names: str) -> None:
        root = self.home / ".config/slimemold/agents"
        root.mkdir(parents=True, exist_ok=True)
        for name in names:
            folder = root / name
            folder.mkdir(exist_ok=True)
            (folder / "agent.toml").write_text(
                'harness = "claude"\nmodel = "sonnet"\neffort = "medium"\n'
            )


@pytest.fixture
def installed(tmp_path: Path, marker_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Installed:
    return install(tmp_path, marker_dir, monkeypatch)


def install(tmp_path: Path, marker_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Installed:
    found = Installed(tmp_path, marker_dir / "paused")
    anchor = tmp_path / "etc"
    (anchor / "slimemold").mkdir(parents=True, mode=0o700)
    (anchor / "slimemold/clock.toml").write_text(
        RECIPIENTS + f"pause_marker = {json.dumps(str(found.marker))}\n"
    )
    found.marker.write_text("held")
    found.config('["alder", "birch"]')
    store(found.home / ".local/state/bellhop/bellhop.sqlite", ALDER, BIRCH)
    monkeypatch.setattr(
        service_policy, "installed_policy", lambda: service_policy.read_policy(anchor, os.getuid())
    )
    monkeypatch.setattr(service_policy, "service_home", lambda: found.home)
    monkeypatch.setattr(clock_install, "SYSTEM_AGENTS", tmp_path / "system-agents")
    monkeypatch.setenv("HOME", str(tmp_path / "alternate-home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "alternate-state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "alternate-config"))
    monkeypatch.setattr(_cmd_common, "processes", lambda: dict(found.table))
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("slimemold.scheduler.clock_io.subprocess.run", found.wire)

    def never(*args: object, **kwargs: object) -> None:
        pytest.fail(f"a test reached a real end of a session: {args}")

    monkeypatch.setattr(terminal, "command", never)

    def leaves_when_rung(argv: list[str]) -> None:
        if argv[0] == "bellhop":
            found.table.pop({"0a0a0a0a-aaaa": 100, "0b0b0b0b-bbbb": 200}[argv[2]])

    found.wire.before = leaves_when_rung
    return found


def test_the_command_asks_only_bound_recipients_as_the_clock_from_the_service_environment(
    installed: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    spore = Worker(installed.state, "codex", monkeypatch, first_process=(500, BEGAN))
    assert spore.check().state == "waiting"
    assert spore.answer().state == "ready"
    pinned = {pid: process for pid, process in spore.table.items() if pid not in (1, os.getpid())}
    installed.table.update(pinned)

    assert main(["cycle", "shutdown", "--wait", "0"]) == 0
    printed = capsys.readouterr()
    assert printed.err == ""
    assert printed.out.splitlines()[:5] == [
        "alder (0a0a0a0a): asked, still running",
        "birch (0b0b0b0b): asked, still running",
        "Waiting up to 0 seconds for 2 sessions to end.",
        "alder (0a0a0a0a): ended",
        "birch (0b0b0b0b): ended",
    ]
    assert printed.out.splitlines()[-1].endswith(": all 2 sessions have ended.")
    assert [(call[0], call[3]) for call in installed.wire.calls if call[0] == "callboard"] == [
        ("callboard", "who"),
        ("callboard", "dm"),
        ("callboard", "who"),
        ("callboard", "dm"),
    ]
    assert [call[1:3] for call in installed.wire.calls if call[0] == "callboard"] == [
        ["--as", CLOCK]
    ] * 4
    assert installed.wire.envs[0] == {
        "HOME": str(installed.home),
        "PATH": os.defpath,
        "LANG": "en_US.UTF-8",
    }
    record = load(installed.state / NAME)
    assert record is not None and [s.pid for s in record.sessions] == [100, 200]
    assert {pid: installed.table[pid] for pid in pinned} == pinned
    assert len(record.id) == 32


def refused(capsys: pytest.CaptureFixture[str], installed: Installed, reason: str) -> None:
    assert main(["cycle", "shutdown"]) == 2
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.startswith(f"slimemold cycle shutdown: refused: {reason}")
    assert installed.wire.calls == [] and not (installed.state / NAME).exists()


def test_it_refuses_without_a_person_at_the_keyboard(
    installed: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    refused(capsys, installed, "standard input is not a terminal")


def test_it_refuses_below_a_bound_session_even_through_a_wrapper(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.table[900] = Process(100, BEGAN, "script")
    installed.table[os.getpid()] = Process(900, BEGAN, "python")
    refused(capsys, installed, "it was started from inside an agent's session (alder)")


def test_it_refuses_when_the_caller_cannot_be_identified(
    installed: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def stuck() -> dict[int, Process]:
        raise subprocess.TimeoutExpired("ps", 3)

    monkeypatch.setattr(_cmd_common, "processes", stuck)
    refused(capsys, installed, "it could not be established who is calling")


def test_it_refuses_unless_the_pause_is_set(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.marker.unlink()
    refused(capsys, installed, "starts are not paused (pause marker absent); set the pause first")


def test_it_refuses_when_the_pause_cannot_be_checked(
    installed: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = service_policy.StartDecision("unavailable", "cannot check pause marker: no access")
    monkeypatch.setattr(service_policy, "pause_decision", lambda marker: unknown)
    refused(capsys, installed, "the pause could not be checked (cannot check pause marker")


def test_it_refuses_when_the_policy_and_the_config_allow_nobody(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.config('["dusk"]')
    refused(capsys, installed, "no configured clock_recipients are allowed")


def test_only_agents_both_the_policy_and_the_config_name_are_asked(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.config('["birch", "dusk"]')
    assert main(["cycle", "shutdown", "--wait", "0"]) == 3
    assert capsys.readouterr().out.splitlines()[0] == (
        "alder (0a0a0a0a): not asked: alder is not in clock_recipients"
    )
    assert [call[4] for call in installed.wire.calls if call[3] == "dm"] == ["birch"]


def test_a_second_run_at_the_same_time_is_refused(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.state.mkdir(parents=True)
    with lock(installed.state / LOCK):
        refused(capsys, installed, "another cycle command, an attach start or a restart is running")


def test_an_interrupt_says_that_nothing_is_lost(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(argv: list[str]) -> None:
        if argv[0] == "bellhop":
            raise KeyboardInterrupt

    installed.wire.before = interrupted
    assert main(["cycle", "shutdown"]) == 130
    assert capsys.readouterr().err.splitlines()[-1] == (
        "slimemold cycle shutdown: interrupted. Nothing is lost: run it again to continue."
    )
    record = load(installed.state / NAME)
    assert record is not None and record.sessions[0].state == "posted"


def test_a_broken_installation_is_an_error_not_a_refusal(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    (installed.home / ".config/slimemold/config.toml").unlink()
    assert main(["cycle", "shutdown"]) == 1
    printed = capsys.readouterr()
    assert printed.err.startswith("slimemold cycle shutdown: ") and "refused" not in printed.err
    assert installed.wire.calls == []


def test_a_negative_wait_is_not_accepted(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["cycle", "shutdown", "--wait", "-5"])
    assert "expected zero or more seconds" in capsys.readouterr().err


FORCED_NAME = "cycle.forced.json"
GONE = "ended by force: its tmux pane was closed and every process noted in it is gone"
LIST = ["list-panes", "-a", "-F", terminal.PANE_FORMAT]


KEEP = "display-message -p kept"
CLOSE = "display-message -p closed ; kill-pane -t {}"


class Panes:
    def __init__(self, installed: Installed) -> None:
        self.installed = installed
        self.ran: list[list[str]] = []
        self.roots = {"%1": 50, "%2": 60}
        self.interrupts = False
        self.surviving: set[int] = set()

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.ran.append(list(argv))
        table = self.installed.table
        assert argv[:3] == ["tmux", "-S", SOCKET]
        if argv[3:] == LIST:
            listed = "".join(f"{pane} {root} ${root} work\n" for pane, root in self.roots.items())
            return subprocess.CompletedProcess(argv, 0, listed, "")
        assert argv[3:5] == ["if-shell", "-t"] and argv[6] == "-F"
        pane = argv[5]
        if self.interrupts:
            raise KeyboardInterrupt
        assert argv[8:] == [CLOSE.format(pane), KEEP]
        root = self.roots.get(pane, 0)
        if not root or argv[7] != f"#{{==:#{{pane_pid}},{root}}}":
            return subprocess.CompletedProcess(argv, 0, "kept\n", "")
        del self.roots[pane]
        inside = [root]
        for pid in inside:
            inside.extend(p for p, process in table.items() if process.parent == pid)
        for pid in inside:
            if pid not in self.surviving:
                del table[pid]
        return subprocess.CompletedProcess(argv, 0, "closed\n", "")

    def closed(self) -> list[str]:
        return [argv[5] for argv in self.ran if argv[3] == "if-shell"]


@pytest.fixture
def staying(installed: Installed, monkeypatch: pytest.MonkeyPatch) -> Panes:
    db = installed.home / ".local/state/bellhop/bellhop.sqlite"
    db.unlink()
    store(
        db,
        ("alder", "claude", "0a0a0a0a-aaaa", "live", f"-S {SOCKET} alder:%1", 100, None, STARTED),
        ("birch", "codex", "0b0b0b0b-bbbb", "live", f"-S {SOCKET} birch:%2", 7, 200, STARTED),
    )
    installed.table.update(
        {
            50: Process(1, BEGAN, "zsh"),
            100: Process(50, BEGAN, "claude"),
            60: Process(1, BEGAN, "zsh"),
            200: Process(60, BEGAN, "codex"),
        }
    )
    installed.wire.before = lambda argv: None
    installed.wire.seen = {"0a0a0a0a-aaaa", "0b0b0b0b-bbbb"}
    (installed.home / ".config/slimemold/agents").mkdir(exist_ok=True)
    (installed.home / ".config/slimemold/work").mkdir(exist_ok=True)
    panes = Panes(installed)
    monkeypatch.setattr(terminal, "command", panes)
    passed = [0.0]

    def sleep(seconds: float) -> None:
        passed[0] += seconds

    monkeypatch.setattr(
        _cmd_common,
        "cycle_console",
        lambda wait: Console(print, lambda: 1000, lambda: passed[0], sleep, wait),
    )
    return panes


def forced_entries(installed: Installed) -> list[tuple[str, str]]:
    record = json.loads((installed.state / FORCED_NAME).read_text())
    return [
        (entry["agent"], entry["outcome"]) for run in record["runs"] for entry in run["entries"]
    ]


@pytest.mark.parametrize("option", ["--force", "--force-unseen"])
def test_ending_sessions_needs_a_wait_long_enough_for_the_notice_to_arrive_and_be_read(
    installed: Installed, capsys: pytest.CaptureFixture[str], option: str
) -> None:
    installed.marker.unlink()
    assert main(["cycle", "shutdown", "--wait", "89", option]) == 2
    assert capsys.readouterr().err == (
        "slimemold cycle shutdown: refused: --force and --force-unseen need --wait of at least "
        "90 seconds: a session gets 60 seconds with its notice, and the notice takes time to "
        "arrive\n"
    )
    assert installed.wire.calls == []


@pytest.mark.parametrize(
    "options", [["--f"], ["--forc"], ["--force-u"], ["--force", "--force-unseen"]]
)
def test_only_one_of_the_options_that_end_sessions_spelled_in_full_is_accepted(
    staying: Panes, capsys: pytest.CaptureFixture[str], options: list[str]
) -> None:
    with pytest.raises(SystemExit):
        main(["cycle", "shutdown", "--wait", "90", *options])
    assert ": error: " in capsys.readouterr().err
    assert staying.ran == [] and staying.installed.wire.calls == []


def test_with_force_each_staying_session_is_ended_through_its_own_pane_and_recorded(
    installed: Installed, staying: Panes, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 0
    printed = capsys.readouterr().out.splitlines()
    record = installed.state / FORCED_NAME
    assert printed[-6:] == [
        (
            "Asked sessions that still run: 2. Before any is ended: work in the fleet's "
            f"worktrees that is on no remote right now (also in {record}):"
        ),
        "  none found",
        f"alder (0a0a0a0a): {GONE}",
        f"birch (0b0b0b0b): {GONE}",
        f"Ended by force: 2. Not confirmed ended: 0. The record of forced ends is {record}.",
        printed[-1],
    ]
    assert printed[-1].endswith(": all 2 sessions have ended.")
    assert [argv[3:] for argv in staying.ran if argv[3] == "if-shell"] == [
        ["if-shell", "-t", "%1", "-F", "#{==:#{pane_pid},50}", CLOSE.format("%1"), KEEP],
        ["if-shell", "-t", "%2", "-F", "#{==:#{pane_pid},60}", CLOSE.format("%2"), KEEP],
    ]
    assert forced_entries(installed) == [("alder", "ended"), ("birch", "ended")]
    assert sorted(installed.table) == [1, os.getpid()]


def test_each_forced_end_reaches_the_history_as_an_event_its_alert_is_read_from(
    installed: Installed, staying: Panes, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 0
    page = events_after(installed.state / HISTORY, 0, "cycle-forced")
    assert [(r.entry.at, r.entry.body["agent"]) for r in page.records] == [
        (1000, "alder"),
        (1000, "birch"),
    ]
    assert [alert.text.partition(" (shutdown")[0] for alert in forced_alerts(page)] == [
        "alder (0a0a0a0a) was ended by force: its pane was closed and its processes are gone",
        "birch (0b0b0b0b) was ended by force: its pane was closed and its processes are gone",
    ]
    assert [action(r)["outcome"] for r in page.records] == ["ended", "ended"]


def test_a_forced_end_is_written_once_a_busy_history_is_free_again(
    installed: Installed,
) -> None:
    store = installed.state / HISTORY
    record_observation(store, 1, {"event": "first", "at": 1})
    busy = sqlite3.connect(store, timeout=0, check_same_thread=False)
    busy.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.3, busy.rollback)
    release.start()
    try:
        _cmd_cycle.note_forced(store, lambda: 1000.0, {"event": "cycle-forced", "agent": "alder"})
    finally:
        release.join()
        busy.close()
    (written,) = events_after(store, 0, "cycle-forced").records
    assert (written.entry.at, written.entry.body["agent"]) == (1000, "alder")


def test_a_request_the_tick_serves_records_no_forced_end_and_leaves_the_sessions_running(
    installed: Installed,
    staying: Panes,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    ask(installed)
    events, _ = ticked(capsys)
    assert events[1]["status"] == "unfinished"
    assert not (installed.state / FORCED_NAME).exists()
    assert {100, 200} <= set(installed.table)


def test_with_force_a_session_never_shown_its_notice_stays_unless_that_is_asked_for(
    installed: Installed, staying: Panes, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.wire.seen = {"0b0b0b0b-bbbb"}
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 3
    assert staying.closed() == ["%2"]
    assert forced_entries(installed) == [("alder", "left alone"), ("birch", "ended")]
    assert main(["cycle", "shutdown", "--wait", "90", "--force-unseen"]) == 0
    assert capsys.readouterr().out.splitlines()[-3] == (
        f"alder (0a0a0a0a): {GONE}; its notice was never found in its transcript"
    )
    assert forced_entries(installed)[2:] == [("alder", "ended")]


def test_the_command_does_not_close_the_pane_it_runs_in(
    installed: Installed, staying: Panes, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.table[os.getpid()] = Process(50, BEGAN, "python")
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 3
    assert capsys.readouterr().out.splitlines()[-4] == (
        "alder (0a0a0a0a): not ended: this command runs in its tmux pane; run it from another "
        "terminal"
    )
    assert staying.closed() == ["%2"]


def test_with_force_nobody_is_ended_when_the_fleets_working_places_cannot_be_read(
    installed: Installed,
    staying: Panes,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    passed = [0.0]

    def sleep(seconds: float) -> None:
        passed[0] += seconds
        agents_dir = installed.home / ".config/slimemold/agents"
        if agents_dir.exists():
            agents_dir.rmdir()

    monkeypatch.setattr(
        _cmd_common,
        "cycle_console",
        lambda wait: Console(print, lambda: 1000, lambda: passed[0], sleep, wait),
    )
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 3
    unread = capsys.readouterr().out.splitlines()[-2]
    assert unread.startswith("Nobody is ended by force: ") and "agents" in unread
    assert staying.closed() == []


def test_a_shutdown_fails_before_asking_anyone_when_agents_dir_cannot_be_read(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    (installed.home / ".config/slimemold/agents").rmdir()
    assert main(["cycle", "shutdown", "--wait", "0"]) == 1
    assert "agents" in capsys.readouterr().err
    assert installed.wire.calls == []


def test_with_force_an_unreadable_record_of_forced_ends_stops_the_run_before_anyone_is_asked(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.state.mkdir(parents=True)
    record = installed.state / FORCED_NAME
    record.write_text("{")
    record.chmod(0o600)
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 1
    assert capsys.readouterr().err.startswith(
        "slimemold cycle shutdown: unreadable record of forced ends (Expecting property name"
    )
    assert installed.wire.calls == []


def test_an_interrupt_while_a_session_is_ended_is_said_and_the_next_run_settles_the_record(
    installed: Installed, staying: Panes, capsys: pytest.CaptureFixture[str]
) -> None:
    staying.interrupts = True
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 130
    printed = capsys.readouterr()
    assert printed.out.splitlines()[-1] == (
        "Interrupted while alder (0a0a0a0a) was being checked or ended; an entry `ending` for it "
        f"in {installed.state / FORCED_NAME} means its pane may have been closed. Run this again: "
        "it looks at its processes."
    )
    assert printed.err.splitlines()[-1] == (
        "slimemold cycle shutdown: interrupted. The lines above say who was ended by force and "
        "whether one was being ended. Run it again to continue."
    )
    assert forced_entries(installed) == [("alder", "ending")]
    staying.interrupts = False
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 0
    assert forced_entries(installed) == [
        ("alder", "not observed"),
        ("alder", "ended"),
        ("birch", "ended"),
    ]


def test_a_process_left_from_a_forced_end_is_named_by_a_later_run_without_force(
    installed: Installed, staying: Panes, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.table[201] = Process(200, BEGAN, "server")
    staying.surviving = {201}
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 3
    capsys.readouterr()
    assert main(["cycle", "shutdown", "--wait", "0"]) == 3
    printed = capsys.readouterr().out.splitlines()
    assert printed[-2] == (
        "birch (0b0b0b0b): its tmux pane was closed by force, but 1 of the processes noted in "
        "its pane still run: 201; end them yourself"
    )
    assert ": not ended: birch (0b0b0b0b)." in printed[-1]
    del installed.table[201]
    assert main(["cycle", "shutdown", "--wait", "0"]) == 0


def test_an_interrupt_without_force_says_nothing_is_lost(
    installed: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(wait: float) -> Console:
        raise KeyboardInterrupt

    monkeypatch.setattr(_cmd_common, "cycle_console", interrupted)
    assert main(["cycle", "shutdown", "--wait", "0"]) == 130
    assert capsys.readouterr().err == (
        "slimemold cycle shutdown: interrupted. Nothing is lost: run it again to continue.\n"
    )


def test_with_force_nobody_is_ended_once_the_pause_is_lifted_during_the_wait(
    installed: Installed,
    staying: Panes,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    passed = [0.0]

    def sleep(seconds: float) -> None:
        passed[0] += seconds
        installed.marker.unlink(missing_ok=True)

    monkeypatch.setattr(
        _cmd_common,
        "cycle_console",
        lambda wait: Console(print, lambda: 1000, lambda: passed[0], sleep, wait),
    )
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 3
    reason = "not ended: starts are no longer paused; set the pause again, then run this again"
    assert capsys.readouterr().out.splitlines()[-4:-2] == [
        f"alder (0a0a0a0a): {reason}",
        f"birch (0b0b0b0b): {reason}",
    ]
    assert staying.closed() == []
    assert forced_entries(installed) == [("alder", "left alone"), ("birch", "left alone")]


@pytest.fixture
def isolated_caller_pid(monkeypatch: pytest.MonkeyPatch) -> int:
    pid = 900
    monkeypatch.setattr(os, "getpid", lambda: pid)
    return pid


def test_without_force_the_same_run_ends_nobody(
    isolated_caller_pid: int,
    installed: Installed,
    staying: Panes,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["cycle", "shutdown", "--wait", "90"]) == 3
    assert staying.ran == []
    assert sorted(installed.table) == [1, 50, 60, 100, 200, isolated_caller_pid]
    assert not (installed.state / FORCED_NAME).exists()


@pytest.fixture
def stopped(installed: Installed, monkeypatch: pytest.MonkeyPatch) -> Installed:
    installed.marker.unlink()
    installed.state.mkdir(parents=True)
    gone = (
        Asked("alder", "0a0a0a0a-aaaa", "claude", 100, STARTED, "rung", "cb_00000000000a"),
        Asked("birch", "0b0b0b0b-bbbb", "pi", 200, STARTED, "rung", "cb_00000000000b"),
    )
    save(installed.state / NAME, Cycle(ID, 1_797_494_400, gone))
    installed.wire.before = lambda argv: None
    installed.wire.stopped("alder", "0a0a0a0a-aaaa")
    installed.wire.stopped("birch", "0b0b0b0b-bbbb")
    (installed.home / ".config/slimemold/alerts.toml").write_text('room = "alerts"\n')
    passed = [0.0]
    monkeypatch.setattr(
        _cmd_common,
        "cycle_console",
        lambda wait: Console(
            print,
            lambda: 0,
            lambda: passed[0],
            lambda s: passed.__setitem__(0, passed[0] + s),
            wait,
        ),
    )
    monkeypatch.setattr(
        _cmd_common,
        "send",
        lambda room, alert, env, command=None: installed.reports.append((alert.key, alert.text)),
    )
    return installed


def test_the_start_command_starts_the_recorded_agents_as_the_clock_and_reports_the_result(
    stopped: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["cycle", "start", "--wait", "5"]) == 3
    printed = capsys.readouterr().out.splitlines()
    assert printed[:5] == [
        "Start after shutdown abcdef01 of 2026-12-17 08:00 UTC: alder, birch." + ALONE,
        "alder: starting",
        "alder: start requested",
        "birch: starting",
        "birch: start requested",
    ]
    assert printed[-1].startswith("Start after shutdown abcdef01: 0 of 2 agents are running; ")
    assert stopped.wire.launched() == ["alder", "birch"]
    assert stopped.wire.envs[0]["HOME"] == str(stopped.home)
    ((key, text),) = stopped.reports
    assert text == printed[-1]
    assert key == "slimemold-cycle-start-" + stopped.wire.launches[0]["key"][-32:]
    assert load(stopped.state / NAME) is not None


def test_two_runs_report_under_different_keys_and_a_finished_start_puts_the_record_away(
    stopped: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["cycle", "start", "--wait", "5"]) == 3
    stopped.wire.running("alder", "new-alder")
    stopped.wire.running("birch", "new-birch")
    assert main(["cycle", "start", "--wait", "5"]) == 0
    assert capsys.readouterr().out.splitlines()[-3:] == [
        "alder: already running",
        "birch: already running",
        "Start after shutdown abcdef01: all 2 agents are running.",
    ]
    assert len({key for key, _ in stopped.reports}) == 2
    assert (stopped.state / DONE).exists() and not (stopped.state / NAME).exists()


def copies(installed: Installed) -> list[str]:
    return [call[5] for call in stored(installed) if "--no-ping" not in call]


def test_the_report_of_a_start_by_hand_is_copied_and_rings_only_agents_that_are_running(
    stopped: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    name_for_copies(stopped, "alder", "birch")
    stopped.wire.running("alder", "new-alder")
    assert main(["cycle", "start", "--wait", "5"]) == 3
    assert capsys.readouterr().err == ""
    ((key, text),) = stopped.reports
    copy = f"From the clock, a copy of an alert to the room:\n{text}\nAlert key: {key}"
    assert [call[4:] for call in stored(stopped)] == [
        ["alder", copy, "--json"],
        ["birch", copy, "--no-ping", "--json"],
    ]


def name_for_copies(installed: Installed, *agents: str) -> None:
    path = installed.home / ".config/slimemold/alert-copies.toml"
    path.write_text(f"agents = {json.dumps(agents)}\n")


def test_a_start_by_hand_that_brings_every_agent_back_is_not_copied(stopped: Installed) -> None:
    name_for_copies(stopped, "alder")
    stopped.wire.running("alder", "new-alder")
    stopped.wire.running("birch", "new-birch")
    assert main(["cycle", "start", "--wait", "5"]) == 0
    assert (len(stopped.reports), stored(stopped)) == (1, [])


def test_a_start_by_hand_copies_only_to_agents_the_policy_allows_and_says_so_in_words(
    stopped: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    stopped.config('["alder", "birch", "dogwood"]')
    name_for_copies(stopped, "dogwood")
    assert main(["cycle", "start", "--wait", "5"]) == 3
    assert capsys.readouterr().err == (
        "slimemold cycle start: the copy for dogwood: recipient-removed\n"
    )
    assert (len(stopped.reports), stored(stopped)) == (1, [])


def test_a_start_report_is_copied_without_a_ring_when_bellhop_does_not_answer(
    stopped: Installed, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    name_for_copies(stopped, "alder")
    stopped.wire.running("alder", "new-alder")
    report = _cmd_cycle.report_start

    def then_bellhop_fails(*args: object, **kwargs: object) -> None:
        report(*args, **kwargs)  # type: ignore[arg-type]
        stopped.wire.before = fail

    def fail(argv: list[str]) -> None:
        if argv[0] == "bellhop":
            raise subprocess.TimeoutExpired(argv, 4)

    monkeypatch.setattr(_cmd_cycle, "report_start", then_bellhop_fails)
    assert main(["cycle", "start", "--wait", "5"]) == 3
    assert [call[6:] for call in stored(stopped)] == [["--no-ping", "--json"]]
    assert "slimemold cycle start: the copies: bellhop-unavailable: " in capsys.readouterr().err


def test_bellhop_is_asked_once_and_an_agent_it_does_not_know_keeps_nobody_else_from_a_ring(
    stopped: Installed, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = frozenset({"alder", "birch", "ghost"})
    monkeypatch.setattr("slimemold.config.recipient_list.ceiling", lambda config, policy: allowed)
    stopped.config('["alder", "birch", "ghost"]')
    name_for_copies(stopped, "ghost", "alder")
    stopped.wire.running("alder", "new-alder")
    looks: list[int] = []
    report = _cmd_cycle.report_start

    def then_count(*args: object, **kwargs: object) -> None:
        report(*args, **kwargs)  # type: ignore[arg-type]
        existing = load(stopped.state / NAME)
        assert existing is not None
        ghost = Asked("ghost", "0c0c0c0c-cccc", "claude", 300, STARTED, "rung", "cb_00000000000c")
        save(
            stopped.state / NAME,
            Cycle(existing.id, existing.started_at, (*existing.sessions, ghost)),
        )
        looks.append(len(stopped.wire.calls))

    monkeypatch.setattr(_cmd_cycle, "report_start", then_count)
    assert main(["cycle", "start", "--wait", "5"]) == 3
    after = stopped.wire.calls[looks[0] :]
    assert [call[:2] for call in after if call[0] == "bellhop"] == [
        ["bellhop", "agents"],
        ["bellhop", "sessions"],
    ]
    assert [(call[4], call[6:]) for call in stored(stopped)] == [
        ("ghost", ["--no-ping", "--json"]),
        ("alder", ["--json"]),
    ]


def test_without_a_room_a_start_report_is_not_copied(stopped: Installed) -> None:
    name_for_copies(stopped, "alder")
    (stopped.home / ".config/slimemold/alerts.toml").unlink()
    assert main(["cycle", "start", "--wait", "5"]) == 3
    assert (stopped.reports, stored(stopped)) == ([], [])


class _FakeBellhop:
    def __init__(self, live: set[str], *, fail: bool = False) -> None:
        self.live = live
        self.fail = fail
        self.calls: list[str] = []

    def call(self, *args: str, timeout: float | None = None) -> dict[str, object]:
        del timeout
        self.calls.append(args[1])
        if self.fail:
            raise subprocess.TimeoutExpired(list(args), 4)
        return {}

    def inspect(
        self, agent: str, observe: Callable[[str], dict[str, object]] | None = None
    ) -> Snapshot:
        if observe is not None:
            observe("agents")
            observe("sessions")
        return Snapshot(
            live="live-session" if agent in self.live else None,
            seen=frozenset(),
        )


def _clock_paths(tmp_path: Path) -> _cmd_common.ClockPaths:
    home = tmp_path / "home"
    state = home / ".local/state/slimemold/clock"
    state.mkdir(parents=True)
    return _cmd_common.ClockPaths(home, home / ".config", state, {"HOME": str(home)})


def _save_cycle(state: Path, filename: str, *names: str) -> None:
    prefix = "1" if filename == NAME else "2"
    sessions = tuple(
        Asked(
            name, f"{prefix}{idx:07x}-aaaa", "claude", 100 + idx, STARTED, "rung", f"cb_{idx:012x}"
        )
        for idx, name in enumerate(names, start=1)
    )
    save(state / filename, Cycle(ID, 1_797_494_400, sessions))


def test_unrung_rings_stopped_agent_outside_cycle_without_asking_bellhop(tmp_path: Path) -> None:
    paths = _clock_paths(tmp_path)
    _save_cycle(paths.state_dir, NAME, "alder")
    services = _FakeBellhop(set())
    reports: list[dict[str, object]] = []
    assert _cmd_clock_jobs.unrung(paths, services, ["cedar"], reports.append) == frozenset()  # type: ignore[arg-type]
    assert services.calls == []
    assert reports == []


def test_unrung_silences_stopped_member_and_rings_running_member_and_outsider(
    tmp_path: Path,
) -> None:
    paths = _clock_paths(tmp_path)
    _save_cycle(paths.state_dir, NAME, "alder", "birch")
    services = _FakeBellhop({"birch"})
    quiet = _cmd_clock_jobs.unrung(
        paths,
        services,  # type: ignore[arg-type]
        ["alder", "birch", "cedar"],
        lambda row: None,
    )
    assert quiet == frozenset({"alder"})


def test_unrung_includes_cycle_waiting_members(tmp_path: Path) -> None:
    paths = _clock_paths(tmp_path)
    _save_cycle(paths.state_dir, NAME, "alder")
    _save_cycle(paths.state_dir, WAITING, "birch")
    services = _FakeBellhop(set())
    quiet = _cmd_clock_jobs.unrung(
        paths,
        services,  # type: ignore[arg-type]
        ["alder", "birch", "cedar"],
        lambda row: None,
    )
    assert quiet == frozenset({"alder", "birch"})


def test_unrung_checks_only_cycle_waiting_members_when_cycle_json_is_absent(
    tmp_path: Path,
) -> None:
    paths = _clock_paths(tmp_path)
    _save_cycle(paths.state_dir, WAITING, "birch")
    services = _FakeBellhop(set())
    quiet = _cmd_clock_jobs.unrung(
        paths,
        services,  # type: ignore[arg-type]
        ["birch", "cedar"],
        lambda row: None,
    )
    assert quiet == frozenset({"birch"})


def test_unrung_silences_all_stopped_agents_when_only_cycle_waiting_is_unreadable(
    tmp_path: Path,
) -> None:
    paths = _clock_paths(tmp_path)
    (paths.state_dir / WAITING).write_text("{not json\n")
    services = _FakeBellhop({"birch"})
    quiet = _cmd_clock_jobs.unrung(
        paths,
        services,  # type: ignore[arg-type]
        ["alder", "birch", "cedar"],
        lambda row: None,
    )
    assert quiet == frozenset({"alder", "cedar"})


@pytest.mark.parametrize("damaged", [NAME, WAITING])
def test_unrung_silences_all_stopped_agents_when_cycle_record_is_unreadable(
    tmp_path: Path, damaged: str
) -> None:
    paths = _clock_paths(tmp_path)
    _save_cycle(paths.state_dir, NAME, "alder")
    (paths.state_dir / damaged).write_text("{not json\n")
    services = _FakeBellhop({"birch"})
    quiet = _cmd_clock_jobs.unrung(
        paths,
        services,  # type: ignore[arg-type]
        ["alder", "birch", "cedar"],
        lambda row: None,
    )
    assert quiet == frozenset({"alder", "cedar"})


def test_unrung_silences_pending_restart_outside_cycle(tmp_path: Path) -> None:
    paths = _clock_paths(tmp_path)
    _save_cycle(paths.state_dir, NAME, "alder")
    asked = Intent("restart", "old-session", True, "cb_0123456789ab")
    Journal(paths.state_dir).save(restart_record.slot_at("cedar", 1_797_494_400 // 60), asked)
    services = _FakeBellhop(set())
    quiet = _cmd_clock_jobs.unrung(
        paths,
        services,  # type: ignore[arg-type]
        ["cedar"],
        lambda row: None,
    )
    assert quiet == frozenset({"cedar"})
    assert services.calls == []


def test_unrung_when_bellhop_unavailable_silences_only_members_and_restarting(
    tmp_path: Path,
) -> None:
    paths = _clock_paths(tmp_path)
    _save_cycle(paths.state_dir, NAME, "alder")
    services = _FakeBellhop(set(), fail=True)
    reports: list[dict[str, object]] = []
    quiet = _cmd_clock_jobs.unrung(
        paths,
        services,  # type: ignore[arg-type]
        ["alder", "cedar"],
        reports.append,
    )
    assert quiet == frozenset({"alder"})
    assert [row["status"] for row in reports] == ["bellhop-unavailable"]


def test_interrupting_the_copies_of_a_start_by_hand_keeps_its_result(
    stopped: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    name_for_copies(stopped, "alder")

    def interrupt(argv: list[str]) -> None:
        if "dm" in argv:
            raise KeyboardInterrupt

    stopped.wire.before = interrupt
    assert main(["cycle", "start", "--wait", "5"]) == 3
    assert capsys.readouterr().err == (
        "slimemold cycle start: copying the report was interrupted\n"
    )


def start_refused(capsys: pytest.CaptureFixture[str], stopped: Installed, reason: str) -> None:
    assert main(["cycle", "start"]) == 2
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.startswith(f"slimemold cycle start: refused: {reason}")
    assert stopped.wire.calls == [] and stopped.reports == []


def test_the_start_command_refuses_while_starts_are_paused(
    stopped: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    stopped.marker.write_text("held")
    start_refused(capsys, stopped, "starts are still paused (pause marker present)")


def test_the_start_command_refuses_without_a_person_at_the_keyboard(
    stopped: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    start_refused(capsys, stopped, "standard input is not a terminal")


def test_the_start_command_refuses_from_inside_an_agents_session(
    stopped: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    stopped.table[os.getpid()] = Process(100, BEGAN, "python")
    start_refused(capsys, stopped, "it was started from inside an agent's session (alder)")


def test_the_start_command_refuses_when_nobody_may_be_started(
    stopped: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    stopped.config('["dusk"]')
    start_refused(capsys, stopped, "no configured clock_recipients are allowed")


def test_the_start_command_refuses_while_another_cycle_command_runs(
    stopped: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    with lock(stopped.state / LOCK):
        start_refused(
            capsys, stopped, "another cycle command, an attach start or a restart is running"
        )


@pytest.mark.parametrize("command", ["shutdown", "start"])
def test_both_commands_refuse_a_config_written_for_another_bellhop(
    installed: Installed, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    path = installed.home / ".config/slimemold/config.toml"
    path.write_text(path.read_text().replace("../bellhop/config.toml", "../other/config.toml"))
    if command == "start":
        installed.marker.unlink()
    assert main(["cycle", command]) == 2
    assert capsys.readouterr().err.startswith(
        f"slimemold cycle {command}: refused: bellhop_config does not match"
    )
    assert installed.wire.calls == []


def test_a_start_without_a_record_fails_and_reports_nothing(
    stopped: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    (stopped.state / NAME).unlink()
    assert main(["cycle", "start"]) == 1
    assert capsys.readouterr().err.startswith("slimemold cycle start: no shutdown is on record in")
    assert stopped.wire.calls == [] and stopped.reports == []


def test_an_interrupted_start_keeps_the_record_and_says_to_run_it_again(
    stopped: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(argv: list[str]) -> None:
        if argv[1] == "launch":
            raise KeyboardInterrupt

    stopped.wire.before = interrupted
    assert main(["cycle", "start"]) == 130
    assert capsys.readouterr().err.splitlines()[-1] == (
        "slimemold cycle start: interrupted. Nothing is lost: run it again to continue."
    )
    assert load(stopped.state / NAME) is not None and stopped.reports == []


@pytest.mark.parametrize(
    ("failure", "said"),
    [
        (RuntimeError("sender send timed out\x1b[2J after 10 seconds"), "sender send timed out?"),
        (KeyboardInterrupt(), "interrupted"),
    ],
)
def test_a_report_that_cannot_be_sent_is_said_and_does_not_change_the_result(
    stopped: Installed,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    failure: BaseException,
    said: str,
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(_cmd_common, "send", broken)
    assert main(["cycle", "start", "--wait", "5"]) == 3
    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith(f"slimemold cycle start: the report was not sent: {said}")


def test_without_an_alerts_room_the_result_is_printed_and_nothing_is_sent(
    stopped: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    (stopped.home / ".config/slimemold/alerts.toml").unlink()
    assert main(["cycle", "start", "--wait", "5"]) == 3
    assert capsys.readouterr().out.splitlines()[-1].startswith("Start after shutdown abcdef01: ")
    assert stopped.reports == []


REQUEST = "cd" * 16
TICK = ["tick", "--as-clock", "--apply"]
ALDER_LEFT = {"agent": "alder", "session": "0a0a0a0a-aaaa", "asked": "rung", "process": "running"}
BIRCH_LEFT = {"agent": "birch", "session": "0b0b0b0b-bbbb", "asked": "rung", "process": "running"}


def ask(installed: Installed, **changes: object) -> int:
    at = int(time.time()) - 5
    document = {"by": "admin", "at": at, "reason": None, "request": "shutdown", "id": REQUEST}
    installed.marker.write_text(json.dumps({**document, **changes}))
    installed.marker.chmod(0o644)
    return at


def ticked(capsys: pytest.CaptureFixture[str]) -> tuple[list[dict[str, object]], str]:
    before = int(time.time())
    assert main(TICK) == 0
    printed = capsys.readouterr()
    events = [json.loads(line) for line in printed.out.splitlines()]
    assert all(before <= event.pop("at") <= int(time.time()) for event in events)
    return events, printed.err


def paused_only(events: list[dict[str, object]]) -> bool:
    return [(e["event"], e["status"]) for e in events] == [("tick", "paused")]


def stored(installed: Installed) -> list[list[str]]:
    return [call for call in installed.wire.calls if call[:4] == ["callboard", "--as", CLOCK, "dm"]]


def logged(installed: Installed) -> list[dict[str, object]]:
    bodies = [dict(r.entry.body) for r in read(installed.state / HISTORY).records]
    return [{k: v for k, v in body.items() if k != "at"} for body in bodies]


def test_a_paused_tick_asks_the_fleet_when_the_marker_requests_it_with_nobody_at_a_keyboard(
    installed: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    monkeypatch.setattr(time, "sleep", lambda seconds: pytest.fail("the tick waited"))
    installed.wire.before = lambda argv: None
    at = ask(installed)
    events, err = ticked(capsys)
    assert err == ""
    assert events[0]["status"] == "paused"
    assert events[1] == {
        "event": "cycle-request",
        "request": REQUEST,
        "status": "unfinished",
        "reason": "not ended: alder, birch",
        "cycle": REQUEST,
        "sessions": 2,
        "not_ended": [ALDER_LEFT, BIRCH_LEFT],
        "problems": [],
    }
    assert len(stored(installed)) == 2
    record = load(installed.state / NAME)
    assert record is not None and (record.id, record.started_at) == (REQUEST, at)
    assert [s.agent for s in record.sessions] == ["alder", "birch"]
    assert events[1] in logged(installed)


def test_a_served_request_reports_the_sessions_ended_and_asks_nobody_again(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    ask(installed)
    events, _ = ticked(capsys)
    ended = {
        "event": "cycle-request",
        "request": REQUEST,
        "status": "ended",
        "cycle": REQUEST,
        "sessions": 2,
        "not_ended": [],
        "problems": [],
    }
    assert events[1] == ended and len(stored(installed)) == 2
    calls = len(installed.wire.calls)
    events, _ = ticked(capsys)
    assert events[1] == ended and len(installed.wire.calls) == calls


def test_a_request_with_nothing_bound_ends_at_once_and_a_binding_without_a_session_is_named(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    ask(installed)
    database = installed.home / ".local/state/bellhop/bellhop.sqlite"
    database.unlink()
    store(database)
    events, _ = ticked(capsys)
    assert (events[1]["status"], events[1]["sessions"]) == ("ended", 0)
    database.unlink()
    store(database, ("alder", "claude", None, "live", None, 100, None, STARTED))
    events, _ = ticked(capsys)
    assert (events[1]["status"], events[1]["not_ended"]) == ("unfinished", [])
    assert events[1]["problems"] == ["alder: bound without a session ID, cannot be asked"]
    assert events[1]["reason"] == "alder: bound without a session ID, cannot be asked"


@pytest.mark.parametrize(
    "content",
    ["", "held", json.dumps({"by": "admin", "at": 1, "reason": "deploy"})],
)
@pytest.mark.parametrize("mode", [0o644, 0o666])
def test_a_marker_that_asks_for_nothing_is_a_plain_pause_whoever_may_write_it(
    mode: int, content: str, installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.marker.write_text(content + " " * 5000)
    installed.marker.chmod(mode)
    events, err = ticked(capsys)
    assert paused_only(events) and err == ""
    assert installed.wire.calls == [] and not (installed.state / NAME).exists()


@pytest.mark.parametrize("kind", ["symlink", "directory", "fifo"])
def test_a_marker_that_is_no_regular_file_is_a_plain_pause(
    kind: str, installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    ask(installed)
    request = installed.marker.read_text()
    installed.marker.unlink()
    if kind == "symlink":
        target = installed.marker.with_name("elsewhere")
        target.write_text(request)
        installed.marker.symlink_to(target)
    elif kind == "directory":
        installed.marker.mkdir()
    else:
        os.mkfifo(installed.marker)
    events, err = ticked(capsys)
    assert paused_only(events) and err == ""
    assert installed.wire.calls == [] and not (installed.state / NAME).exists()


def ignored(reason: str, **more: object) -> dict[str, object]:
    return {"event": "cycle-request", **more, "status": "ignored", "reason": reason}


@pytest.mark.parametrize(
    ("spoil", "reason"),
    [
        (lambda m: m.chmod(0), "the clock may not read the pause marker"),
        (lambda m: m.chmod(0o664), "the shared user or others could have written the pause marker"),
        (lambda m: m.chmod(0o646), "the shared user or others could have written the pause marker"),
        (
            lambda m: m.write_text(m.read_text()[:-1] + ",}"),
            "a request must be one JSON object of at most 4096 bytes",
        ),
        (
            lambda m: m.write_text(m.read_text() + " " * 4096),
            "a request must be one JSON object of at most 4096 bytes",
        ),
    ],
)
def test_a_request_that_cannot_be_read_or_trusted_is_named_and_asks_nobody(
    spoil: Callable[[Path], object],
    reason: str,
    installed: Installed,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ask(installed)
    spoil(installed.marker)
    events, err = ticked(capsys)
    assert events[1] == ignored(reason) and err == ""
    assert events[1] in logged(installed)
    assert installed.wire.calls == [] and not (installed.state / NAME).exists()


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"request": "start"}, "unknown request 'start'"),
        ({"id": "CD" * 16}, "id must be 32 lowercase hexadecimal digits"),
        ({"at": "now"}, "at must be a time in whole seconds"),
    ],
)
def test_a_malformed_request_is_ignored_with_the_field_at_fault(
    changes: dict[str, object],
    reason: str,
    installed: Installed,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ask(installed, **changes)
    events, _ = ticked(capsys)
    assert events[1] == ignored(reason)
    assert installed.wire.calls == [] and not (installed.state / NAME).exists()


@pytest.mark.parametrize(
    ("age", "reason"),
    [
        (13 * 60 * 60, "the marker is older than a shutdown notice stays valid"),
        (-60, "the marker is dated in the future"),
    ],
)
def test_a_request_outside_its_time_is_ignored_and_named(
    age: int, reason: str, installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    ask(installed, at=int(time.time()) - age)
    events, _ = ticked(capsys)
    assert events[1] == ignored(reason, request=REQUEST)
    assert installed.wire.calls == []


@pytest.mark.parametrize(
    "argv",
    [["nudge", "--as-clock", "--apply"], ["poll", "--as-clock", "--apply"], ["tick", "--as-clock"]],
)
def test_only_the_applied_service_tick_acts_on_a_request(
    argv: list[str], installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    ask(installed)
    assert main(argv) == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(e["event"], e["status"]) for e in events] == [(argv[0], "paused")]
    assert installed.wire.calls == [] and not (installed.state / NAME).exists()


def test_a_request_is_gone_with_its_marker(
    installed: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ask(installed)
    installed.marker.unlink()
    ran: list[str] = []

    def ran_tick(*args: object) -> int:
        ran.append("tick")
        return 0

    monkeypatch.setattr(_cmd_clock, "run_tick", ran_tick)
    assert main(TICK) == 0
    assert ran == ["tick"] and "cycle-request" not in capsys.readouterr().out
    assert installed.wire.calls == [] and not (installed.state / NAME).exists()


def test_a_request_is_not_served_while_the_pause_cannot_be_confirmed(
    installed: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ask(installed)
    unknown = service_policy.StartDecision("unavailable", "cannot check pause marker: no access")
    monkeypatch.setattr(service_policy, "pause_decision", lambda marker: unknown)
    events, err = ticked(capsys)
    assert [(e["event"], e["decision"]) for e in events] == [("tick", "unavailable")] and err == ""
    assert installed.wire.calls == [] and not (installed.state / NAME).exists()


def test_a_request_waits_while_a_cycle_command_holds_the_lock(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    ask(installed)
    installed.state.mkdir(parents=True)
    with lock(installed.state / LOCK):
        events, _ = ticked(capsys)
    assert events[1] == {"event": "cycle-request", "request": REQUEST, "status": "busy-lock"}
    assert installed.wire.calls == []


def test_a_request_is_refused_by_name_when_nobody_may_be_asked(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    ask(installed)
    installed.config('["dusk"]')
    events, _ = ticked(capsys)
    assert (events[1]["request"], events[1]["status"]) == (REQUEST, "refused")
    assert "no configured clock_recipients are allowed" in str(events[1]["reason"])
    assert installed.wire.calls == []


def failed(capsys: pytest.CaptureFixture[str], installed: Installed) -> dict[str, object]:
    events, err = ticked(capsys)
    assert paused_only(events)
    problem = dict(json.loads(err))
    del problem["at"]
    assert (problem["event"], problem["request"], problem["status"]) == (
        "cycle-request",
        REQUEST,
        "error",
    )
    assert problem in logged(installed)
    return problem


def test_a_failure_before_anyone_is_asked_is_an_error_and_the_next_tick_starts_over(
    installed: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ask(installed)
    installed.wire.before = lambda argv: None

    def stuck() -> dict[int, Process]:
        raise subprocess.TimeoutExpired("ps", 3)

    monkeypatch.setattr(_cmd_common, "processes", stuck)
    assert "timed out" in str(failed(capsys, installed)["error"])
    assert installed.wire.calls == []
    monkeypatch.setattr(_cmd_common, "processes", lambda: dict(installed.table))
    events, _ = ticked(capsys)
    assert events[1]["status"] == "unfinished" and len(stored(installed)) == 2


def test_a_record_that_cannot_be_read_or_written_is_an_error_not_a_crash(
    installed: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ask(installed)
    installed.state.mkdir(parents=True)
    (installed.state / NAME).write_text("not a record")
    (installed.state / NAME).chmod(0o600)
    assert "unreadable cycle record" in str(failed(capsys, installed)["error"])
    (installed.state / NAME).unlink()

    def full(*args: object, **kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cycle_shutdown, "save", full)
    assert "No space left" in str(failed(capsys, installed)["error"])
    assert installed.wire.calls == []


def test_a_failure_part_way_leaves_the_asked_sessions_asked_and_the_next_tick_asks_the_rest(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    ask(installed)

    def breaks_for_birch(argv: list[str]) -> None:
        if argv[0] == "bellhop" and argv[2] == "0b0b0b0b-bbbb":
            raise OSError("bellhop could not be started")

    installed.wire.before = breaks_for_birch
    failed(capsys, installed)
    record = load(installed.state / NAME)
    assert record is not None
    assert {s.agent: s.state for s in record.sessions} == {"alder": "rung", "birch": "posted"}
    installed.wire.before = lambda argv: None
    events, _ = ticked(capsys)
    assert events[1]["not_ended"] == [ALDER_LEFT, BIRCH_LEFT]
    assert len(stored(installed)) == 2


def test_a_history_that_cannot_be_written_does_not_undo_a_served_request(
    installed: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ask(installed)

    def locked(*args: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(_cmd_common, "record_observation", locked)
    assert main(TICK) == 0
    printed = capsys.readouterr()
    assert [json.loads(line)["status"] for line in printed.out.splitlines()] == ["paused", "ended"]
    assert [json.loads(line)["event"] for line in printed.err.splitlines()] == [
        "pause-history",
        "cycle-request-history",
    ]


def test_a_request_joins_a_shutdown_a_person_began_and_asks_nobody_twice(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.wire.before = lambda argv: None
    assert main(["cycle", "shutdown", "--wait", "0"]) == 3
    capsys.readouterr()
    by_hand = load(installed.state / NAME)
    assert by_hand is not None and by_hand.id != REQUEST
    ask(installed)
    events, _ = ticked(capsys)
    assert (events[1]["request"], events[1]["cycle"]) == (REQUEST, by_hand.id)
    assert events[1]["status"] == "unfinished" and len(stored(installed)) == 2


def test_a_tick_that_has_spent_its_time_asking_leaves_the_rest_for_the_next(
    installed: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ask(installed)
    installed.wire.before = lambda argv: None
    monkeypatch.setattr(_cmd_cycle, "REQUEST_ASKS_WITHIN", -1)
    events, _ = ticked(capsys)
    assert events[1]["not_ended"] == [
        {**ALDER_LEFT, "asked": "listed"},
        {**BIRCH_LEFT, "asked": "listed"},
    ]
    assert installed.wire.calls == []
    monkeypatch.setattr(_cmd_cycle, "REQUEST_ASKS_WITHIN", 3600)
    events, _ = ticked(capsys)
    assert events[1]["not_ended"] == [ALDER_LEFT, BIRCH_LEFT]


def test_the_log_shows_a_request_with_its_outcome_and_who_is_left(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    ask(installed)
    installed.wire.before = lambda argv: None
    ticked(capsys)
    shown = [
        outcome_of(record)
        for record in read(installed.state / HISTORY).records
        if record.entry.body.get("event") == "cycle-request"
    ]
    assert shown == [("unfinished", "pending", "not ended: alder, birch")]
    assert [outcome_class(status) for status in ("ended", "ignored", "refused", "busy-lock")] == [
        "ok",
        "skipped",
        "error",
        "skipped",
    ]


def outcome_of(record: Record) -> tuple[object, object, object]:
    shown = action(record)
    return shown["outcome"], shown["outcome_class"], shown["detail"]


NOTE = cycle_request_start.NAME
ALL_BACK = "Start after shutdown abcdef01: all 2 agents are running."


@pytest.fixture
def requested(stopped: Installed, monkeypatch: pytest.MonkeyPatch) -> Installed:
    cycle_request_start.arm(stopped.state / NOTE, ID)

    def ran_tick(*args: object) -> int:
        stopped.reports.append(("tick", f"ran after {len(stopped.wire.launches)} launches"))
        return 0

    monkeypatch.setattr(_cmd_clock, "run_tick", ran_tick)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    return stopped


def start_events(events: list[dict[str, object]]) -> list[dict[str, object]]:
    return [event for event in events if event["event"] == "cycle-start"]


def test_a_served_request_arms_the_start_for_its_shutdown_and_starts_nobody_while_paused(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    ask(installed)
    events, _ = ticked(capsys)
    assert "start" not in events[1]
    assert cycle_request_start.load(installed.state / NOTE) == cycle_request_start.Note(REQUEST)
    assert installed.wire.launched() == []


def test_a_request_that_joins_an_earlier_shutdown_arms_the_start_for_that_shutdown(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.state.mkdir(parents=True)
    save(installed.state / NAME, Cycle(ID, int(time.time()) - 60))
    ask(installed)
    ticked(capsys)
    assert cycle_request_start.load(installed.state / NOTE) == cycle_request_start.Note(ID)


def test_a_start_that_cannot_be_armed_is_said_in_the_request_event(
    installed: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(path: Path, note: cycle_request_start.Note) -> None:
        raise OSError("no space left")

    monkeypatch.setattr(cycle_request_start, "save", full)
    ask(installed)
    events, err = ticked(capsys)
    assert events[1]["status"] == "ended" and err == ""
    assert events[1]["start"] == "not noted: no space left"
    assert events[1] in logged(installed)


def test_the_tick_after_the_pause_asks_the_agents_within_its_run_and_a_later_one_reports_them(
    requested: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    events, err = ticked(capsys)
    assert start_events(events) == [{"event": "cycle-start", "cycle": ID, "status": "requested"}]
    assert err == "" and requested.wire.launched() == ["alder", "birch"]
    assert requested.wire.envs[0]["HOME"] == str(requested.home)
    assert requested.reports == [("tick", "ran after 2 launches")]
    rows = [r.entry for r in read(requested.state / HISTORY).records]
    (asked,) = [e for e in rows if e.body.get("event") == "cycle-start"]
    (began,) = [e for e in rows if e.kind == "run-start"]
    assert asked.run_id == began.run_id and began.body["job"] == "clock-tick"

    requested.wire.settle()
    events, _ = ticked(capsys)
    assert start_events(events) == [
        {"event": "cycle-start", "cycle": ID, "status": "back", "reason": ALL_BACK}
    ]
    ((key, text),) = [report for report in requested.reports if report[0] != "tick"]
    assert key.startswith("slimemold-cycle-start-") and text.endswith(ALL_BACK)
    assert text.startswith("The clock's start after the requested shutdown is complete. ")
    assert (requested.state / DONE).exists() and not (requested.state / NOTE).exists()
    events, _ = ticked(capsys)
    assert start_events(events) == [] and len(requested.wire.launches) == 2


def test_a_requested_start_that_brings_every_agent_back_is_not_copied(
    requested: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    name_for_copies(requested, "alder")
    ticked(capsys)
    requested.wire.settle()
    events, err = ticked(capsys)
    assert start_events(events)[0]["status"] == "back"
    assert len([key for key, _ in requested.reports if key != "tick"]) == 1
    assert (err, stored(requested)) == ("", [])


@pytest.mark.parametrize("status", ["overdue", "failed"])
def test_a_requested_start_that_did_not_succeed_is_copied_after_the_run_is_recorded(
    status: str, requested: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    name_for_copies(requested, "alder")
    if status == "failed":
        (requested.state / NAME).write_text("{")
    else:
        cycle_request_start.save(requested.state / NOTE, cycle_request_start.Note(ID, 1))
    last_rows: list[str] = []

    def before(argv: list[str]) -> None:
        if "dm" in argv:
            last_rows.append(read(requested.state / HISTORY).records[-1].entry.kind)

    requested.wire.before = before
    events, err = ticked(capsys)
    assert start_events(events)[0]["status"] == status
    assert last_rows == ["run-finish"]
    ((key, text),) = [report for report in requested.reports if report[0] != "tick"]
    copy = f"From the clock, a copy of an alert to the room:\n{text}\nAlert key: {key}"
    assert (err, [call[4:6] for call in stored(requested)]) == ("", [["alder", copy]])


def test_a_tick_between_the_asking_and_the_agents_return_says_nothing_and_asks_nobody(
    requested: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    ticked(capsys)
    events, _ = ticked(capsys)
    assert start_events(events) == [] and len(requested.wire.launches) == 2
    assert (requested.state / NOTE).exists()


def test_a_pause_set_while_the_tick_starts_keeps_the_remaining_agents_down(
    requested: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def pause_at_the_first_launch(argv: list[str]) -> None:
        if argv[1] == "launch":
            requested.marker.write_text("held")

    requested.wire.before = pause_at_the_first_launch
    events, _ = ticked(capsys)
    assert start_events(events)[0]["status"] == "requested"
    assert requested.wire.launched() == ["alder"]


def test_nobody_is_started_while_the_pause_cannot_be_checked(
    requested: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = service_policy.StartDecision("unavailable", "cannot read clock policy")
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: unknown)
    events, _ = ticked(capsys)
    assert start_events(events)[0]["status"] == "requested"
    assert requested.wire.launched() == []


def test_a_shutdown_nobody_requested_is_not_started_by_the_clock(
    stopped: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_cmd_clock, "run_tick", lambda *args: 0)
    events, _ = ticked(capsys)
    assert start_events(events) == [] and stopped.wire.calls == []


@pytest.mark.parametrize(
    "argv",
    [["nudge", "--as-clock", "--apply"], ["poll", "--as-clock", "--apply"], ["tick", "--as-clock"]],
)
def test_only_the_applied_service_tick_starts_after_a_request(
    argv: list[str], requested: Installed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_cmd_clock, "run_nudge", lambda *args, **kwargs: 0)
    monkeypatch.setattr(_cmd_poll, "run_poll_job", lambda *args, **kwargs: 0)
    main(argv)
    assert requested.wire.launched() == []
    assert cycle_request_start.load(requested.state / NOTE) == cycle_request_start.Note(ID)


@pytest.mark.parametrize("decision", ["paused", "unavailable"])
def test_a_tick_that_may_not_start_leaves_the_note_and_starts_nobody(
    decision: str, requested: Installed, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = service_policy.StartDecision(decision, "as the test says")  # type: ignore[arg-type]
    monkeypatch.setattr(service_policy, "pause_decision", lambda marker: found)
    assert main(TICK) == 0
    assert requested.wire.calls == []
    assert cycle_request_start.load(requested.state / NOTE) == cycle_request_start.Note(ID)


def test_a_start_by_hand_takes_over_from_the_clock(
    requested: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    assert main(["cycle", "start", "--wait", "5"]) == 3
    assert not (requested.state / NOTE).exists() and load(requested.state / NAME) is not None
    capsys.readouterr()
    events, _ = ticked(capsys)
    assert start_events(events) == [] and len(requested.wire.launches) == 2


def test_the_start_waits_while_a_cycle_command_holds_the_lock(
    requested: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    with lock(requested.state / LOCK):
        events, _ = ticked(capsys)
    assert start_events(events) == [{"event": "cycle-start", "status": "busy-lock"}]
    assert requested.wire.launched() == []
    events, _ = ticked(capsys)
    assert start_events(events)[0]["status"] == "requested"


@pytest.mark.parametrize(
    "case",
    [
        ("config", "refused", "no configured clock_recipients are allowed"),
        ("record", "failed", "unreadable cycle record"),
        ("services", "failed", "not as expected"),
    ],
)
def test_a_start_that_cannot_be_made_is_reported_once_and_not_tried_again(
    case: tuple[str, str, str],
    requested: Installed,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken, status, reason = case

    def unexpected(*args: object) -> None:
        raise TypeError("not as expected")

    if broken == "config":
        requested.config('["dusk"]')
    elif broken == "record":
        (requested.state / NAME).write_text("{")
    else:
        monkeypatch.setattr(_cmd_common, "cycle_services", unexpected)
    events, _ = ticked(capsys)
    (event,) = start_events(events)
    assert event["status"] == status and reason in str(event["reason"])
    (text,) = [text for key, text in requested.reports if key != "tick"]
    assert text.startswith("The clock's start after the requested shutdown failed: ")
    assert text.endswith("Run `slimemold cycle start` to see which agents are running.")
    assert ("tick", "ran after 0 launches") in requested.reports
    assert not (requested.state / NOTE).exists()
    events, _ = ticked(capsys)
    assert start_events(events) == [] and requested.wire.launched() == []


def test_a_result_that_cannot_be_reported_is_said_as_an_event_on_stderr(
    requested: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    requested.wire.running("alder", "new-alder")
    requested.wire.running("birch", "new-birch")

    def unsent(*args: object, **kwargs: object) -> None:
        raise RuntimeError("the room did not answer")

    monkeypatch.setattr(_cmd_common, "send", unsent)
    events, err = ticked(capsys)
    assert start_events(events)[0]["status"] == "back"
    problem = json.loads(err)
    assert (problem["event"], problem["status"], problem["error"]) == (
        "cycle-start-report",
        "error",
        "the room did not answer",
    )


def test_the_log_shows_how_a_start_after_a_request_went(
    requested: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    ticked(capsys)
    requested.wire.settle()
    ticked(capsys)
    shown = [
        outcome_of(record)
        for record in read(requested.state / HISTORY).records
        if record.entry.body.get("event") == "cycle-start"
    ]
    assert shown == [("requested", "pending", None), ("back", "ok", ALL_BACK)]


def test_the_log_counts_a_start_that_failed_as_an_error_and_the_run_as_healthy(
    requested: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    (requested.state / NAME).write_text("{")
    ticked(capsys)
    records = read(requested.state / HISTORY).records
    (failed,) = [r for r in records if r.entry.body.get("event") == "cycle-start"]
    assert outcome_of(failed)[:2] == ("failed", "error")
    assert health.reported_error(failed.entry.body) is None


def test_a_start_by_hand_goes_on_when_the_note_is_a_directory(
    requested: Installed, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    (requested.state / NOTE).unlink()
    (requested.state / NOTE).mkdir()
    assert main(["cycle", "start", "--wait", "5"]) == 3
    assert requested.wire.launched() == ["alder", "birch"]
    capsys.readouterr()
    events, _ = ticked(capsys)
    assert start_events(events) == []


def without_admin_list(installed: Installed) -> None:
    path = installed.home.parent / "etc/slimemold/clock.toml"
    path.write_text(f"pause_marker = {json.dumps(str(installed.marker))}\n")


@pytest.mark.parametrize("limited", [True, False])
def test_a_shutdown_asks_who_the_installed_list_names_not_the_config_key(
    installed: Installed, tmp_path: Path, capsys: pytest.CaptureFixture[str], limited: bool
) -> None:
    if not limited:
        without_admin_list(installed)
    installed.config('["alder", "dusk"]')
    install_list(installed.home / ".config/slimemold", tmp_path, "birch")
    assert main(["cycle", "shutdown", "--wait", "0"]) == 3
    assert capsys.readouterr().out.splitlines()[0] == (
        "alder (0a0a0a0a): not asked: alder is not in clock_recipients"
    )
    dms = [call for call in installed.wire.calls if call[3] == "dm"]
    assert [(call[2], call[4]) for call in dms] == [(CLOCK, "birch")]


@pytest.mark.parametrize("command", [["cycle", "shutdown"], ["cycle", "start"]])
def test_a_damaged_list_stops_a_cycle_command_by_name(
    installed: Installed,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    directory = installed.home / ".config/slimemold"
    install_list(directory, tmp_path, "alder").write_text("clock_recipients = []\n")
    if command[-1] == "start":
        installed.marker.unlink()
    assert main(command) != 0
    assert "recipients.toml: expected only clock_recipients" in capsys.readouterr().err
    assert installed.wire.calls == []


def test_a_damaged_list_refuses_a_served_shutdown_request_by_name(
    installed: Installed, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = installed.home / ".config/slimemold"
    install_list(directory, tmp_path, "alder").write_text("clock_recipients = []\n")
    ask(installed)
    problem = failed(capsys, installed)
    assert "recipients.toml: expected only clock_recipients" in str(problem)
    assert installed.wire.calls == []


def test_a_damaged_list_gives_up_a_requested_start_by_name(
    requested: Installed, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = requested.home / ".config/slimemold"
    install_list(directory, tmp_path, "alder").write_text("clock_recipients = []\n")
    events, _ = ticked(capsys)
    (start,) = start_events(events)
    assert "recipients.toml: expected only clock_recipients" in str(start)
    assert requested.wire.launched() == []


@pytest.mark.parametrize("command", [["cycle", "shutdown"], ["cycle", "start"]])
def test_without_an_admin_list_a_missing_list_stops_a_cycle_command_by_name(
    installed: Installed, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    without_admin_list(installed)
    if command[-1] == "start":
        installed.marker.unlink()
    assert main(command) != 0
    assert "recipients.toml: missing" in capsys.readouterr().err
    assert installed.wire.calls == []


def test_without_an_admin_list_a_missing_list_refuses_a_served_shutdown_request(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    without_admin_list(installed)
    ask(installed)
    assert "recipients.toml: missing" in str(failed(capsys, installed))
    assert installed.wire.calls == []


def test_without_an_admin_list_a_missing_list_gives_up_a_requested_start(
    requested: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    without_admin_list(requested)
    events, _ = ticked(capsys)
    (start,) = start_events(events)
    assert "recipients.toml: missing" in str(start)
    assert requested.wire.launched() == []


@pytest.mark.parametrize("by_hand", [True, False])
def test_without_an_admin_list_a_start_leaves_out_an_agent_off_the_installed_list(
    stopped: Installed,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    by_hand: bool,
) -> None:
    without_admin_list(stopped)
    install_list(stopped.home / ".config/slimemold", tmp_path, "birch")
    if by_hand:
        main(["cycle", "start", "--wait", "5"])
    else:
        cycle_request_start.arm(stopped.state / NOTE, ID)
        monkeypatch.setattr(_cmd_clock, "run_tick", lambda *args: 0)
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
        ticked(capsys)
    assert stopped.wire.launched() == ["birch"]


def test_without_an_admin_list_a_served_request_asks_only_who_the_installed_list_names(
    installed: Installed, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    without_admin_list(installed)
    install_list(installed.home / ".config/slimemold", tmp_path, "birch")
    ask(installed)
    ticked(capsys)
    assert [call[4] for call in stored(installed)] == ["birch"]


def unlisted_alder(installed: Installed, tmp_path: Path, *, with_admin: bool = True) -> None:
    installed.configure("alder", "birch")
    if with_admin:
        policy = installed.home.parent / "etc/slimemold/clock.toml"
        policy.write_text(
            f'clock_recipients = ["birch"]\npause_marker = {json.dumps(str(installed.marker))}\n'
        )
        installed.config('["birch"]')
    else:
        without_admin_list(installed)
        install_list(installed.home / ".config/slimemold", tmp_path, "birch")


@pytest.mark.parametrize("with_admin", [True, False])
def test_a_person_shutdown_asks_a_configured_agent_outside_the_recipient_list(
    installed: Installed,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    with_admin: bool,
) -> None:
    unlisted_alder(installed, tmp_path, with_admin=with_admin)
    assert main(["cycle", "shutdown", "--wait", "0"]) == 0
    printed = capsys.readouterr()
    assert printed.err == ""
    assert printed.out.splitlines()[:5] == [
        "alder (0a0a0a0a): asked, still running",
        "birch (0b0b0b0b): asked, still running",
        "Waiting up to 0 seconds for 2 sessions to end.",
        "alder (0a0a0a0a): ended",
        "birch (0b0b0b0b): ended",
    ]
    assert printed.out.splitlines()[-1].endswith(": all 2 sessions have ended.")
    assert [call[4] for call in stored(installed)] == ["alder", "birch"]
    record = load(installed.state / NAME)
    assert record is not None and [(s.agent, s.state) for s in record.sessions] == [
        ("alder", "rung"),
        ("birch", "rung"),
    ]


def test_a_shutdown_on_request_does_not_ask_a_configured_agent_outside_the_recipient_list(
    installed: Installed,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unlisted_alder(installed, tmp_path)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    ask(installed)
    events, err = ticked(capsys)
    assert err == ""
    assert events[1]["status"] == "unfinished"
    assert events[1]["not_ended"] == [
        {**ALDER_LEFT, "asked": "refused"},
    ]
    assert [call[4] for call in stored(installed)] == ["birch"]
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    assert main(["cycle", "shutdown", "--wait", "0"]) == 0
    assert [call[4] for call in stored(installed)] == ["birch", "alder"]


def test_a_person_shutdown_with_force_ends_an_unlisted_configured_agent_only_after_notice(
    installed: Installed,
    staying: Panes,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unlisted_alder(installed, tmp_path)
    installed.wire.seen = {"0b0b0b0b-bbbb"}
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 3
    capsys.readouterr()
    assert staying.closed() == ["%2"]
    assert 100 in installed.table and 200 not in installed.table
    assert forced_entries(installed) == [("alder", "left alone"), ("birch", "ended")]

    passed = [0.0]

    def shown_late(seconds: float) -> None:
        passed[0] += seconds
        if passed[0] >= 60:
            installed.wire.seen.add("0a0a0a0a-aaaa")

    monkeypatch.setattr(
        _cmd_common,
        "cycle_console",
        lambda wait: Console(print, lambda: 1000, lambda: passed[0], shown_late, wait),
    )
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 3
    out_late = capsys.readouterr().out
    assert "found 30 seconds ago, and it gets 60" in out_late
    assert staying.closed() == ["%2"]
    assert 100 in installed.table

    passed[0] = 0.0
    installed.wire.seen = {"0a0a0a0a-aaaa"}
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 0
    out_ended = capsys.readouterr().out.splitlines()
    assert f"alder (0a0a0a0a): {GONE}" in out_ended
    assert out_ended[-1].endswith(": all 2 sessions have ended.")
    assert staying.closed() == ["%2", "%1"]
    assert 100 not in installed.table
    assert forced_entries(installed)[-1] == ("alder", "ended")
    page = events_after(installed.state / HISTORY, 0, "cycle-forced")
    assert [r.entry.body["agent"] for r in page.records] == ["birch", "alder"]
    assert [alert.text.partition(" (shutdown")[0] for alert in forced_alerts(page)] == [
        "birch (0b0b0b0b) was ended by force: its pane was closed and its processes are gone",
        "alder (0a0a0a0a) was ended by force: its pane was closed and its processes are gone",
    ]


def test_a_person_shutdown_with_force_unseen_ends_an_unlisted_configured_agent(
    installed: Installed,
    staying: Panes,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    unlisted_alder(installed, tmp_path)
    installed.wire.seen = set()
    assert main(["cycle", "shutdown", "--wait", "90", "--force-unseen"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert f"alder (0a0a0a0a): {GONE}; its notice was never found in its transcript" in out
    assert staying.closed() == ["%1", "%2"]
    assert 100 not in installed.table and 200 not in installed.table
    assert forced_entries(installed) == [("alder", "ended"), ("birch", "ended")]


def test_removing_an_unlisted_agent_from_agents_dir_between_runs_leaves_it_alone_under_force(
    installed: Installed,
    staying: Panes,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    unlisted_alder(installed, tmp_path)
    assert main(["cycle", "shutdown", "--wait", "0"]) == 3
    capsys.readouterr()
    (installed.home / ".config/slimemold/agents/alder/agent.toml").unlink()
    (installed.home / ".config/slimemold/agents/alder").rmdir()
    assert main(["cycle", "shutdown", "--wait", "90", "--force-unseen"]) == 3
    out = capsys.readouterr().out.splitlines()
    assert any(
        "alder (0a0a0a0a): not ended by force: no ring for it was accepted" in s for s in out
    )
    assert staying.closed() == ["%2"]
    assert 100 in installed.table and 200 not in installed.table


def test_an_unconfigured_unlisted_bound_session_is_never_asked_or_ended(
    installed: Installed, staying: Panes, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.configure("birch")
    installed.config('["birch"]')
    assert main(["cycle", "shutdown", "--wait", "90", "--force-unseen"]) == 3
    printed = capsys.readouterr().out.splitlines()
    assert printed[0] == "alder (0a0a0a0a): not asked: alder is not in clock_recipients"
    assert [call[4] for call in stored(installed)] == ["birch"]
    assert staying.closed() == ["%2"]
    assert 100 in installed.table and 200 not in installed.table


def test_cycle_start_leaves_out_an_unlisted_configured_agent_asked_by_shutdown(
    installed: Installed,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unlisted_alder(installed, tmp_path)
    assert main(["cycle", "shutdown", "--wait", "0"]) == 0
    capsys.readouterr()
    installed.marker.unlink()
    installed.wire.before = lambda argv: None
    installed.wire.stopped("alder", "0a0a0a0a-aaaa")
    installed.wire.stopped("birch", "0b0b0b0b-bbbb")
    passed = [0.0]
    monkeypatch.setattr(
        _cmd_common,
        "cycle_console",
        lambda wait: Console(
            print,
            lambda: 0,
            lambda: passed[0],
            lambda s: passed.__setitem__(0, passed[0] + s),
            wait,
        ),
    )
    assert main(["cycle", "start", "--wait", "5"]) == 3
    out = capsys.readouterr().out
    assert installed.wire.launched() == ["birch"]
    assert "Left out, not in clock_recipients: alder." in out


def test_a_requested_start_with_verified_return_and_exit_sends_no_fault_copy(
    requested: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    name_for_copies(requested, "alder")
    ticked(capsys)
    requested.wire.settle()
    requested.wire.stopped("alder", "new-alder")
    save_seen_at = cycle_request_start.load(requested.state / NOTE)
    assert save_seen_at is not None and save_seen_at.asked_at is not None
    cycle_request_start.save_seen(
        requested.state, ID, save_seen_at.asked_at, {"alder": "new-alder"}
    )
    events, err = ticked(capsys)
    (event,) = start_events(events)
    assert event["status"] == "back" and event["exited"] == ["alder"]
    ((key, text),) = [report for report in requested.reports if report[0] != "tick"]
    assert key.startswith("slimemold-cycle-start-")
    assert "exit reason unknown" in text
    assert "Do not assume those exits were clean" in text
    assert "Run `slimemold cycle start`" not in text
    assert (err, stored(requested)) == ("", [])


def test_confirm_after_request_skips_unasked_and_paused_and_records_completion_once(
    requested: Installed,
) -> None:
    assert _cmd_cycle.confirm_after_request() == 0
    assert requested.wire.calls == []
    assert not (requested.state / HISTORY).exists()

    now = int(time.time()) - 10
    cycle_request_start.save(requested.state / NOTE, cycle_request_start.Note(ID, now))
    requested.wire.running("alder", "new-alder", f"cycle {ID[:8]}")
    requested.wire.running("birch", "new-birch", f"cycle {ID[:8]}")
    requested.marker.write_text("paused")
    assert _cmd_cycle.confirm_after_request() == 0
    assert requested.wire.calls == []
    assert (requested.state / NOTE).exists()

    requested.marker.unlink()
    assert _cmd_cycle.confirm_after_request() == 0
    assert not (requested.state / NOTE).exists()
    assert (requested.state / DONE).exists()
    assert _cmd_cycle.confirm_after_request() == 0

    rows = [
        r.entry
        for r in read(requested.state / HISTORY).records
        if r.entry.body.get("event") == "cycle-start"
    ]
    assert len(rows) == 1 and rows[0].body["status"] == "back"
    starts = [
        r.entry for r in read(requested.state / HISTORY).records if r.entry.kind == "run-start"
    ]
    assert [e.body["job"] for e in starts] == ["clock-cycle-start"]
    assert len([r for r in requested.reports if r[0] != "tick"]) == 1


def test_delayed_recheck_failure_never_drops_unasked_replacement_request(
    requested: Installed, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_services(*args: object) -> None:
        raise _cmd_common.Refused("config changed")

    monkeypatch.setattr(_cmd_common, "cycle_services", broken_services)
    policy = service_policy.installed_policy()
    paths = _cmd_common.service_clock_paths()
    assert _cmd_cycle.request_start_step(policy, paths, only_recheck=True) is None
    assert cycle_request_start.load(requested.state / NOTE) == cycle_request_start.Note(ID, None)


def test_delayed_recheck_lock_error_never_drops_note_outside_lock(
    requested: Installed, monkeypatch: pytest.MonkeyPatch
) -> None:
    cycle_request_start.save(requested.state / NOTE, cycle_request_start.Note(ID, int(time.time())))

    @contextmanager
    def failing_lock(_paths: object) -> Iterator[None]:
        raise OSError("cannot open lock")
        yield

    monkeypatch.setattr(_cmd_common, "cycle_lock", failing_lock)
    policy = service_policy.installed_policy()
    paths = _cmd_common.service_clock_paths()
    found = _cmd_cycle.request_start_step(policy, paths, only_recheck=True)
    assert found is not None and found.event["status"] == "failed"
    assert (requested.state / NOTE).exists()


def test_delayed_recheck_retries_transient_oserror_until_back_within(
    requested: Installed, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_services = _cmd_common.cycle_services
    monkeypatch.setattr(
        _cmd_common,
        "cycle_console",
        lambda wait: Console(print, lambda: 1010, lambda: 0.0, lambda _s: None, wait),
    )
    cycle_request_start.save(requested.state / NOTE, cycle_request_start.Note(ID, 1000))

    def flaky_services(*args: object) -> object:
        raise OSError("config swapped mid-read")

    monkeypatch.setattr(_cmd_common, "cycle_services", flaky_services)
    assert _cmd_cycle.confirm_after_request() == 0
    assert (requested.state / NOTE).exists()
    assert not (requested.state / HISTORY).exists()
    assert [r for r in requested.reports if r[0] != "tick"] == []

    monkeypatch.setattr(_cmd_common, "cycle_services", real_services)
    requested.wire.running("alder", "new-alder", f"cycle {ID[:8]}")
    requested.wire.running("birch", "new-birch", f"cycle {ID[:8]}")
    assert _cmd_cycle.confirm_after_request() == 0
    assert not (requested.state / NOTE).exists()
    assert (requested.state / DONE).exists()
    rows = [
        r.entry.body
        for r in read(requested.state / HISTORY).records
        if r.entry.body.get("event") == "cycle-start"
    ]
    assert len(rows) == 1 and rows[0]["status"] == "back"


def test_delayed_recheck_fails_transient_oserror_once_past_back_within(
    requested: Installed, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1000 + cycle_request_start.BACK_WITHIN
    monkeypatch.setattr(
        _cmd_common,
        "cycle_console",
        lambda wait: Console(print, lambda: now, lambda: 0.0, lambda _s: None, wait),
    )
    cycle_request_start.save(requested.state / NOTE, cycle_request_start.Note(ID, 1000))

    def broken_services(*args: object) -> object:
        raise OSError("config unreadable")

    monkeypatch.setattr(_cmd_common, "cycle_services", broken_services)
    assert _cmd_cycle.confirm_after_request() == 0
    assert not (requested.state / NOTE).exists()
    rows = [
        r.entry.body
        for r in read(requested.state / HISTORY).records
        if r.entry.body.get("event") == "cycle-start"
    ]
    assert len(rows) == 1 and rows[0]["status"] == "failed"
    assert len([r for r in requested.reports if r[0] != "tick"]) == 1


def test_delayed_recheck_is_silent_on_busy_lock(requested: Installed) -> None:
    cycle_request_start.save(
        requested.state / NOTE, cycle_request_start.Note(ID, int(time.time()) - 10)
    )
    policy = service_policy.installed_policy()
    paths = _cmd_common.service_clock_paths()
    with lock(requested.state / LOCK):
        assert _cmd_cycle.confirm_after_request() == 0
        assert (requested.state / NOTE).exists()
        assert not (requested.state / HISTORY).exists()
        assert _cmd_cycle.request_start_step(policy, paths, only_recheck=False) == (
            cycle_request_start.Step({"status": "busy-lock"})
        )


def test_cycle_lock_waits_for_release_and_times_out(requested: Installed) -> None:
    paths = _cmd_common.service_clock_paths()
    held = threading.Event()
    released = threading.Event()

    def hold() -> None:
        with lock(requested.state / LOCK):
            held.set()
            time.sleep(0.2)
        released.set()

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(timeout=2.0)
    try:
        started = time.monotonic()
        with _cmd_common.cycle_lock(paths, wait=1.0):
            assert released.is_set()
        assert time.monotonic() - started >= 0.15
    finally:
        thread.join(timeout=2.0)

    with lock(requested.state / LOCK):
        started = time.monotonic()
        with pytest.raises(_cmd_common.CycleBusy), _cmd_common.cycle_lock(paths, wait=0.15):
            pytest.fail("lock should not have been acquired")
        assert 0.1 <= time.monotonic() - started < 1.0


def test_manual_cycle_start_waits_for_release_and_respects_wait_deadline(
    stopped: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    stopped.wire.running("alder", "new-alder", f"cycle {ID[:8]}")
    stopped.wire.running("birch", "new-birch", f"cycle {ID[:8]}")
    with lock(stopped.state / LOCK):
        started = time.monotonic()
        assert main(["cycle", "start", "--wait", "0"]) == 2
        assert time.monotonic() - started < 1.0
        assert "another cycle command" in capsys.readouterr().err

    held = threading.Event()
    released = threading.Event()

    def hold() -> None:
        with lock(stopped.state / LOCK):
            held.set()
            time.sleep(0.2)
        released.set()

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(timeout=2.0)
    try:
        assert main(["cycle", "start", "--wait", "5"]) == 0
        assert released.is_set()
    finally:
        thread.join(timeout=2.0)


def test_restart_uses_bounded_cycle_lock_wait(
    stopped: Installed, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[float] = []

    @contextmanager
    def record_turn(_paths: object, *, wait: float = 0.0) -> Iterator[None]:
        seen.append(wait)
        raise _cmd_common.CycleBusy("busy")
        yield

    monkeypatch.setattr(_cmd_restart, "restart_turn", record_turn)
    args = argparse.Namespace(agent="alder", force=False, force_unseen=False, json=False)
    with pytest.raises(_cmd_common.CycleBusy):
        _cmd_restart.apply_restart(args)
    assert seen == [_cmd_common.CYCLE_LOCK_WAIT]


def _lane_parts(
    tmp_path: Path, cfg: clock_service.ClockServiceConfig, *, as_clock: bool = True
) -> tuple[_cmd_clock_service._StepBuildContext, _cmd_clock_service._RuntimeCommands]:
    runtime = _cmd_clock_service._RuntimeCommands(
        python=Path(sys.executable),
        monitored_entrypoint=None,
        pinned_cmd=(sys.executable,),
        waiting_serve_cmd=(sys.executable,),
    )
    ctx = _cmd_clock_service._StepBuildContext(
        config=cfg,
        config_path=tmp_path / "clock-service.toml",
        home=tmp_path,
        as_clock=as_clock,
        base_env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
        caller_env={},
        python=Path(sys.executable),
        active_digest=_cmd_clock_service._ActiveConfigDigest(cfg.digest),
    )
    return ctx, runtime


def test_cycle_start_lane_due_in_handles_idle_paused_future_and_huge_asked_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    cfg = clock_service.parse_clock_service_config({}, tmp_path, "d" * 64)
    ctx, runtime = _lane_parts(tmp_path, cfg)
    paused = [False]
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("paused" if paused[0] else "allowed", ""),
    )
    real_lane = _cmd_clock_service._cycle_start_lane(ctx, runtime, state)
    assert real_lane.due_in is not None
    note = state / NOTE
    assert real_lane.due_in() == _cmd_clock_service.CYCLE_START_POLL_SECS
    cycle_request_start.arm(note, ID)
    assert real_lane.due_in() == _cmd_clock_service.CYCLE_START_POLL_SECS
    cycle_request_start.save(note, cycle_request_start.Note(ID, int(time.time()) + 3600))
    assert real_lane.due_in() == 0.0
    cycle_request_start.save(note, cycle_request_start.Note(ID, 10**400))
    assert real_lane.due_in() == 0.0
    cycle_request_start.save(note, cycle_request_start.Note(ID, int(time.time())))
    assert 0.0 < real_lane.due_in() <= _cmd_clock_service.CYCLE_START_POLL_SECS
    cycle_request_start.save(note, cycle_request_start.Note(ID, int(time.time()) - 10))
    paused[0] = True
    assert real_lane.due_in() == _cmd_clock_service.CYCLE_START_POLL_SECS
    paused[0] = False
    assert real_lane.due_in() == 0.0


def test_cycle_start_lane_confirms_promptly_with_300s_tick_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    entry = tmp_path / "entry"
    entry.write_text("#!/bin/sh\nexit 0\n")
    entry.chmod(0o755)
    tick_runs = tmp_path / "ticks"
    confirm_runs = tmp_path / "confirms"
    script = tmp_path / "step.py"
    script.write_text(
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "mode, marker, note = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])\n"
        "with marker.open('a') as f: f.write('1\\n')\n"
        "if mode == 'tick':\n"
        "    tmp = note.with_suffix('.tmp')\n"
        f"    tmp.write_text(json.dumps({{'version': 1, 'cycle': '{ID}', 'asked_at': int(time.time()) - 10}}))\n"
        "    os.chmod(tmp, 0o600)\n"
        "    os.replace(tmp, note)\n"
        "elif mode == 'confirm' and note.exists():\n"
        "    note.unlink()\n"
    )
    note = state / NOTE
    cfg = clock_service.parse_clock_service_config({}, tmp_path, "d" * 64)
    ctx, runtime = _lane_parts(tmp_path, cfg)
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", ""),
    )
    monkeypatch.setattr(_cmd_clock_service, "CYCLE_START_POLL_SECS", 0.1)
    fast_lane = _cmd_clock_service._cycle_start_lane(ctx, runtime, state)
    assert fast_lane.due_in is not None
    spec = supervisor.SupervisorSpec(
        state_dir=state,
        log_dir=logs,
        entrypoint=entry,
        timing=supervisor.SupervisorTiming(
            poll_secs=0.05, term_grace_secs=1.0, shutdown_grace_secs=1.0, drain_limit_secs=2.0
        ),
        timed_lanes=(
            supervisor.TimedLaneSpec(
                name="tick",
                interval_secs=300.0,
                steps=(
                    supervisor.StepSpec(
                        name="tick",
                        argv=(sys.executable, str(script), "tick", str(tick_runs), str(note)),
                        env={"PATH": os.environ["PATH"]},
                        timeout_secs=5.0,
                        log_name="tick.log",
                    ),
                ),
                primary_step="tick",
            ),
            supervisor.TimedLaneSpec(
                name=fast_lane.name,
                interval_secs=fast_lane.interval_secs,
                steps=(
                    supervisor.StepSpec(
                        name=fast_lane.steps[0].name,
                        argv=(sys.executable, str(script), "confirm", str(confirm_runs), str(note)),
                        env={"PATH": os.environ["PATH"]},
                        timeout_secs=5.0,
                        log_name=fast_lane.steps[0].log_name,
                    ),
                ),
                primary_step=fast_lane.primary_step,
                due_in=fast_lane.due_in,
            ),
        ),
        always_on_lanes=(),
    )
    results: list[int] = []
    thread = threading.Thread(target=lambda: results.append(supervisor.run_supervisor(spec)))
    thread.start()
    try:
        deadline = time.monotonic() + 5.0
        while (not confirm_runs.exists() or note.exists()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not note.exists()
        assert len(tick_runs.read_text().splitlines()) == 1
        assert len(confirm_runs.read_text().splitlines()) == 1
    finally:
        entry.write_text("#!/bin/sh\nexit 1\n")
        entry.chmod(0o755)
        thread.join(timeout=5.0)
    assert results == [0]


def test_build_lanes_avoids_colliding_with_extra_job_named_cycle_start(tmp_path: Path) -> None:
    injector = tmp_path / "injector"
    injector.write_text("#!/bin/sh\nexit 0\n")
    injector.chmod(0o755)
    job = tmp_path / "job"
    job.write_text("#!/bin/sh\nexit 0\n")
    job.chmod(0o755)
    cfg = clock_service.parse_clock_service_config(
        {
            "injector": {"command": [str(injector)]},
            "timed_jobs": [
                {
                    "name": "cycle-start",
                    "argv": [str(job)],
                    "interval_secs": 60,
                    "timeout_secs": 30,
                    "required_secrets": ["CUSTOM_TOKEN"],
                },
                {
                    "name": "cycle-start-2",
                    "argv": [str(job)],
                    "interval_secs": 60,
                    "timeout_secs": 30,
                },
            ],
        },
        tmp_path,
        "d" * 64,
    )
    ctx, runtime = _lane_parts(tmp_path, cfg)
    timed, always_on = _cmd_clock_service._build_lanes(
        ctx, runtime, tmp_path / ".config", tmp_path / "s"
    )
    spec = supervisor.SupervisorSpec(
        state_dir=tmp_path / "s",
        log_dir=tmp_path / "logs",
        entrypoint=None,
        timing=supervisor.SupervisorTiming(
            poll_secs=0.05, term_grace_secs=1.0, shutdown_grace_secs=1.0, drain_limit_secs=2.0
        ),
        timed_lanes=timed,
        always_on_lanes=always_on,
    )
    supervisor._validate_spec(spec)
    by_name = {lane.name: lane for lane in timed}
    assert by_name["cycle-start"].steps[0].secret_env_builder is not None
    assert by_name["cycle-start"].steps[0].use_injector_fds is True
    assert by_name["cycle-start-3"].steps[0].secret_env_builder is None
    assert by_name["cycle-start-3"].steps[0].argv == (
        sys.executable,
        "-I",
        "-B",
        "-m",
        "slimemold.commands.cycle",
    )


def test_build_lanes_adds_cycle_start_lane_only_for_as_clock(tmp_path: Path) -> None:
    cfg = clock_service.parse_clock_service_config({}, tmp_path, "d" * 64)
    for as_clock in (True, False):
        ctx, runtime = _lane_parts(tmp_path, cfg, as_clock=as_clock)
        timed, _ = _cmd_clock_service._build_lanes(
            ctx, runtime, tmp_path / ".config", tmp_path / "s"
        )
        found = [lane for lane in timed if lane.name == _cmd_clock_service.CYCLE_START_LANE]
        if as_clock:
            (lane,) = found
            assert lane.skip_while_paused is True
            assert lane.interval_secs == _cmd_clock_service.CYCLE_START_POLL_SECS
            assert lane.steps[0].argv == (
                sys.executable,
                "-I",
                "-B",
                "-m",
                "slimemold.commands.cycle",
            )
            assert lane.steps[0].log_name == "tick.log"
            assert lane.steps[0].preserve_on_drain is True
        else:
            assert found == []
