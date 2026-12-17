import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cycle_wire import CLOCK, ID, Wire
from dispatch_fixture import Worker
from slimemold import cli, clock_install, service_policy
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
