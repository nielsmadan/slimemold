import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cycle_wire import CLOCK, ID, SOCKET, Wire
from slimemold import cli, clock_install, service_policy, terminal
from slimemold.alerts import lock
from slimemold.cli import main
from slimemold.cycle_record import LOCK, NAME, Asked, Cycle, load, save
from slimemold.cycle_shutdown import Console
from slimemold.cycle_start import ALONE, DONE
from slimemold.self_exit import Process
from test_terminal import BEGAN, STARTED, Bound, store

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
        path.write_text(
            'agents_dir = "agents"\nprompt_dir = "prompts"\nwrapper_dir = "wrap"\n'
            'bellhop_config = "../bellhop/config.toml"\ndefault_cwd = "work"\n'
            f"clock_recipients = {recipients}\n[homes]\n"
        )


@pytest.fixture
def installed(tmp_path: Path, marker_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Installed:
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
    monkeypatch.setattr(cli, "processes", lambda: dict(found.table))
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("slimemold.clock_io.subprocess.run", found.wire)

    def never(*args: object, **kwargs: object) -> None:
        pytest.fail(f"a test reached a real end of a session: {args}")

    monkeypatch.setattr(terminal, "command", never)

    def leaves_when_rung(argv: list[str]) -> None:
        if argv[0] == "bellhop":
            found.table.pop({"0a0a0a0a-aaaa": 100, "0b0b0b0b-bbbb": 200}[argv[2]])

    found.wire.before = leaves_when_rung
    return found


def test_the_command_asks_the_fleet_as_the_clock_from_the_service_environment(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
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

    monkeypatch.setattr(cli, "processes", stuck)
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
        refused(capsys, installed, "another cycle command is running")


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
    (installed.home / ".config/slimemold/agents").mkdir()
    (installed.home / ".config/slimemold/work").mkdir()
    panes = Panes(installed)
    monkeypatch.setattr(terminal, "command", panes)
    passed = [0.0]

    def sleep(seconds: float) -> None:
        passed[0] += seconds

    monkeypatch.setattr(
        cli,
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
    installed: Installed, staying: Panes, capsys: pytest.CaptureFixture[str]
) -> None:
    (installed.home / ".config/slimemold/agents").rmdir()
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 3
    unread = capsys.readouterr().out.splitlines()[-2]
    assert unread.startswith("Nobody is ended by force: ") and "agents" in unread
    assert staying.closed() == []


def test_with_force_an_unreadable_record_of_forced_ends_stops_the_run_before_anyone_is_asked(
    installed: Installed, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.state.mkdir(parents=True)
    record = installed.state / FORCED_NAME
    record.write_text("{")
    record.chmod(0o600)
    assert main(["cycle", "shutdown", "--wait", "90", "--force"]) == 1
    assert "unreadable record of forced ends" in capsys.readouterr().err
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

    monkeypatch.setattr(cli, "cycle_console", interrupted)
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
        cli,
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


def test_without_force_the_same_run_ends_nobody(
    installed: Installed, staying: Panes, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["cycle", "shutdown", "--wait", "90"]) == 3
    assert staying.ran == []
    assert sorted(installed.table) == [1, 50, 60, 100, 200, os.getpid()]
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
        cli,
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
        cli,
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
        start_refused(capsys, stopped, "another cycle command is running")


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

    monkeypatch.setattr(cli, "send", broken)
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
