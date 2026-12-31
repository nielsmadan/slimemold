import contextlib
import fcntl
import io
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

import pytest

from fixtures.provider_fixture import record, waits
from fixtures.rules_fixture import install_list
from slimemold.cli import main
from slimemold.config import clock_install, service_policy
from slimemold.config.clock_install import ClockInstallation
from slimemold.diagnostics import (
    alert_copies,
    cleanup_store,
    digest_rate_limits,
    leftover_alerts,
    leftover_coverage,
    resource_history,
)
from slimemold.providers import pace, pace_config
from slimemold.reviews import task_list
from slimemold.reviews.updates import Entry as Waiting
from slimemold.reviews.updates import Leftover
from slimemold.reviews.updates import Settings as UpdateSettings
from slimemold.reviews.updates import save as save_updates
from slimemold.runtime.resource_sample import Sample
from slimemold.runtime.self_exit import Process
from slimemold.runtime.store import (
    NAME,
    Entry,
    Page,
    append,
    connect,
    finished_after,
    new_run_id,
    read,
    record_observation,
)
from slimemold.scheduler.clock_io import BOARD_SECONDS, JSON, Services, request
from slimemold.scheduler.journal import Intent
from slimemold.scheduler.nudge import State
from slimemold.sessions import terminal

RECIPIENTS = 'clock_recipients = ["sample"]\n'
START = ["policy", "start-check", "--json"]
RUN = subprocess.run


@pytest.fixture
def policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    anchor = tmp_path / "etc"
    directory = anchor / "slimemold"
    directory.mkdir(parents=True, mode=0o700)
    path = directory / "clock.toml"
    path.write_text(RECIPIENTS)
    monkeypatch.setattr(
        service_policy, "installed_policy", lambda: service_policy.read_policy(anchor, os.getuid())
    )
    return path


def set_marker(policy: Path, marker: Path) -> None:
    policy.write_text(RECIPIENTS + f"pause_marker = {json.dumps(str(marker))}\n")


@pytest.fixture
def clock_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    config = home / ".config/slimemold/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        'agents_dir = "agents"\nprompt_dir = "prompts"\nwrapper_dir = "wrap"\n'
        'bellhop_config = "../bellhop/config.toml"\ndefault_cwd = "work"\n'
        'schedule_file = "schedule.jsonl"\nclock_recipients = ["sample"]\n'
        '[homes]\n[nudge]\nmembers = ["sample"]\n'
    )
    config.with_name("schedule.jsonl").write_text("")
    monkeypatch.setattr(service_policy, "service_home", lambda: home)
    monkeypatch.setattr(clock_install, "SYSTEM_AGENTS", tmp_path / "system-agents")
    monkeypatch.setenv("HOME", str(tmp_path / "alternate-home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "alternate-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "alternate-state"))

    def unexpected(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        pytest.fail(f"unexpected service call: {argv}")

    monkeypatch.setattr("slimemold.scheduler.clock_io.subprocess.run", unexpected)
    service_call = Services.call

    def no_recovery_candidates(self: Services, *args: str, timeout: float = BOARD_SECONDS) -> JSON:
        if args[:5] == ("callboard", "--as", "slimemold-clock", "admin", "recovery-candidates"):
            return {
                "schema_version": 1,
                "status": "ok",
                "warnings": [],
                "candidates": [],
                "next_cursor": None,
                "incomplete": False,
                "skipped": [],
            }
        return service_call(self, *args, timeout=timeout)

    monkeypatch.setattr(Services, "call", no_recovery_candidates)
    return home / ".local/state/slimemold/clock"


def check(capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, object]]:
    code = main(START)
    return code, dict(json.loads(capsys.readouterr().out))


def test_start_check_distinguishes_unconfigured_clear_and_paused(
    policy: Path, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check(capsys) == (
        0,
        {"schema_version": 1, "decision": "allowed", "reason": "pause marker not configured"},
    )
    marker = marker_dir / "paused"
    set_marker(policy, marker)
    assert check(capsys) == (
        0,
        {"schema_version": 1, "decision": "allowed", "reason": "pause marker absent"},
    )
    marker.symlink_to(marker_dir / "missing")
    assert check(capsys) == (
        75,
        {"schema_version": 1, "decision": "paused", "reason": "pause marker present"},
    )
    assert marker.readlink() == marker_dir / "missing"


def test_invalid_policy_is_unavailable_not_an_intentional_pause(
    policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    policy.write_text(RECIPIENTS + 'pause_marker = "relative"\n')
    code, report = check(capsys)
    assert (code, report["schema_version"], report["decision"]) == (69, 1, "unavailable")
    assert "absolute file path" in str(report["reason"])


def test_start_check_reports_unavailable_when_the_marker_directory_is_missing(
    policy: Path, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    set_marker(policy, marker_dir / "missing/paused")
    code, report = check(capsys)
    assert (code, report["decision"]) == (69, "unavailable")
    assert "cannot trust pause marker directory" in str(report["reason"])


@pytest.mark.parametrize("command", ["tick", "nudge"])
def test_a_paused_service_records_an_observation_but_not_a_run_or_rotation(
    command: str,
    clock_home: Path,
    policy: Path,
    marker_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = marker_dir / "paused"
    set_marker(policy, marker)
    marker.write_text("held")
    clock_home.mkdir(parents=True)
    rotation = clock_home / "nudge.json"
    State(turn=1).save(rotation)
    before = rotation.read_bytes()

    assert main([command, "--as-clock", "--apply"]) == 0

    result = json.loads(capsys.readouterr().out)
    assert (result["event"], result["status"], result["decision"], result["reason"]) == (
        command,
        "paused",
        "paused",
        "pause marker present",
    )
    page = read(clock_home / NAME)
    (entry,) = (record.entry for record in page.records)
    assert (entry.kind, entry.at, entry.body) == ("event", result["at"], result)
    assert page.problems == []
    assert sorted(p.name for p in clock_home.iterdir()) == [NAME, "nudge.json"]
    assert rotation.read_bytes() == before
    assert marker.read_text() == "held"


@pytest.mark.parametrize("command", ["tick", "nudge"])
def test_an_unavailable_marker_is_a_service_hold_not_a_failed_run(
    command: str,
    clock_home: Path,
    policy: Path,
    marker_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    set_marker(policy, marker_dir / "missing/paused")
    assert main([command, "--as-clock", "--apply"]) == 0
    event = json.loads(capsys.readouterr().out)
    assert (event["event"], event["status"], event["decision"]) == (
        command,
        "paused",
        "unavailable",
    )
    assert "cannot trust pause marker directory" in event["reason"]
    (record,) = read(clock_home / NAME).records
    assert (record.entry.kind, record.entry.body) == ("event", event)


def test_paused_preview_does_not_create_history(
    clock_home: Path, policy: Path, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = marker_dir / "paused"
    marker.touch()
    set_marker(policy, marker)
    assert main(["tick", "--as-clock"]) == 0
    event = json.loads(capsys.readouterr().out)
    assert (event["status"], event["apply"]) == ("paused", False)
    assert not clock_home.exists()


def test_a_history_write_error_does_not_turn_a_pause_into_a_failed_run(
    clock_home: Path, policy: Path, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    set_marker(policy, marker_dir / "missing/paused")
    clock_home.mkdir(parents=True)
    store = clock_home / NAME
    store.write_bytes(b"not a database")
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    result = capsys.readouterr()
    assert json.loads(result.out)["status"] == "paused"
    assert json.loads(result.err)["event"] == "pause-history"
    assert store.read_bytes() == b"not a database"


def test_unreadable_policy_is_still_counted_as_a_failed_run(
    clock_home: Path, policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    policy.unlink()
    assert main(["tick", "--as-clock", "--apply"]) == 1
    error = json.loads(capsys.readouterr().err)
    start, event, finish = (record.entry for record in read(clock_home / NAME).records)
    assert error["status"] == "error"
    assert (start.kind, start.body["service"], event.body, finish.body["exit"]) == (
        "run-start",
        True,
        error,
        1,
    )


def test_removing_the_marker_allows_the_next_service_tick(
    clock_home: Path, policy: Path, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = marker_dir / "paused"
    set_marker(policy, marker)
    marker.touch()
    args = ["tick", "--as-clock", "--apply"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "paused"
    marker.unlink()
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["due"] == 0
    entries = [r.entry for r in read(clock_home / NAME).records]
    assert [entry.kind for entry in entries] == ["event", "run-start", "event", "run-finish"]
    assert entries[-1].body["exit"] == 0


def test_interactive_tick_remains_available_during_a_service_pause(
    tmp_path: Path, policy: Path, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = marker_dir / "paused"
    marker.touch()
    set_marker(policy, marker)
    schedule = tmp_path / "schedule.jsonl"
    schedule.write_text("")
    state = tmp_path / "interactive-state"
    assert main(["tick", "--schedule", str(schedule), "--state-dir", str(state), "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["due"] == 0
    run = read(state / NAME).records[0].entry
    assert (run.kind, run.body["service"]) == ("run-start", False)


def old_run(name: str, at: int = 100, *, service: bool = True) -> list[Entry]:
    start = {"job": "clock-nudge", "version": "1.2.3", "service": service, "pid": 1}
    return [
        Entry(at, name, None, "run-start", start),
        Entry(at + 1, name, None, "run-finish", {"exit": 0}),
    ]


def seed_old_history(clock_home: Path) -> None:
    with closing(connect(clock_home / NAME)) as connection:
        day = 24 * 60 * 60
        last_month = old_run("last_month", int(time.time()) - 29 * day, service=False)
        for entry in [*old_run("old"), *old_run("old_manual", service=False), *last_month]:
            append(connection, entry)


def run_ids(clock_home: Path) -> list[str]:
    return [r.entry.run_id for r in read(clock_home / NAME).records]


def without_nudges(clock_home: Path) -> None:
    config = clock_home.parents[3] / ".config/slimemold/config.toml"
    config.write_text(config.read_text().replace('[nudge]\nmembers = ["sample"]\n', ""))


@pytest.mark.parametrize("installed", [True, False])
def test_service_subprocess_path_is_provisioned_not_inherited(
    clock_home: Path, policy: Path, monkeypatch: pytest.MonkeyPatch, installed: bool
) -> None:
    path = "/usr/local/libexec/example:/usr/bin:/bin"
    source = ClockInstallation("org.example.slimemold-tick", path) if installed else None
    monkeypatch.setattr(clock_install, "discover", lambda home, uid: source)
    monkeypatch.setenv("PATH", "/untrusted/caller/bin")
    monkeypatch.setenv("GH_TOKEN", "fixture-not-a-credential")
    calls: list[tuple[list[str], dict[str, str]]] = []

    def sessions(
        argv: list[str], *, env: dict[str, str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append((argv, env))
        return subprocess.CompletedProcess(argv, 0, '{"status":"ok","sessions":[]}', "")

    monkeypatch.setattr("slimemold.scheduler.clock_io.subprocess.run", sessions)
    assert main(["nudge", "--as-clock"]) == 0
    assert calls == [
        (
            ["bellhop", "sessions", "--json"],
            {
                "HOME": str(clock_home.parents[3]),
                "PATH": path if installed else os.defpath,
                "LANG": "en_US.UTF-8",
            },
        )
    ]


def test_an_invalid_installed_path_fails_the_service_run_before_any_service_call(
    clock_home: Path,
    policy: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        clock_install,
        "discover",
        lambda home, uid: ClockInstallation("sample.clock", "/bin:relative"),
    )
    assert main(["nudge", "--as-clock", "--apply"]) == 1
    error = json.loads(capsys.readouterr().err)
    start, event, finish = (record.entry for record in read(clock_home / NAME).records)
    assert (start.body["service"], event.body, finish.body["exit"]) == (True, error, 1)
    assert error["error"] == "clock LaunchAgent PATH must contain only absolute directories"


def test_service_nudge_records_missing_resource_sampler(
    clock_home: Path, policy: Path, marker_dir: Path
) -> None:
    without_nudges(clock_home)
    config = clock_home.parents[3] / ".config/slimemold"
    (config / "resources.toml").write_text('monitor = "sample"')
    ledger = clock_home / "resources/delivery.sqlite3"
    marker = marker_dir / "paused"
    marker.touch()
    set_marker(policy, marker)
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    assert not ledger.exists()
    marker.unlink()
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    with closing(sqlite3.connect(ledger)) as db:
        assert db.execute("SELECT source FROM gaps").fetchall() == [("sampler",)]


def test_service_nudge_delivers_a_sustained_resource_finding(
    clock_home: Path, policy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    without_nudges(clock_home)
    config = clock_home.parents[3] / ".config/slimemold"
    (config / "resources.toml").write_text('monitor = "sample"')
    path = clock_home / "resources/readings.sqlite3"
    now = int(time.time())
    for minute in (0, 60):
        sample = Sample("test-boot", now - 60 + minute, 600 + minute, "critical", (), {}, ())
        assert resource_history.record(path, sample, {}, ())
    requests: list[list[str]] = []

    def launch(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        requests.append(args)
        assert args[:3] == ["bellhop", "launch", "sample"]
        assert "--no-wait" in args
        key = args[args.index("--key") + 1]
        assert key == args[args.index("--cause") + 1]
        assert "critical memory pressure" in args[args.index("--prompt") + 1]
        reply = {
            "status": "ok",
            "message": {
                "id": "bh_000000000001",
                "state": "sent",
                "sender": "slimemold-clock",
                "target": {"kind": "agent", "agent": "sample"},
                "key": key,
            },
        }
        return subprocess.CompletedProcess(args, 0, json.dumps(reply), "")

    monkeypatch.setattr("slimemold.scheduler.clock_io.subprocess.run", launch)
    waits(config, "sample")
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    assert requests == []
    record(config)
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    assert len(requests) == 1
    with closing(sqlite3.connect(path.with_name("delivery.sqlite3"))) as db:
        assert db.execute("SELECT stage FROM phases WHERE accepted IS NOT NULL").fetchall() == [
            ("critical",)
        ]


def test_a_service_nudge_prunes_runs_older_than_the_retention(
    clock_home: Path,
    policy: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    without_nudges(clock_home)
    seed_old_history(clock_home)
    launch_prunes: list[Path] = []

    def prune_launches(directory: Path, before: int) -> None:
        assert run_ids(clock_home)[:2] == ["last_month", "last_month"]
        launch_prunes.append(directory)

    monkeypatch.setattr("slimemold.sessions.launch_retention.prune", prune_launches)
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "disabled"
    assert len(set(run_ids(clock_home))) == 2
    assert launch_prunes == [clock_home / "launches"]


def test_a_service_nudge_prunes_old_child_run_logs_and_reports_a_failure(
    clock_home: Path,
    policy: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    without_nudges(clock_home)
    table = {os.getpid(): Process(1, datetime.fromtimestamp(1, UTC), "fixture")}
    monkeypatch.setattr("slimemold.sessions.launch_retention.processes", lambda: table)
    logs = clock_home / "child-runs"
    logs.mkdir(mode=0o700, parents=True)
    old, recent = (logs / f"alder.{digit * 32}.jsonl" for digit in "12")
    for path in (old, recent):
        path.write_text("{}\n")
    os.utime(old, (1, 1))
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    assert list(logs.iterdir()) == [recent]
    capsys.readouterr()

    logs.chmod(0o755)
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    error = json.loads(capsys.readouterr().err)
    assert (error["event"], error["status"]) == ("prune-child-runs", "error")


def test_a_service_nudge_delivers_close_nudges(
    clock_home: Path,
    policy: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    without_nudges(clock_home)
    called: list[Path] = []
    monkeypatch.setattr(
        "slimemold.commands.clock_jobs.deliver_close_nudges",
        lambda paths: called.append(paths.state_dir),
    )
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    assert called == [clock_home]


def test_a_service_nudge_reconciles_antigravity_ends(
    clock_home: Path,
    policy: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    without_nudges(clock_home)
    order: list[tuple[str, Path]] = []
    monkeypatch.setattr(
        "slimemold.commands.clock_jobs.reconcile_antigravity_ends",
        lambda paths, config, now: order.append(("reconcile", paths.state_dir)),
    )
    monkeypatch.setattr(
        "slimemold.commands.clock_jobs.prune_launches",
        lambda directory, before: order.append(("prune", directory)),
    )
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    assert order == [("reconcile", clock_home), ("prune", clock_home / "launches")]


@pytest.mark.parametrize(
    "args", [["tick", "--as-clock", "--apply"], ["nudge", "--apply"], ["nudge", "--as-clock"]]
)
def test_only_the_service_nudge_prunes(
    args: list[str], clock_home: Path, policy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    without_nudges(clock_home)
    seed_old_history(clock_home)
    monkeypatch.setenv("HOME", str(clock_home.parents[3]))
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.delenv("XDG_STATE_HOME")
    launch_prunes: list[Path] = []
    monkeypatch.setattr(
        "slimemold.sessions.launch_retention.prune",
        lambda directory, before: launch_prunes.append(directory),
    )
    assert main(args) == 0
    assert run_ids(clock_home)[:4] == ["old", "old", "old_manual", "old_manual"]
    assert launch_prunes == []


def test_a_store_that_is_busy_after_the_nudge_is_left_for_the_next_run(
    clock_home: Path,
    policy: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    without_nudges(clock_home)
    seed_old_history(clock_home)

    def busy(*args: object) -> int:
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error

    monkeypatch.setattr("slimemold.commands.clock_jobs.prune", busy)
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    assert capsys.readouterr().err == ""
    assert run_ids(clock_home)[:2] == ["old", "old"]


def test_a_failed_prune_is_reported_without_failing_the_nudge(
    clock_home: Path,
    policy: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    without_nudges(clock_home)
    seed_old_history(clock_home)

    def broken(*args: object) -> int:
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr("slimemold.commands.clock_jobs.prune", broken)
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    error = json.loads(capsys.readouterr().err)
    assert (error["event"], error["status"]) == ("prune-history", "error")
    assert "malformed" in error["error"]


def test_a_failed_launch_prune_does_not_skip_alert_handling(
    clock_home: Path,
    policy: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    without_nudges(clock_home)
    checked: list[Path] = []

    def unavailable(*args: object) -> None:
        raise subprocess.TimeoutExpired("fixture process observation", 3)

    monkeypatch.setattr("slimemold.sessions.launch_retention.prune", unavailable)
    monkeypatch.setattr(
        "slimemold.commands.clock_jobs.send_alerts",
        lambda paths, store, faults: checked.append(store),
    )
    assert main(["nudge", "--as-clock", "--apply"]) == 0
    error = json.loads(capsys.readouterr().err)
    assert (error["event"], error["status"]) == ("prune-launches", "error")
    assert checked == [clock_home / NAME]


def test_a_store_the_run_could_not_write_is_not_pruned(
    clock_home: Path, policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    without_nudges(clock_home)
    with closing(connect(clock_home / NAME)) as connection:
        connection.execute("PRAGMA user_version = 2")
    assert main(["nudge", "--as-clock", "--apply"]) == 1
    reported = [json.loads(line)["event"] for line in capsys.readouterr().err.splitlines()]
    assert reported == ["store"]


TICK = ["tick", "--as-clock", "--apply"]
NUDGE = ["nudge", "--as-clock", "--apply"]


class Alerting:
    def __init__(self, clock_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.config = clock_home.parents[3] / ".config/slimemold"
        self.position = clock_home / "alerts.json"
        self.sent = tmp_path / "alerts-sent"
        self.script = tmp_path / "stagedoor"
        self.store = clock_home / NAME
        self.record = (
            f'{{ echo "$@"; cat; echo; echo "$HOME"; }} >> {self.sent}\n'
            """echo '{"ok": true, "id": 1}'"""
        )
        without_nudges(clock_home)
        self.sender(self.record)
        monkeypatch.setattr("slimemold.diagnostics.alerts.SENDER", str(self.script))
        self.enable()

    def enable(self) -> None:
        (self.config / "alerts.toml").write_text('room = "sample-room"\n')

    def sender(self, body: str) -> None:
        self.script.write_text(f"#!/bin/sh\n{body}\n")
        self.script.chmod(0o700)

    def provision_sender(self, custom: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        shutil.copy(self.script, custom)
        self.sender("exit 42")
        monkeypatch.setattr(
            clock_install,
            "discover",
            lambda home, uid: ClockInstallation(
                "org.example.slimemold-tick", alert_command=str(custom)
            ),
        )

    def failed_tick(self) -> str:
        schedule = self.config / "schedule.jsonl"
        schedule.write_text("not a schedule\n")
        assert main(TICK) == 1
        schedule.write_text("")
        return read(self.store).records[-1].entry.run_id

    def messages(self) -> list[str]:
        return self.sent.read_text().splitlines() if self.sent.exists() else []

    def keys(self) -> list[str]:
        return [line.split()[-2] for line in self.messages()[::3]]


@pytest.fixture
def alerting(
    clock_home: Path, policy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Alerting:
    return Alerting(clock_home, tmp_path, monkeypatch)


def test_turning_alerts_on_sends_nothing_from_earlier_history(alerting: Alerting) -> None:
    alerting.failed_tick()
    assert main(NUDGE) == 0
    assert alerting.messages() == []
    last = read(alerting.store).records[-1].seq
    assert json.loads(alerting.position.read_text()) == {"after": last}


def test_a_hanging_limits_reader_leaves_the_clock_running_and_alerts_once_per_unknown_period(
    alerting: Alerting, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = alerting.config / pace_config.CONFIG
    settings = '[subscriptions.blue]\nprovider = "codex"\naccount = "account-3"\nweekly = "codex:primary"\n'
    command = [sys.executable, "-c", "import time; time.sleep(30)"]
    config.write_text(f"command = {json.dumps(command)}\n" + settings)
    monkeypatch.setattr(task_list, "SECONDS", 0.3)
    now = datetime(2026, 12, 26, 14, 50, tzinfo=UTC).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    start = time.monotonic()
    assert main(TICK) == 0
    assert time.monotonic() - start < 3
    assert main(NUDGE) == 0
    assert alerting.messages() == []
    now += 3599
    config.write_text('command = ["false"]\n' + settings)
    assert main(TICK) == 0
    assert main(NUDGE) == 0
    assert alerting.messages() == []
    now += 1
    assert main(NUDGE) == 0
    assert alerting.messages()[1] == "The usage figure for blue is unknown. See slimemold pace."

    fixture = Path(__file__).parents[1] / "fixtures" / "usage_limits.json"
    config.write_text(f"command = {json.dumps(['cat', str(fixture)])}\n" + settings)
    assert main(TICK) == 0
    assert main(NUDGE) == 0
    loaded = pace_config.load_settings(config)
    assert loaded is not None
    assert pace.standings(alerting.store.parent, loaded, now)["blue"].known
    config.write_text('command = ["false"]\n' + settings)
    assert main(TICK) == 0
    assert main(NUDGE) == 0
    assert pace.standings(alerting.store.parent, loaded, now)["blue"].known
    now += 3600
    for _ in range(2):
        assert main(TICK) == 0
        assert main(NUDGE) == 0
    first, second = alerting.keys()
    assert first != second and first.startswith("slimemold-pace-")
    assert (
        alerting.messages()[1::3]
        == ["The usage figure for blue is unknown. See slimemold pace."] * 2
    )


def test_a_later_alert_waits_for_the_figure_to_reach_that_age_and_only_goes_to_the_room(
    alerting: Alerting, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = Path(__file__).parents[1] / "fixtures" / "usage_limits.json"
    config = alerting.config / pace_config.CONFIG
    config.write_text(
        f"command = {json.dumps(['cat', str(fixture)])}\n"
        'alert_after_minutes = 120\n[subscriptions.blue]\nprovider = "codex"\n'
        'account = "account-3"\nweekly = "codex:primary"\n'
    )
    copied: list[object] = []
    monkeypatch.setattr(
        "slimemold.commands.clock_jobs.copy_faults",
        lambda paths, faults, *a, **kw: copied.extend(faults),
    )
    fetched = datetime(2026, 12, 26, 15, 48, 18, tzinfo=UTC).timestamp()
    now = fetched + 3601
    monkeypatch.setattr(time, "time", lambda: now)
    assert main(TICK) == 0
    settings = pace_config.load_settings(config)
    assert settings is not None
    assert pace.standings(alerting.store.parent, settings, now)["blue"].known is False
    now = fetched + 7199
    assert main(NUDGE) == 0
    assert alerting.messages() == []
    now += 1
    assert main(NUDGE) == 0
    assert alerting.messages()[1::3] == [
        "The usage figure for blue is unknown. See slimemold pace."
    ]
    assert copied == []


def test_a_damaged_pace_file_is_reported_once_and_the_next_read_restores_it(
    alerting: Alerting, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = alerting.config / pace_config.CONFIG
    fixture = Path(__file__).parents[1] / "fixtures" / "usage_limits.json"
    config.write_text(
        f"command = {json.dumps(['cat', str(fixture)])}\n"
        '[subscriptions.blue]\nprovider = "codex"\naccount = "account-3"\nweekly = "codex:primary"\n'
    )
    now = datetime(2026, 12, 26, 15, 50, tzinfo=UTC).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    directory = alerting.store.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    (directory / pace.NAME).write_text("{")
    (directory / pace.NAME).chmod(0o600)
    assert main(TICK) == 0
    assert json.loads(capsys.readouterr().err)["event"] == "pace"
    settings = pace_config.load_settings(config)
    assert settings is not None
    assert pace.standings(directory, settings, now)["blue"].used == 4
    assert main(TICK) == 0
    assert capsys.readouterr().err == ""


def test_turning_alerts_off_and_on_again_skips_what_failed_in_between(alerting: Alerting) -> None:
    assert main(NUDGE) == 0
    (alerting.config / "alerts.toml").unlink()
    alerting.failed_tick()
    assert main(NUDGE) == 0
    assert not alerting.position.exists()
    alerting.enable()
    assert main(NUDGE) == 0
    later = alerting.failed_tick()
    assert main(NUDGE) == 0
    assert alerting.keys() == [f"slimemold-run-{later}"]


def test_a_failed_service_run_is_alerted_once_using_the_default_not_the_caller_sender(
    alerting: Alerting, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(clock_install.ALERT_COMMAND, "/untrusted/caller/adapter")
    assert main(NUDGE) == 0
    failed = alerting.failed_tick()
    assert (main(NUDGE), main(NUDGE)) == (0, 0)
    arguments, text, home = alerting.messages()
    assert arguments == f"send sample-room --from slimemold --key slimemold-run-{failed} --json"
    assert text.startswith("clock-tick failed with exit 1 at ") and text.endswith(
        " UTC: line 1: Expecting value: line 1 column 1 (char 0)"
    )
    assert home == str(alerting.config.parents[1])
    last = read(alerting.store).records[-1].seq
    assert json.loads(alerting.position.read_text()) == {"after": last}


def test_the_provisioned_alert_command_receives_the_legacy_wire_protocol(
    alerting: Alerting, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alerting.provision_sender(tmp_path / "notification adapter", monkeypatch)
    monkeypatch.setenv(clock_install.ALERT_COMMAND, "/untrusted/caller/adapter")
    assert main(NUDGE) == 0
    failed = alerting.failed_tick()
    assert (main(NUDGE), main(NUDGE)) == (0, 0)
    arguments, text, home = alerting.messages()
    assert arguments == f"send sample-room --from slimemold --key slimemold-run-{failed} --json"
    assert text.startswith("clock-tick failed with exit 1")
    assert home == str(alerting.config.parents[1])


def test_an_invalid_alert_command_leaves_the_notice_pending(
    alerting: Alerting, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(NUDGE) == 0
    before = alerting.position.read_bytes()
    alerting.failed_tick()
    capsys.readouterr()
    monkeypatch.setattr(
        clock_install,
        "discover",
        lambda home, uid: ClockInstallation("org.example.slimemold-tick", alert_command="relative"),
    )
    assert main(NUDGE) == 0
    event = json.loads(capsys.readouterr().err)
    assert (event["event"], event["status"], event["error"]) == (
        "alert",
        "error",
        "SLIMEMOLD_ALERT_COMMAND must be an absolute executable path without '..'",
    )
    assert alerting.position.read_bytes() == before


def test_an_unreadable_plist_leaves_alerts_pending_instead_of_using_the_default_sender(
    alerting: Alerting, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unreadable(home: Path, uid: int) -> ClockInstallation:
        raise ValueError("cannot read clock LaunchAgent: fixture read error")

    assert main(NUDGE) == 0
    failed = alerting.failed_tick()
    before = alerting.position.read_bytes()
    capsys.readouterr()
    with monkeypatch.context() as fault:
        fault.setattr(clock_install, "discover", unreadable)
        assert main(NUDGE) == 1
    error = json.loads(capsys.readouterr().err)
    assert (error["event"], error["error"]) == (
        "nudge",
        "cannot read clock LaunchAgent: fixture read error",
    )
    assert alerting.position.read_bytes() == before
    assert alerting.messages() == []

    assert main(NUDGE) == 0
    assert alerting.keys()[0] == f"slimemold-run-{failed}"


def test_an_alert_that_cannot_be_sent_is_reported_and_tried_again(
    alerting: Alerting, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(NUDGE) == 0
    before = alerting.position.read_text()
    failed = alerting.failed_tick()
    alerting.sender("echo no route >&2; exit 3")
    capsys.readouterr()
    assert main(NUDGE) == 0
    error = json.loads(capsys.readouterr().err)
    assert (error["event"], error["status"]) == ("alert", "error")
    assert error["error"] == f"{alerting.script} send exited 3: no route"
    assert alerting.position.read_text() == before
    alerting.sender(alerting.record)
    assert main(NUDGE) == 0
    assert alerting.keys() == [f"slimemold-run-{failed}"]


def test_a_send_whose_acknowledgement_is_lost_is_retried_under_the_same_key(
    alerting: Alerting,
) -> None:
    assert main(NUDGE) == 0
    failed = [alerting.failed_tick() for _ in range(5)]
    refusal = """echo '{"ok": false, "error": {"code": "busy", "permanent": false}}'"""
    alerting.sender(f"{alerting.record.splitlines()[0]}\n{refusal}\nexit 3")
    assert main(NUDGE) == 0
    alerting.sender(alerting.record)
    assert (main(NUDGE), main(NUDGE), main(NUDGE)) == (0, 0, 0)
    assert alerting.keys() == [f"slimemold-run-{run}" for run in [failed[0], *failed]]


def test_at_most_three_alerts_go_out_per_nudge_and_the_rest_follow(alerting: Alerting) -> None:
    assert main(NUDGE) == 0
    failed = [alerting.failed_tick() for _ in range(5)]
    assert main(NUDGE) == 0
    assert alerting.keys() == [f"slimemold-run-{run}" for run in failed[:3]]
    assert main(NUDGE) == 0
    assert alerting.keys() == [f"slimemold-run-{run}" for run in failed]


def test_a_forced_end_in_the_history_is_alerted_once_in_row_order_with_failed_runs(
    alerting: Alerting,
) -> None:
    assert main(NUDGE) == 0
    first = alerting.failed_tick()
    event = {
        "event": "cycle-forced",
        "at": 1_800_000_000,
        "cycle": "5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f",
        "agent": "alder",
        "session": "0a0a0a0a-aaaa",
        "harness": "claude",
        "rung": "unseen",
        "shown_for": None,
        "began": 1_800_000_000,
        "status": "ended",
        "closed": True,
        "unsaved": [],
        "unread_places": 0,
    }
    record_observation(alerting.store, 1_800_000_000, event)
    forced = read(alerting.store).records[-1].seq
    record_observation(alerting.store, 1_800_000_000, {"event": "other", "at": 1_800_000_000})
    second = alerting.failed_tick()
    assert (main(NUDGE), main(NUDGE)) == (0, 0)
    assert alerting.keys() == [
        f"slimemold-run-{first}",
        f"slimemold-forced-5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f-0a0a0a0a-aaaa-{forced}",
        f"slimemold-run-{second}",
    ]
    said = dict(zip(alerting.keys(), alerting.messages()[1::3], strict=True))
    assert said[alerting.keys()[1]].startswith("alder (0a0a0a0a) was ended by force: its pane")


def test_a_row_written_after_the_alert_step_began_reading_waits_for_the_next_nudge(
    alerting: Alerting, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(NUDGE) == 0
    before = json.loads(alerting.position.read_text())
    failed = alerting.failed_tick()
    with monkeypatch.context() as earlier:
        earlier.setattr("slimemold.commands.clock_jobs.latest_seq", lambda store: before["after"])
        assert main(NUDGE) == 0
    assert alerting.keys() == []
    assert json.loads(alerting.position.read_text()) == before
    assert main(NUDGE) == 0
    assert alerting.keys() == [f"slimemold-run-{failed}"]


def test_more_forced_ends_than_one_nudge_sends_follow_with_the_next_and_none_is_passed_over(
    alerting: Alerting,
) -> None:
    assert main(NUDGE) == 0
    sessions = [f"0{n}0{n}0{n}0{n}-aaaa" for n in range(5)]
    for session in sessions:
        event = {
            "event": "cycle-forced",
            "at": 1_800_000_000,
            "cycle": "5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f",
            "agent": "alder",
            "session": session,
            "harness": "claude",
            "rung": "confirmed",
            "shown_for": 75,
            "began": 1_800_000_000,
            "status": "ended",
            "closed": True,
            "unsaved": [],
            "unread_places": 0,
        }
        record_observation(alerting.store, 1_800_000_000, event)
    rows = [r.seq for r in read(alerting.store).records if r.entry.body.get("cycle")]
    keys = [
        f"slimemold-forced-5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f-{session}-{seq}"
        for session, seq in zip(sessions, rows, strict=True)
    ]
    assert main(NUDGE) == 0
    assert alerting.keys() == keys[:3]
    assert (main(NUDGE), main(NUDGE)) == (0, 0)
    assert alerting.keys() == keys


@pytest.mark.parametrize(("history_seconds", "send_timeout"), [(37.0, None), (30.0, 4.0)])
def test_history_alert_deadline_retries_from_the_first_unsent_key(
    history_seconds: float,
    send_timeout: float | None,
    alerting: Alerting,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert main(NUDGE) == 0
    before = json.loads(alerting.position.read_text())["after"]
    failed = alerting.failed_tick()
    with closing(sqlite3.connect(alerting.store)) as connection, connection:
        (start,) = connection.execute(
            "SELECT max(seq) FROM events WHERE kind = 'run-start'"
        ).fetchone()
        connection.execute("UPDATE events SET body = '{}' WHERE seq = ?", (start,))
    unreadable = f"slimemold-history-row-{start}"
    failure = f"slimemold-run-{failed}"
    elapsed = 0.0
    attempted: list[tuple[str, float]] = []

    def slow_history(path: Path, after: int) -> Page:
        nonlocal elapsed
        elapsed += history_seconds
        return finished_after(path, after)

    def exchange(
        argv: list[str], env: Mapping[str, str], text: str | None, timeout: float
    ) -> tuple[int, str, str]:
        nonlocal elapsed
        attempted.append((argv[-2], timeout))
        elapsed += min(timeout, 4.0)
        return 0, '{"ok": true, "id": 1}', ""

    with monkeypatch.context() as m:
        m.setattr("slimemold.commands.clock_jobs.time.monotonic", lambda: elapsed)
        m.setattr("slimemold.commands.clock_jobs.finished_after", slow_history)
        m.setattr("slimemold.diagnostics.alerts.exchange", exchange)
        assert main(NUDGE) == 0
    if send_timeout is None:
        assert attempted == []
        assert json.loads(alerting.position.read_text()) == {"after": before}
        pending = [unreadable, failure]
    else:
        assert attempted == [(unreadable, send_timeout)]
        assert json.loads(alerting.position.read_text()) == {"after": start}
        pending = [failure]
    assert main(NUDGE) == 0
    assert alerting.keys() == pending
    assert json.loads(alerting.position.read_text()) == {"after": read(alerting.store).last}


@pytest.mark.parametrize("damaged", ["not json", '{"other": 1}'])
def test_a_damaged_position_sends_one_alert_resets_and_resumes_usual_alerts(
    damaged: str, alerting: Alerting
) -> None:
    assert main(NUDGE) == 0
    alerting.failed_tick()
    alerting.position.write_text(damaged)
    assert main(NUDGE) == 0
    reset_to = read(alerting.store).records[-1].seq
    assert json.loads(alerting.position.read_text()) == {"after": reset_to}
    assert len(alerting.keys()) == 1
    assert alerting.keys()[0].startswith("slimemold-alerts-reset-")
    assert alerting.messages()[1] == (
        "The clock's alert position (alerts.json) was damaged and has been reset. "
        "Failures from just before may not have been reported."
    )
    assert main(NUDGE) == 0
    assert len(alerting.keys()) == 1
    later = alerting.failed_tick()
    assert main(NUDGE) == 0
    assert alerting.keys()[1:] == [f"slimemold-run-{later}"]


def test_a_second_damage_with_the_same_content_sends_a_new_key(alerting: Alerting) -> None:
    assert main(NUDGE) == 0
    alerting.position.write_text("")
    first = alerting.position.stat()
    assert main(NUDGE) == 0
    alerting.position.write_text("")
    os.utime(alerting.position, ns=(first.st_atime_ns, first.st_mtime_ns + 1))
    assert main(NUDGE) == 0
    assert len(alerting.keys()) == 2
    assert alerting.keys()[0] != alerting.keys()[1]


def test_a_failed_send_for_a_damaged_position_retries_under_the_same_key_and_then_stops(
    alerting: Alerting, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(NUDGE) == 0
    alerting.position.write_text("not json")
    alerting.sender(f"{alerting.record.splitlines()[0]}\necho no route >&2\nexit 3")
    capsys.readouterr()
    assert main(NUDGE) == 0
    error = json.loads(capsys.readouterr().err)
    assert (error["event"], error["status"]) == ("alert", "error")
    assert alerting.position.read_text() == "not json"
    assert len(alerting.keys()) == 1
    first_key = alerting.keys()[0]
    assert first_key.startswith("slimemold-alerts-reset-")

    alerting.sender(alerting.record)
    assert main(NUDGE) == 0
    reset_to = read(alerting.store).records[-1].seq
    assert json.loads(alerting.position.read_text()) == {"after": reset_to}
    assert main(NUDGE) == 0
    assert alerting.keys() == [first_key, first_key]
    later = alerting.failed_tick()
    assert main(NUDGE) == 0
    assert alerting.keys() == [first_key, first_key, f"slimemold-run-{later}"]


def test_a_damaged_position_with_a_permanent_send_refusal_resets_and_does_not_repeat(
    alerting: Alerting, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(NUDGE) == 0
    alerting.position.write_text("not json")
    refusal = {"code": "send_failed", "message": "telegram said no", "permanent": True}
    alerting.sender(f"echo '{json.dumps({'ok': False, 'error': refusal})}'\nexit 3")
    capsys.readouterr()
    assert main(NUDGE) == 0
    reset_to = read(alerting.store).records[-1].seq
    reported = json.loads(capsys.readouterr().err)
    assert (reported["event"], reported["status"]) == ("alert", "undeliverable")
    assert reported["key"].startswith("slimemold-alerts-reset-")
    assert json.loads(alerting.position.read_text()) == {"after": reset_to}
    alerting.sender(alerting.record)
    assert main(NUDGE) == 0
    assert alerting.messages() == []


def test_a_damaged_position_alert_is_copied_to_fault_agents(
    alerting: Alerting, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(NUDGE) == 0
    alerting.position.write_text("not json")
    copied: list[str] = []
    monkeypatch.setattr(
        "slimemold.commands.clock_jobs.copy_faults",
        lambda paths, faults, report, *, as_clock: copied.extend(alert.key for alert in faults),
    )
    assert main(NUDGE) == 0
    assert copied == alerting.keys()
    assert copied[0].startswith("slimemold-alerts-reset-")


def test_an_io_error_reading_the_position_sends_nothing_and_leaves_it_alone(
    alerting: Alerting, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(NUDGE) == 0
    alerting.position.unlink()
    alerting.position.mkdir()
    capsys.readouterr()
    assert main(NUDGE) == 0
    error = json.loads(capsys.readouterr().err)
    assert (error["event"], error["status"]) == ("alert", "error")
    assert alerting.messages() == []
    assert alerting.position.is_dir()

    alerting.position.rmdir()
    alerting.position.write_text("not json")
    alerting.position.chmod(0o000)
    try:
        capsys.readouterr()
        assert main(NUDGE) == 0
        error = json.loads(capsys.readouterr().err)
        assert (error["event"], error["status"]) == ("alert", "error")
        assert alerting.messages() == []
    finally:
        alerting.position.chmod(0o600)
    assert alerting.position.read_text() == "not json"


def test_a_failed_run_with_a_damaged_start_is_alerted_as_an_unreadable_row(
    alerting: Alerting,
) -> None:
    assert main(NUDGE) == 0
    alerting.failed_tick()
    with closing(sqlite3.connect(alerting.store)) as connection, connection:
        (start,) = connection.execute(
            "SELECT max(seq) FROM events WHERE kind = 'run-start'"
        ).fetchone()
        connection.execute("UPDATE events SET body = '{}' WHERE seq = ?", (start,))
    damaged = read(alerting.store).records[-1].entry.run_id
    assert (main(TICK), main(NUDGE)) == (0, 0)
    assert alerting.keys() == [f"slimemold-history-row-{start}", f"slimemold-run-{damaged}"]
    assert "unreadable (invalid run-start body)" in alerting.messages()[1]
    assert main(NUDGE) == 0
    assert len(alerting.keys()) == 2


@pytest.mark.parametrize(
    ("code", "status"), [("send_failed", "undeliverable"), ("send_uncertain", "uncertain")]
)
def test_an_outcome_stagedoor_keeps_for_a_key_is_reported_and_later_alerts_go_out(
    code: str, status: str, alerting: Alerting, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(NUDGE) == 0
    kept = alerting.failed_tick()
    refusal = {"code": code, "message": "telegram said no", "permanent": True}
    alerting.sender(f"echo '{json.dumps({'ok': False, 'error': refusal})}'\nexit 3")
    capsys.readouterr()
    assert main(NUDGE) == 0
    reported = json.loads(capsys.readouterr().err)
    assert {k: reported[k] for k in ("event", "status", "key", "error")} == {
        "event": "alert",
        "status": status,
        "key": f"slimemold-run-{kept}",
        "error": f"{code}: telegram said no",
    }
    alerting.sender(alerting.record)
    later = alerting.failed_tick()
    assert main(NUDGE) == 0
    assert alerting.keys() == [f"slimemold-run-{later}"]


@pytest.mark.parametrize(
    "refusal",
    [
        {"code": "unknown_room", "message": "no such room", "permanent": True},
        {"code": "send_failed", "message": "429", "permanent": False, "retry_after": 30},
    ],
)
def test_an_alert_refused_without_a_kept_outcome_stays_pending_until_it_goes_through(
    refusal: dict[str, object], alerting: Alerting, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(NUDGE) == 0
    before = alerting.position.read_text()
    pending = alerting.failed_tick()
    alerting.sender(f"echo '{json.dumps({'ok': False, 'error': refusal})}'\nexit 3")
    capsys.readouterr()
    assert main(NUDGE) == 0
    error = json.loads(capsys.readouterr().err)
    assert (error["status"], error["error"]) == (
        "error",
        f"{alerting.script} send exited 3: {refusal['code']}",
    )
    assert alerting.position.read_text() == before
    alerting.sender(alerting.record)
    assert main(NUDGE) == 0
    assert alerting.keys() == [f"slimemold-run-{pending}"]


def test_a_failed_finish_whose_start_became_unreadable_earlier_is_alerted_once(
    alerting: Alerting,
) -> None:
    insert = "INSERT INTO events (at, run_id, trigger_id, kind, body) VALUES (?, ?, NULL, ?, ?)"
    assert main(NUDGE) == 0
    with closing(sqlite3.connect(alerting.store)) as connection, connection:
        connection.execute(insert, (int(time.time()), "run_open", "run-start", "{}"))
    assert main(NUDGE) == 0
    with closing(sqlite3.connect(alerting.store)) as connection, connection:
        connection.execute(insert, (int(time.time()), "run_open", "run-finish", '{"exit": 1}'))
    assert (main(NUDGE), main(NUDGE)) == (0, 0)
    assert alerting.keys()[-1:] == ["slimemold-run-run_open"]
    assert alerting.keys().count("slimemold-run-run_open") == 1
    assert "start row is unreadable or missing" in alerting.messages()[-2]


def test_alerting_that_is_already_under_way_is_left_to_the_next_nudge(
    alerting: Alerting, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(NUDGE) == 0
    before = alerting.position.read_text()
    failed = alerting.failed_tick()
    capsys.readouterr()
    with (alerting.position.parent / "alerts.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert main(NUDGE) == 0
    assert (capsys.readouterr().err, alerting.messages()) == ("", [])
    assert alerting.position.read_text() == before
    assert main(NUDGE) == 0
    assert alerting.keys() == [f"slimemold-run-{failed}"]


def test_a_timed_out_sender_is_given_up_on_even_if_a_helper_keeps_its_output_open(
    alerting: Alerting, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(NUDGE) == 0
    alerting.failed_tick()
    helper = "import os, time; os.setsid(); time.sleep(20)"
    alerting.sender(f'{sys.executable} -c "{helper}" &\nsleep 30')
    monkeypatch.setattr("slimemold.diagnostics.alerts.SEND_TIMEOUT", 0.5)
    capsys.readouterr()
    began = time.monotonic()
    assert main(NUDGE) == 0
    assert time.monotonic() - began < 10
    assert "timed out" in json.loads(capsys.readouterr().err)["error"]


def test_a_hung_sender_is_stopped_with_everything_it_started(
    alerting: Alerting, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(NUDGE) == 0
    alerting.failed_tick()
    alerting.sender("sleep 30\necho late")
    monkeypatch.setattr("slimemold.diagnostics.alerts.SEND_TIMEOUT", 0.2)
    capsys.readouterr()
    began = time.monotonic()
    assert main(NUDGE) == 0
    assert time.monotonic() - began < 10
    assert "timed out" in json.loads(capsys.readouterr().err)["error"]


def test_without_an_alerts_file_nothing_is_sent_or_remembered(
    alerting: Alerting, capsys: pytest.CaptureFixture[str]
) -> None:
    (alerting.config / "alerts.toml").unlink()
    alerting.failed_tick()
    capsys.readouterr()
    assert main(NUDGE) == 0
    assert capsys.readouterr().err == ""
    assert not alerting.position.exists() and alerting.messages() == []


def leftover_report(*launches: int, reason: str = "unbound") -> dict[str, object]:
    return {
        "status": "ok",
        "issues": [],
        "findings": [
            {
                "id": f"sample.pi.{launch:032x}",
                "agent": "sample",
                "harness": "pi",
                "launch_id": f"{launch + 16:032x}",
                "reason": reason,
                "session_id": "fixture-session",
                "processes": [{"pid": launch + 10, "started_at": 1_800_000_000}],
            }
            for launch in launches
        ],
    }


@pytest.fixture
def leftover_reported(alerting: Alerting, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    assert main(NUDGE) == 0
    report = leftover_report(1)
    (alerting.config / leftover_alerts.CONFIG).write_text("enabled = true\n")

    def observe(directory: Path, store: Path, env: dict[str, str], timeout: float) -> object:
        assert directory == alerting.store.parent / "launches"
        assert store == alerting.store.parents[2] / "bellhop/bellhop.sqlite"
        assert env["HOME"] == str(alerting.config.parents[1])
        assert 0 < timeout <= leftover_alerts.SCAN_TIMEOUT
        return report

    monkeypatch.setattr(leftover_alerts, "observe", observe)
    return report


@pytest.mark.parametrize("opt_in", [None, "enabled = false\n"])
def test_leftover_inventory_is_not_read_without_opt_in(
    opt_in: str | None, alerting: Alerting, monkeypatch: pytest.MonkeyPatch
) -> None:
    if opt_in is not None:
        (alerting.config / leftover_alerts.CONFIG).write_text(opt_in)
    (alerting.config / leftover_coverage.CONFIG).write_text("enabled = true\n")

    def unexpected(*args: object) -> object:
        pytest.fail("leftover inventory read while disabled")

    monkeypatch.setattr(leftover_alerts, "observe", unexpected)
    assert main(NUDGE) == 0
    failed = alerting.failed_tick()
    assert main(NUDGE) == 0
    assert alerting.keys() == [f"slimemold-run-{failed}"]
    assert not alerting.position.with_name(leftover_alerts.STATE).exists()


def test_failed_runs_go_first_and_share_the_batch_with_leftovers(
    alerting: Alerting, leftover_reported: dict[str, object]
) -> None:
    leftover_reported.update(leftover_report(1, 2, 3))
    failed = [f"slimemold-run-{alerting.failed_tick()}" for _ in range(2)]
    state = alerting.position.with_name(leftover_alerts.STATE)
    assert main(NUDGE) == 0
    first = alerting.keys()[2:]
    assert alerting.keys()[:2] == failed
    assert len(first) == 1 and first[0].startswith("slimemold-leftover-")
    assert alerting.messages()[7] == (
        "sample: leftover pi launch 00000000000000000000000000000011 (no live binding). "
        "See slimemold health --json."
    )
    assert leftover_alerts.load_handled(state) == set(first)
    assert json.loads(alerting.position.read_text()) == {"after": read(alerting.store).last}

    assert main(NUDGE) == 0
    keys = alerting.keys()
    assert len(keys) == len(set(keys)) == 5
    assert leftover_alerts.load_handled(state) == set(keys[2:])

    leftover_reported.update(leftover_report(1, 2, 3, 4, reason="ended"))
    assert main(NUDGE) == 0
    assert alerting.keys()[:-1] == keys
    assert len(leftover_alerts.load_handled(state)) == 4
    assert "processes remain after the recorded end" in alerting.messages()[-2]


@pytest.mark.parametrize("status", ["partial", "unavailable"])
def test_an_incomplete_inventory_cannot_page_or_change_handled_keys(
    status: str, alerting: Alerting, leftover_reported: dict[str, object]
) -> None:
    assert main(NUDGE) == 0
    state = alerting.position.with_name(leftover_alerts.STATE)
    before = state.read_bytes()
    keys = alerting.keys()
    leftover_reported.update(leftover_report(2), status=status, issues=["inventory_changed"])
    assert main(NUDGE) == 0
    assert (alerting.keys(), state.read_bytes()) == (keys, before)


def test_leftover_alert_retry_uses_the_same_key_and_keeps_a_permanent_outcome(
    alerting: Alerting, leftover_reported: dict[str, object], capsys: pytest.CaptureFixture[str]
) -> None:
    record = alerting.record.splitlines()[0]
    alerting.sender(f"{record}\necho lost acknowledgment >&2\nexit 3")
    capsys.readouterr()
    state = alerting.position.with_name(leftover_alerts.STATE)
    assert main(NUDGE) == 0
    (key,) = alerting.keys()
    assert "lost acknowledgment" in json.loads(capsys.readouterr().err)["error"]
    assert not state.exists()

    kept = {"code": "send_uncertain", "message": "outcome unknown", "permanent": True}
    reply = json.dumps({"ok": False, "error": kept})
    alerting.sender(f"{record}\necho '{reply}'\nexit 3")
    assert main(NUDGE) == 0
    event = json.loads(capsys.readouterr().err)
    assert (event["event"], event["status"], event["key"]) == ("alert", "uncertain", key)
    assert leftover_alerts.load_handled(state) == {key}

    alerting.sender(alerting.record)
    leftover_reported.update(leftover_report(1, 2))
    assert main(NUDGE) == 0
    assert alerting.keys() == [key, key, *sorted(leftover_alerts.load_handled(state) - {key})]
    assert len(alerting.keys()) == 3


@pytest.mark.parametrize("full", [False, True])
def test_an_unusable_leftover_index_preserves_failed_run_delivery(
    full: bool,
    alerting: Alerting,
    leftover_reported: dict[str, object],
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = alerting.position.with_name(leftover_alerts.STATE)
    if full:
        keys = {f"slimemold-leftover-{value:064x}" for value in range(leftover_alerts.MAX_KEYS)}
        leftover_alerts.save_handled(state, keys)
        problem = "leftover alert state is full; kept existing keys"
    else:
        state.touch(mode=0o600)
        state.write_text('{"handled": [')
        problem = "unreadable leftover alert state; left alone"
    before = state.read_bytes()
    failed = alerting.failed_tick()
    capsys.readouterr()
    assert main(NUDGE) == 0
    error = json.loads(capsys.readouterr().err)
    assert (error["event"], error["status"], error["error"]) == ("alert", "error", problem)
    assert (alerting.keys(), state.read_bytes()) == ([f"slimemold-run-{failed}"], before)


def test_checking_the_marker_again_between_leftover_sends_preserves_the_next_one(
    alerting: Alerting, leftover_reported: dict[str, object], policy: Path, marker_dir: Path
) -> None:
    leftover_reported.update(leftover_report(1, 2))
    marker = marker_dir / "paused"
    set_marker(policy, marker)
    alerting.sender(f'{alerting.record}\ntouch "{marker}"')
    assert main(NUDGE) == 0
    (first,) = alerting.keys()
    state = alerting.position.with_name(leftover_alerts.STATE)
    assert leftover_alerts.load_handled(state) == {first}

    marker.unlink()
    alerting.sender(alerting.record)
    assert main(NUDGE) == 0
    again, second = alerting.keys()
    assert again == first and second != first
    assert leftover_alerts.load_handled(state) == {first, second}


def test_no_leftover_send_starts_after_the_observation_spends_the_budget(
    alerting: Alerting, leftover_reported: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    elapsed = 0.0

    def slow(*args: object) -> object:
        nonlocal elapsed
        elapsed += 40
        return leftover_reported

    monkeypatch.setattr(leftover_alerts, "observe", slow)
    monkeypatch.setattr("slimemold.commands.clock_jobs.time.monotonic", lambda: elapsed)
    assert main(NUDGE) == 0
    assert (alerting.keys(), alerting.position.with_name(leftover_alerts.STATE).exists()) == (
        [],
        False,
    )


FOUR_HOURS = 4 * 60 * 60
FIFTEEN_MINUTES = 15 * 60


def scan_through(clock: Callable[[int], None], start: int, through: int) -> None:
    for offset in (*range(start, through, FIFTEEN_MINUTES), through):
        clock(offset)
        assert main(NUDGE) == 0


@pytest.fixture
def coverage_clock(
    alerting: Alerting, leftover_reported: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> Callable[[int], None]:
    (alerting.config / leftover_coverage.CONFIG).write_text("enabled = true\n")
    leftover_reported.update(status="partial", issues=["incomplete_codex_launch"])
    observed = int(time.time())

    def at(offset: int) -> None:
        monkeypatch.setattr("slimemold.commands.clock_jobs.time.time", lambda: observed + offset)

    at(0)
    return at


@pytest.mark.parametrize("opt_in", [None, "enabled = false\n"])
def test_coverage_alert_requires_its_own_opt_in(
    opt_in: str | None,
    alerting: Alerting,
    leftover_reported: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if opt_in is not None:
        (alerting.config / leftover_coverage.CONFIG).write_text(opt_in)
    leftover_reported.update(status="partial", issues=["incomplete_codex_launch"])
    observed = int(time.time())
    for offset in (0, FOUR_HOURS):
        monkeypatch.setattr(
            "slimemold.commands.clock_jobs.time.time", lambda now=observed + offset: now
        )
        assert main(NUDGE) == 0
    assert (alerting.keys(), alerting.store.with_name(leftover_coverage.STATE).exists()) == (
        [],
        False,
    )


def test_coverage_alert_ages_and_rearms_only_after_complete_coverage(
    alerting: Alerting, leftover_reported: dict[str, object], coverage_clock: Callable[[int], None]
) -> None:
    first_seen = datetime.fromtimestamp(time.time(), UTC)
    scan_through(coverage_clock, 0, FOUR_HOURS - 1)
    assert alerting.keys() == []

    coverage_clock(FOUR_HOURS)
    leftover_reported.update(issues=["incomplete_codex_launch", "unmatched_live_binding"])
    assert main(NUDGE) == 0
    (first,) = alerting.keys()
    assert first.startswith("slimemold-leftover-coverage-")
    assert alerting.messages()[1] == (
        "Leftover-session coverage is partial. "
        f"Incomplete coverage first observed {first_seen:%Y-%m-%d %H:%M} UTC. "
        "Issues: incomplete_codex_launch, unmatched_live_binding. Individual leftover alerts "
        "are withheld. See slimemold health --json."
    )

    coverage_clock(2 * FOUR_HOURS)
    leftover_reported.update(status="unavailable", issues=["binding_snapshot_unavailable"])
    assert main(NUDGE) == 0
    leftover_reported.update(status="partial", issues=["inventory_changed"])
    scan_through(coverage_clock, 2 * FOUR_HOURS, 3 * FOUR_HOURS)
    assert alerting.keys() == [first]

    second_seen = datetime.fromtimestamp(time.time(), UTC)
    leftover_reported.update(leftover_report())
    assert main(NUDGE) == 0
    leftover_reported.update(status="partial", issues=["incomplete_codex_launch"])
    scan_through(coverage_clock, 3 * FOUR_HOURS, 4 * FOUR_HOURS - 1)
    assert alerting.keys() == [first]
    coverage_clock(4 * FOUR_HOURS)
    assert main(NUDGE) == 0
    first_again, second = alerting.keys()
    assert first_again == first and second != first
    assert second.startswith("slimemold-leftover-coverage-")
    assert alerting.messages()[4].startswith(
        "Leftover-session coverage is partial. "
        f"Incomplete coverage first observed {second_seen:%Y-%m-%d %H:%M} UTC."
    )


@pytest.mark.parametrize("final_status", ["unavailable", "partial"])
def test_unavailable_scans_count_toward_one_incomplete_episode(
    final_status: str,
    alerting: Alerting,
    leftover_reported: dict[str, object],
    coverage_clock: Callable[[int], None],
) -> None:
    leftover_reported.update(status="unavailable", issues=["binding_snapshot_unavailable"])
    scan_through(coverage_clock, 0, FOUR_HOURS - 1)
    assert alerting.keys() == []
    issue = (
        "incomplete_codex_launch" if final_status == "partial" else "binding_snapshot_unavailable"
    )
    leftover_reported.update(status=final_status, issues=[issue])
    coverage_clock(FOUR_HOURS)
    assert main(NUDGE) == 0
    (key,) = alerting.keys()
    assert key.startswith("slimemold-leftover-coverage-")
    assert alerting.messages()[1].startswith(f"Leftover-session coverage is {final_status}.")
    assert f"Issues: {issue}." in alerting.messages()[1]


def test_scanner_timeouts_are_reported_as_unavailable_coverage(
    alerting: Alerting,
    coverage_clock: Callable[[int], None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def timed_out(*args: object) -> object:
        raise leftover_alerts.ScanUnavailable("observation_timeout", "observation timed out")

    monkeypatch.setattr(leftover_alerts, "observe", timed_out)
    capsys.readouterr()
    scan_through(coverage_clock, 0, FOUR_HOURS)
    (key,) = alerting.keys()
    assert key.startswith("slimemold-leftover-coverage-")
    assert alerting.messages()[1].startswith("Leftover-session coverage is unavailable.")
    assert "Issues: observation_timeout." in alerting.messages()[1]
    errors = capsys.readouterr().err.splitlines()
    assert errors and {json.loads(line)["error"] for line in errors} == {"observation timed out"}


def test_the_coverage_timer_restarts_after_a_gap_with_the_opt_in_off(
    alerting: Alerting, coverage_clock: Callable[[int], None]
) -> None:
    assert main(NUDGE) == 0
    opt_in = alerting.config / leftover_coverage.CONFIG
    opt_in.unlink()
    resumed = FOUR_HOURS + 1
    coverage_clock(resumed)
    assert main(NUDGE) == 0
    opt_in.write_text("enabled = true\n")
    since = datetime.fromtimestamp(time.time(), UTC)
    scan_through(coverage_clock, resumed, resumed + FOUR_HOURS - 1)
    assert alerting.keys() == []
    coverage_clock(resumed + FOUR_HOURS)
    assert main(NUDGE) == 0
    (key,) = alerting.keys()
    assert key.startswith("slimemold-leftover-coverage-")
    assert (
        f"Incomplete coverage first observed {since:%Y-%m-%d %H:%M} UTC." in alerting.messages()[1]
    )


def test_an_invalid_complete_inventory_cannot_rearm_the_coverage_alert(
    alerting: Alerting,
    leftover_reported: dict[str, object],
    coverage_clock: Callable[[int], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    scan_through(coverage_clock, 0, FOUR_HOURS)
    (key,) = alerting.keys()
    capsys.readouterr()
    leftover_reported.update(status="ok", issues=[], findings=[None])
    assert main(NUDGE) == 0
    assert json.loads(capsys.readouterr().err)["error"] == "invalid leftover findings"
    leftover_reported.update(leftover_report(1), status="partial", issues=["inventory_changed"])
    scan_through(coverage_clock, FOUR_HOURS, 2 * FOUR_HOURS)
    assert alerting.keys() == [key]


def test_coverage_alert_retries_the_key_and_keeps_a_permanent_outcome(
    alerting: Alerting,
    leftover_reported: dict[str, object],
    coverage_clock: Callable[[int], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    scan_through(coverage_clock, 0, FOUR_HOURS - 1)
    coverage_clock(FOUR_HOURS)
    record = alerting.record.splitlines()[0]
    alerting.sender(f"{record}\necho lost acknowledgment >&2\nexit 3")
    capsys.readouterr()
    assert main(NUDGE) == 0
    (key,) = alerting.keys()
    error = json.loads(capsys.readouterr().err)
    assert (error["event"], error["error"]) == (
        "leftover-coverage-alert",
        f"{alerting.script} send exited 3: lost acknowledgment",
    )

    kept = {"code": "send_uncertain", "message": "outcome unknown", "permanent": True}
    reply = json.dumps({"ok": False, "error": kept})
    alerting.sender(f"{record}\necho '{reply}'\nexit 3")
    leftover_reported.update(issues=["inventory_changed"])
    scan_through(coverage_clock, 2 * FOUR_HOURS, 3 * FOUR_HOURS - 1)
    assert alerting.keys() == [key]
    coverage_clock(3 * FOUR_HOURS)
    assert main(NUDGE) == 0
    event = json.loads(capsys.readouterr().err)
    assert (event["event"], event["status"], event["key"]) == ("alert", "uncertain", key)
    assert "Issues: inventory_changed." in alerting.messages()[4]
    alerting.sender(alerting.record)
    assert main(NUDGE) == 0
    assert alerting.keys() == [key, key]


def test_coverage_alert_shares_the_failed_run_budget(
    alerting: Alerting, coverage_clock: Callable[[int], None]
) -> None:
    scan_through(coverage_clock, 0, FOUR_HOURS - 1)
    coverage_clock(FOUR_HOURS)
    failed = [f"slimemold-run-{alerting.failed_tick()}" for _ in range(4)]
    assert main(NUDGE) == 0
    assert alerting.keys() == failed[:3]
    assert main(NUDGE) == 0
    assert alerting.keys()[:4] == failed
    assert len(alerting.keys()) == 5
    assert alerting.keys()[4].startswith("slimemold-leftover-coverage-")


def test_coverage_alert_rechecks_pause_after_observation(
    alerting: Alerting,
    coverage_clock: Callable[[int], None],
    policy: Path,
    marker_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scan_through(coverage_clock, 0, FOUR_HOURS - 1)
    coverage_clock(FOUR_HOURS)
    marker = marker_dir / "paused"
    set_marker(policy, marker)

    def observe(*args: object) -> object:
        marker.touch()
        return leftover_report(1) | {"status": "partial", "issues": ["incomplete_codex_launch"]}

    with monkeypatch.context() as paused:
        paused.setattr(leftover_alerts, "observe", observe)
        assert main(NUDGE) == 0
    assert alerting.keys() == []
    marker.unlink()
    assert main(NUDGE) == 0
    (key,) = alerting.keys()
    assert key.startswith("slimemold-leftover-coverage-")


@pytest.mark.parametrize("scan_seconds", [34.0, 40.0])
def test_due_coverage_alert_waits_if_the_scan_spends_the_budget(
    alerting: Alerting,
    leftover_reported: dict[str, object],
    coverage_clock: Callable[[int], None],
    monkeypatch: pytest.MonkeyPatch,
    scan_seconds: float,
) -> None:
    scan_through(coverage_clock, 0, FOUR_HOURS - 1)
    coverage_clock(FOUR_HOURS)
    elapsed = 0.0

    def observe(*args: object) -> object:
        nonlocal elapsed
        elapsed += scan_seconds
        return leftover_reported

    def unexpected_send(*args: object, **kwargs: object) -> None:
        pytest.fail("sender called after the scan spent the budget")

    with monkeypatch.context() as slow:
        slow.setattr(leftover_alerts, "observe", observe)
        slow.setattr("slimemold.commands.clock_jobs.time.monotonic", lambda: elapsed)
        slow.setattr("slimemold.commands.common.send", unexpected_send)
        assert main(NUDGE) == 0
    assert alerting.keys() == []
    assert main(NUDGE) == 0
    (key,) = alerting.keys()
    assert key.startswith("slimemold-leftover-coverage-")


def test_damaged_coverage_state_does_not_block_individual_alerts(
    alerting: Alerting,
    leftover_reported: dict[str, object],
    coverage_clock: Callable[[int], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(NUDGE) == 0
    state = alerting.store.with_name(leftover_coverage.STATE)
    damaged = b'{"since": '
    state.write_bytes(damaged)
    coverage_clock(FOUR_HOURS)
    leftover_reported.update(leftover_report(2))
    failed = alerting.failed_tick()
    capsys.readouterr()
    assert main(NUDGE) == 0
    history, leftover = alerting.keys()
    assert history == f"slimemold-run-{failed}"
    assert leftover.startswith("slimemold-leftover-")
    assert alerting.messages()[4].startswith("sample: leftover pi launch")
    assert state.read_bytes() == damaged
    error = json.loads(capsys.readouterr().err)
    assert (error["event"], error["error"]) == (
        "leftover-coverage-alert",
        "unreadable leftover coverage alert state; left alone",
    )


class Digesting(Alerting):
    def enable(self) -> None:
        state_dir = self.config.parents[1] / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (self.config / "digest.toml").write_text(
            'room = "sample-room"\nat = "08:00"\n[next]\nsample = "~/state/sample.md"\n'
        )
        self.notes = state_dir / "sample.md"
        self.notes.write_text("## Next\n\nTake the second item.\n")
        self.progress = self.position.with_name("digest.json")

    def keys(self) -> list[str]:
        return [line.split()[-2] for line in self.messages() if line.startswith("send ")]

    def at(self, monkeypatch: pytest.MonkeyPatch, hour: int, day: int = 0) -> str:
        moment = datetime.now().replace(hour=hour, minute=5) + timedelta(days=day)

        class Fixed(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> "Fixed":
                return cls.fromtimestamp(moment.timestamp())

        monkeypatch.setattr("slimemold.commands.common.datetime", Fixed)
        return f"{moment:%Y-%m-%d}"


@pytest.fixture
def digesting(
    clock_home: Path, policy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Digesting:
    return Digesting(clock_home, tmp_path, monkeypatch)


@pytest.mark.parametrize("custom", [False, True])
def test_the_digest_goes_out_once_a_day_after_its_time(
    digesting: Digesting, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, custom: bool
) -> None:
    if custom:
        digesting.provision_sender(tmp_path / "digest adapter", monkeypatch)
    digesting.at(monkeypatch, 7)
    assert main(NUDGE) == 0
    assert digesting.messages() == []
    assert json.loads(digesting.progress.read_text()) == {
        "sent": None,
        "seen": {},
        "pending": None,
    }
    digesting.notes.write_text("## Next\n\nTake the third item.\n")
    today = digesting.at(monkeypatch, 9)
    assert (main(NUDGE), main(NUDGE)) == (0, 0)
    sent = digesting.messages()
    assert sent[0] == f"send sample-room --from slimemold --key slimemold-digest-{today} --json"
    assert sent[1].startswith("Slime Mold, ") and sent[1].endswith(today)
    assert sent[2:-1] == [
        "",
        "Next:",
        "sample: Take the third item.",
    ]
    assert len(digesting.keys()) == 1
    assert json.loads(digesting.progress.read_text()) == {
        "sent": today,
        "seen": {},
        "pending": None,
    }
    tomorrow = digesting.at(monkeypatch, 9, day=1)
    assert main(NUDGE) == 0
    assert digesting.keys() == [f"slimemold-digest-{today}", f"slimemold-digest-{tomorrow}"]


def test_the_digest_carries_the_updates_the_poll_listed(
    digesting: Digesting, monkeypatch: pytest.MonkeyPatch
) -> None:
    digesting.at(monkeypatch, 7)
    assert main(NUDGE) == 0
    at = int(time.time())
    waiting = {"o/web": Waiting(at, (Leftover("o/web", 9, "major"),)), "o/quiet": Waiting(at, ())}
    listed = digesting.progress.with_name("updates.json")
    save_updates(listed, waiting, UpdateSettings(("dependabot",)))
    switch = digesting.config / "updates.toml"
    switch.write_text('bots = ["dependabot"]\n')
    digesting.at(monkeypatch, 9)
    assert main(NUDGE) == 0
    sent = digesting.messages()
    place = sent.index("Dependency updates waiting for you:")
    assert sent[place : place + 2] == [
        "Dependency updates waiting for you:",
        "web: #9 (major version)",
    ]
    listed.write_bytes(b"\xff\xfe{")
    digesting.at(monkeypatch, 9, day=1)
    assert main(NUDGE) == 0
    assert len(digesting.keys()) == 2
    assert digesting.messages().count("Dependency updates waiting for you:") == 1
    save_updates(listed, waiting, UpdateSettings(("dependabot",)))
    switch.unlink()
    digesting.at(monkeypatch, 9, day=2)
    assert main(NUDGE) == 0
    assert len(digesting.keys()) == 3
    assert digesting.messages().count("Dependency updates waiting for you:") == 1


def test_a_digest_that_cannot_be_sent_is_reported_and_tried_again_with_the_same_news(
    digesting: Digesting, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    digesting.at(monkeypatch, 7)
    assert main(NUDGE) == 0
    digesting.notes.write_text("## Next\n\nFirst attempt.\n")
    today = digesting.at(monkeypatch, 9)
    digesting.sender("echo no route >&2; exit 3")
    capsys.readouterr()
    assert main(NUDGE) == 0
    error = json.loads(capsys.readouterr().err)
    assert (error["event"], error["status"]) == ("digest", "error")
    assert json.loads(digesting.progress.read_text())["sent"] is None
    digesting.sender(f"{digesting.record.splitlines()[0]}\necho no route >&2; exit 3")
    assert main(NUDGE) == 0
    digesting.notes.write_text("## Next\n\nAfter attempt.\n")
    digesting.sender(digesting.record)
    assert main(NUDGE) == 0
    lines = digesting.messages()
    half = len(lines) // 2
    assert lines[:half] == lines[half:] and "sample: First attempt." in lines
    assert digesting.keys() == [f"slimemold-digest-{today}"] * 2
    digesting.at(monkeypatch, 9, day=1)
    assert main(NUDGE) == 0
    assert digesting.messages()[-2] == "sample: After attempt."


def test_a_saved_digest_is_sent_again_even_when_notes_can_no_longer_be_read(
    digesting: Digesting, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    digesting.at(monkeypatch, 7)
    assert main(NUDGE) == 0
    today = digesting.at(monkeypatch, 9)
    digesting.sender("echo no route >&2; exit 3")
    assert main(NUDGE) == 0
    pending = json.loads(digesting.progress.read_text())["pending"]
    digesting.notes.write_bytes(b"\xff\n")
    digesting.sender(digesting.record)
    capsys.readouterr()
    assert main(NUDGE) == 0
    assert capsys.readouterr().err == ""
    assert digesting.keys() == [f"slimemold-digest-{today}"]
    assert "\n".join(digesting.messages()[1:-1]) == pending["text"]
    assert json.loads(digesting.progress.read_text()) == {
        "sent": today,
        "seen": pending["seen"],
        "pending": None,
    }


def test_news_in_a_digest_stagedoor_could_not_deliver_is_carried_to_the_next_day(
    digesting: Digesting, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    digesting.at(monkeypatch, 7)
    assert main(NUDGE) == 0
    digesting.notes.write_text("## Next\n\nCarried to next day.\n")
    today = digesting.at(monkeypatch, 9)
    refusal = {"code": "send_failed", "message": "rejected", "permanent": True}
    digesting.sender(f"echo '{json.dumps({'ok': False, 'error': refusal})}'\nexit 3")
    capsys.readouterr()
    assert (main(NUDGE), main(NUDGE)) == (0, 0)
    reported = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [(r["status"], r["key"]) for r in reported] == [
        ("undeliverable", f"slimemold-digest-{today}")
    ]
    digesting.sender(digesting.record)
    tomorrow = digesting.at(monkeypatch, 9, day=1)
    assert main(NUDGE) == 0
    assert digesting.keys() == [f"slimemold-digest-{tomorrow}"]
    assert digesting.messages()[-2] == "sample: Carried to next day."


def test_a_digest_delivered_late_on_the_next_morning_is_that_day_s_only_digest(
    digesting: Digesting, monkeypatch: pytest.MonkeyPatch
) -> None:
    digesting.at(monkeypatch, 7)
    assert main(NUDGE) == 0
    yesterday = digesting.at(monkeypatch, 9)
    digesting.sender("echo no route >&2; exit 3")
    assert main(NUDGE) == 0
    digesting.sender(digesting.record)
    digesting.at(monkeypatch, 7, day=1)
    assert main(NUDGE) == 0
    digesting.at(monkeypatch, 9, day=1)
    assert main(NUDGE) == 0
    assert digesting.keys() == [f"slimemold-digest-{yesterday}"]
    day_after = digesting.at(monkeypatch, 9, day=2)
    assert main(NUDGE) == 0
    assert digesting.keys() == [f"slimemold-digest-{yesterday}", f"slimemold-digest-{day_after}"]


@pytest.mark.parametrize(
    ("extra", "expected_keys"),
    [
        ('backlog = "~/state/backlog.md"\nwatch = ["~/state/incidents"]\n', ["backlog", "watch"]),
        ('backlog = 42\nwatch = "not-a-list"\n', ["backlog", "watch"]),
    ],
)
def test_old_digest_keys_are_ignored_and_reported_once_per_digest_built(
    digesting: Digesting,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: str,
    expected_keys: list[str],
) -> None:
    (digesting.config / "digest.toml").write_text(
        'room = "sample-room"\nat = "08:00"\n' + extra + '[next]\nsample = "~/state/sample.md"\n'
    )
    digesting.at(monkeypatch, 7)
    capsys.readouterr()
    assert main(NUDGE) == 0
    assert capsys.readouterr().err == ""
    today = digesting.at(monkeypatch, 9)
    assert main(NUDGE) == 0
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert len(events) == 1
    assert (events[0]["event"], events[0]["status"], events[0]["file"], events[0]["keys"]) == (
        "digest",
        "old-key-ignored",
        "digest.toml",
        expected_keys,
    )
    assert digesting.keys() == [f"slimemold-digest-{today}"]
    assert main(NUDGE) == 0
    assert capsys.readouterr().err == ""


def test_old_digest_json_without_pending_drops_old_paths_and_keeps_merges_and_recovery(
    digesting: Digesting, monkeypatch: pytest.MonkeyPatch
) -> None:
    yesterday = digesting.at(monkeypatch, 9, day=-1)
    digesting.progress.parent.mkdir(parents=True, exist_ok=True)
    digesting.progress.write_text(
        json.dumps(
            {
                "sent": yesterday,
                "seen": {
                    "/s/backlog.md": ["Old item"],
                    "/s/incidents": ["a.md"],
                    "reviewed-merges": ["o/r#1"],
                    "dm-recovery-events": ["cb_1"],
                },
                "pending": None,
            }
        )
    )
    today = digesting.at(monkeypatch, 9)
    assert main(NUDGE) == 0
    assert digesting.keys() == [f"slimemold-digest-{today}"]
    assert json.loads(digesting.progress.read_text()) == {
        "sent": today,
        "seen": {"reviewed-merges": ["o/r#1"], "dm-recovery-events": ["cb_1"]},
        "pending": None,
    }


def test_old_digest_json_with_pending_sends_it_as_is_then_drops_old_paths(
    digesting: Digesting, monkeypatch: pytest.MonkeyPatch
) -> None:
    yesterday = digesting.at(monkeypatch, 9, day=-1)
    digesting.progress.parent.mkdir(parents=True, exist_ok=True)
    digesting.progress.write_text(
        json.dumps(
            {
                "sent": None,
                "seen": {
                    "/s/backlog.md": ["Old item"],
                    "reviewed-merges": ["o/r#1"],
                    "dm-recovery-events": ["cb_1"],
                },
                "pending": {
                    "date": yesterday,
                    "room": "sample-room",
                    "text": "Saved old digest text",
                    "seen": {
                        "/s/backlog.md": ["Old item", "New item"],
                        "reviewed-merges": ["o/r#1"],
                        "dm-recovery-events": ["cb_1"],
                    },
                },
            }
        )
    )
    digesting.at(monkeypatch, 7)
    assert main(NUDGE) == 0
    assert digesting.keys() == [f"slimemold-digest-{yesterday}"]
    assert digesting.messages()[1:-1] == ["Saved old digest text"]
    assert main(NUDGE) == 0
    assert json.loads(digesting.progress.read_text())["seen"] == {
        "reviewed-merges": ["o/r#1"],
        "dm-recovery-events": ["cb_1"],
    }


def test_no_digest_goes_out_while_the_installed_policy_cannot_be_read(
    digesting: Digesting, policy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    digesting.at(monkeypatch, 9)
    policy.write_text("clock_recipients = 5\n")
    assert main(NUDGE) == 1
    assert digesting.messages() == [] and not digesting.progress.exists()
    policy.write_text(RECIPIENTS)
    assert main(NUDGE) == 0
    assert len(digesting.keys()) == 1


def test_without_a_digest_file_nothing_is_sent_or_remembered(
    digesting: Digesting, monkeypatch: pytest.MonkeyPatch
) -> None:
    digesting.at(monkeypatch, 9)
    assert main(NUDGE) == 0
    (digesting.config / "digest.toml").unlink()
    digesting.at(monkeypatch, 9, day=1)
    assert main(NUDGE) == 0
    assert len(digesting.keys()) == 1 and not digesting.progress.exists()


@pytest.mark.parametrize(
    ("case", "notice"),
    [
        ("matching", True),
        ("old", False),
        ("replaced", False),
        ("mismatch", False),
        ("unavailable", False),
        ("codex", False),
        ("cleared", False),
        ("unconfigured", False),
    ],
)
def test_digest_rate_limit_observation(
    digesting: Digesting, monkeypatch: pytest.MonkeyPatch, case: str, notice: bool
) -> None:
    config = digesting.config / "digest.toml"
    config.write_text(
        config.read_text().replace("[next]", 'rate_limit_sessions = ["sample"]\n[next]')
    )
    started = datetime(2020, 1, 1, tzinfo=UTC)
    binding = terminal.Binding(
        "codex" if case == "codex" else "claude", "s1", None, 100, started.isoformat()
    )
    record = {
        "protocol": 1,
        "agent": "claude",
        "running": True,
        "remoteHost": None,
        "process": {"pid": 101 if case == "old" else 100, "startedAt": started.isoformat()},
        "session": {"id": "other" if case == "mismatch" else "s1"},
        "observedAt": "2020-01-02T00:00:00Z",
        "activity": {"problem": None if case == "cleared" else "rate_limit"},
    }
    rows = {("claude", "other" if case == "mismatch" else "s1"): [record]}
    monkeypatch.setattr(
        terminal, "binding_snapshot", lambda path, *, retry=False: (None, {"sample": binding})
    )
    monkeypatch.setattr(terminal, "bindings_unchanged", lambda *args: case != "replaced")
    monkeypatch.setattr(
        digest_rate_limits, "processes", lambda: {100: Process(1, started, "claude")}
    )
    if case == "unavailable":

        def timeout_report(argv: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired("hooklinesinker", 5)

        monkeypatch.setattr(subprocess, "run", timeout_report)
    else:
        monkeypatch.setattr(terminal, "reported_sessions", lambda *args, **kwargs: (rows, []))
    monkeypatch.setattr(
        Services,
        "call",
        lambda *args, **kwargs: {
            "schema_version": 1,
            "status": "ok",
            "agents": [
                {
                    "agent": "sample",
                    "configured": case != "unconfigured",
                    "harness": "claude",
                    "binding": {"state": "live", "session_id": "s1"},
                }
            ],
        },
    )
    digesting.at(monkeypatch, 9)
    assert main(NUDGE) == 0
    text = "\n".join(digesting.messages())
    assert ("sample: Last Claude turn was rate-limited" in text) is notice
    assert "Next:" in text


def test_digest_observes_only_a_new_due_digest_and_retries_saved_text(
    digesting: Digesting, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def observe(*args: object) -> tuple[str, ...]:
        calls.append(1)
        return ("sample",)

    monkeypatch.setattr(digest_rate_limits, "observe", observe)
    digesting.at(monkeypatch, 7)
    assert main(NUDGE) == 0 and calls == []
    config = digesting.config / "digest.toml"
    config.write_text(
        config.read_text().replace("[next]", 'rate_limit_sessions = ["sample"]\n[next]')
    )
    assert main(NUDGE) == 0 and calls == []
    digesting.at(monkeypatch, 9)
    digesting.sender("echo unavailable >&2; exit 3")
    assert main(NUDGE) == 0 and calls == [1]
    pending = json.loads(digesting.progress.read_text())["pending"]["text"]
    digesting.sender(digesting.record)
    assert main(NUDGE) == 0 and calls == [1]
    assert "\n".join(digesting.messages()[1:-1]) == pending
    assert main(NUDGE) == 0 and calls == [1]


def digest_report_rows(
    case: str, started: datetime, socket: str, session: str
) -> list[dict[str, object]]:
    record: dict[str, object] = {
        "protocol": 1,
        "agent": "claude",
        "running": True,
        "remoteHost": None,
        "process": {"pid": 100, "startedAt": started.isoformat()},
        "session": {"id": "s1"},
        "observedAt": "2020-01-02T00:00:00Z",
        "activity": {"problem": "rate_limit"},
    }
    tmux = {
        "matching_pane": {"socket": socket, "pane": "%3"},
        "wrong_pane": {"socket": socket, "pane": "%4"},
        "wrong_session": {"socket": socket, "pane": "%3", "sessionName": "other"},
        "unprintable_session": {"socket": socket, "pane": "%3", "sessionName": session},
        "empty_tmux": {},
    }.get(case)
    if tmux is not None:
        record["tmux"] = tmux
    if case == "duplicate":
        return [record, record]
    if case == "malformed":
        return [record, {"protocol": 2}]
    if case not in (
        "competing_pid",
        "unknown_running",
        "malformed_running",
        "unknown_host",
        "other_generation",
        "stopped_claim",
    ):
        return [record]
    process: dict[str, object] = {"pid": 100}
    if case == "other_generation":
        process["startedAt"] = (started - timedelta(minutes=1)).isoformat()
    other = {**record, "process": process, "session": {"id": "s2"}}
    if case == "unknown_running":
        del other["running"]
    elif case == "malformed_running":
        other["running"] = 0
    elif case == "unknown_host":
        del other["remoteHost"]
    elif case == "stopped_claim":
        other["running"] = False
    return [record, other]


@pytest.mark.parametrize(
    ("case", "notice"),
    [
        ("matching", True),
        ("duplicate", False),
        ("malformed", False),
        ("timeout", False),
        ("missing_start", False),
        ("competing_pid", False),
        ("unknown_running", False),
        ("malformed_running", False),
        ("unknown_host", False),
        ("other_generation", True),
        ("stopped_claim", True),
        ("matching_pane", True),
        ("wrong_pane", False),
        ("wrong_session", False),
        ("unprintable_session", False),
        ("empty_tmux", False),
    ],
)
def test_digest_with_raw_service_and_binding_fixtures(
    digesting: Digesting, monkeypatch: pytest.MonkeyPatch, case: str, notice: bool
) -> None:
    config = digesting.config / "digest.toml"
    config.write_text(
        config.read_text().replace("[next]", 'rate_limit_sessions = ["sample"]\n[next]')
    )
    home = digesting.config.parents[1]
    database = home / ".local/state/bellhop/bellhop.sqlite"
    database.parent.mkdir(parents=True, exist_ok=True)
    started = datetime(2020, 1, 1, tzinfo=UTC)
    socket = str(home / "fixture.tmux")
    session = "sam\tple" if case == "unprintable_session" else "sample"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('schema_version', '3')")
        db.execute(
            "CREATE TABLE bindings (agent TEXT, harness TEXT, session_id TEXT, state TEXT, tmux_target TEXT, pid INTEGER, app_server_pid INTEGER, process_started_at TEXT)"
        )
        db.execute(
            "INSERT INTO bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "sample",
                "claude",
                "s1",
                "live",
                shlex.join(("-S", socket, f"{session}:%3")),
                100,
                None,
                started.isoformat(),
            ),
        )
        if case == "missing_start":
            db.execute(
                "INSERT INTO bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("other", "claude", "s2", "live", None, 100, None, None),
            )
    database.chmod(0o600)
    reports = digest_report_rows(case, started, socket, session)
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert isinstance(kwargs.get("env"), Mapping) and kwargs["env"]["HOME"] == str(home)  # type: ignore[index]
        if argv == ["bellhop", "agents", "--read-only", "--json"]:
            body = {
                "schema_version": 1,
                "status": "ok",
                "warnings": [],
                "agents": [
                    {
                        "agent": "sample",
                        "configured": True,
                        "harness": "claude",
                        "binding": {"state": "live", "session_id": "s1"},
                    }
                ],
            }
        else:
            assert argv == ["hooklinesinker", "sessions", "--json"]
            if case == "timeout":
                raise subprocess.TimeoutExpired(argv, 5)
            body = {"protocol": 1, "sessions": reports, "problems": []}
        return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        digest_rate_limits, "processes", lambda: {100: Process(1, started, "claude")}
    )
    digesting.at(monkeypatch, 9)
    assert main(NUDGE) == 0
    text = "\n".join(digesting.messages())
    assert ("sample: Last Claude turn was rate-limited" in text) is notice
    assert "Next:" in text
    assert calls == [
        ["bellhop", "agents", "--read-only", "--json"],
        ["hooklinesinker", "sessions", "--json"],
    ]


def test_due_digest_default_off_skips_observation(
    digesting: Digesting, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(*args: object) -> tuple[str, ...]:
        pytest.fail("default-off digest called observation")

    monkeypatch.setattr(digest_rate_limits, "observe", unexpected)
    digesting.at(monkeypatch, 9)
    assert main(NUDGE) == 0
    assert "Next:" in digesting.messages()


@pytest.mark.parametrize("listed", ["other", "sample"])
def test_a_service_tick_follows_the_installed_list_not_the_config_key(
    clock_home: Path, policy: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], listed: str
) -> None:
    policy.write_text('clock_recipients = ["sample", "other"]\n')
    config = tmp_path / "home/.config/slimemold"
    text = (config / "config.toml").read_text()
    wrong = "other" if listed == "sample" else "sample"
    (config / "config.toml").write_text(text.replace('["sample"]', f'["{wrong}"]', 1))
    (config / "schedule.jsonl").write_text(
        '{"agent":"sample","action":"launch","cron":"* * * * *"}\n'
    )
    install_list(config, tmp_path, listed)
    code = main(["tick", "--as-clock"])
    printed = capsys.readouterr()
    refused = "sample is not in clock_recipients" in printed.out + printed.err
    assert refused == (listed == "other")
    if listed == "sample":
        assert code == 0
        assert '"status": "preview"' in printed.out


def test_a_service_nudge_follows_the_installed_list_not_the_config_key(
    clock_home: Path, policy: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    policy.write_text('clock_recipients = ["sample", "other"]\n')
    config = tmp_path / "home/.config/slimemold"
    install_list(config, tmp_path, "other")
    assert main(["nudge", "--as-clock"]) == 1
    assert "sample is not in clock_recipients" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["tick", "nudge"])
def test_a_damaged_list_fails_the_service_run_by_name(
    command: str,
    clock_home: Path,
    policy: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = tmp_path / "home/.config/slimemold"
    install_list(config, tmp_path, "sample").write_text("clock_recipients = []\n")
    assert main([command, "--as-clock"]) == 1
    assert "recipients.toml: expected only clock_recipients" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("found", "error"),
    [
        (None, "recipients.toml: missing"),
        ("clock_recipients = []\n", "recipients.toml: expected only clock_recipients"),
        ('clock_recipients = ["other"]\n', "sample is not in clock_recipients"),
        ('clock_recipients = ["sample"]\n', ""),
    ],
)
@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("command", ["tick", "nudge"])
def test_without_an_admin_list_a_service_run_follows_the_installed_list_alone(  # noqa: PLR0913, PLR0917
    command: str,
    apply: bool,
    found: str | None,
    error: str,
    clock_home: Path,
    policy: Path,
    marker_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    policy.write_text(f"pause_marker = {json.dumps(str(marker_dir / 'paused'))}\n")
    config = tmp_path / "home/.config/slimemold"
    (config / "schedule.jsonl").write_text(
        '{"agent":"sample","action":"launch","cron":"* * * * *"}\n'
    )
    if found is not None:
        install_list(config, tmp_path, "sample").write_text(found)
    calls: list[tuple[str, ...]] = []

    def called(services: Services, *args: str, **kwargs: object) -> dict[str, object]:
        calls.append(args)
        return {"sessions": []}

    monkeypatch.setattr(Services, "call", called)
    code = main([command, "--as-clock", *(["--apply"] if apply else [])])
    printed = capsys.readouterr()
    if error:
        assert code == 1
        assert error in printed.out + printed.err
        assert [call for call in calls if {"dm", "send", "start"} & set(call)] == []
    elif command == "tick" and not apply:
        assert '"status": "preview"' in printed.out


COPIED = json.dumps(
    {
        "status": "ok",
        "message": {
            "id": "cb_0123456789ab",
            "receipts": [{"recipient": "sample", "ping": "idle", "ping_state": "sent"}],
        },
    }
)


class Copying:
    def __init__(self, alerting: Alerting, tools: Path) -> None:
        self.room = alerting
        self.config = alerting.config / alert_copies.CONFIG
        self.ledger = alerting.position.with_name(alert_copies.STATE)
        self.calls = tools / "calls"
        self.script = tools / "callboard"
        self.answer(f"echo {shlex.quote(COPIED)}")
        self.name("sample")

    def answer(self, body: str) -> None:
        record = f'printf "%s\\n" "$@" END >> {shlex.quote(str(self.calls))}'
        self.script.write_text(f"#!/bin/sh\n{record}\n{body}\n")
        self.script.chmod(0o700)

    def name(self, *agents: str) -> None:
        self.config.write_text(f"agents = {json.dumps(agents)}\n")

    def sent(self) -> list[str]:
        found = self.calls.read_text().split("\nEND\n")[:-1] if self.calls.exists() else []
        assert all(c.startswith("--as\nslimemold-clock\ndm\n") for c in found)
        return [call.removeprefix("--as\nslimemold-clock\ndm\n") for call in found]

    def of_the_room(self) -> list[str]:
        texts = self.room.messages()[1::3]
        return [
            f"sample\nFrom the clock, a copy of an alert to the room:\n{text}\nAlert key: {key}\n--json"
            for key, text in zip(self.room.keys(), texts, strict=True)
        ]


@pytest.fixture
def copying(alerting: Alerting, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Copying:
    tools = tmp_path / "tools"
    tools.mkdir()
    monkeypatch.setattr("slimemold.scheduler.clock_io.subprocess.run", RUN)
    monkeypatch.setattr(
        clock_install,
        "discover",
        lambda home, uid: ClockInstallation(
            "org.example.slimemold-tick", path=f"{tools}{os.pathsep}{os.defpath}"
        ),
    )
    assert main(NUDGE) == 0
    return Copying(alerting, tools)


def reported(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().err.splitlines()]


def test_a_failed_run_is_copied_once_with_the_text_and_key_of_the_room(copying: Copying) -> None:
    failed = copying.room.failed_tick()
    assert (main(NUDGE), main(NUDGE)) == (0, 0)
    assert copying.room.keys() == [f"slimemold-run-{failed}"]
    assert copying.sent() == copying.of_the_room()


def test_a_forced_end_is_copied(copying: Copying) -> None:
    event = {
        "event": "cycle-forced",
        "at": 1_800_000_000,
        "cycle": "5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f",
        "agent": "alder",
        "session": "0a0a0a0a-aaaa",
        "harness": "claude",
        "rung": "unseen",
        "shown_for": None,
        "began": 1_800_000_000,
        "status": "ended",
        "closed": True,
        "unsaved": [],
        "unread_places": 0,
    }
    record_observation(copying.room.store, 1_800_000_000, event)
    assert main(NUDGE) == 0
    (copy,) = copying.sent()
    assert "alder (0a0a0a0a) was ended by force" in copy
    assert [copy] == copying.of_the_room()


def test_a_leftover_session_is_copied(
    copying: Copying, leftover_reported: dict[str, object]
) -> None:
    assert main(NUDGE) == 0
    (copy,) = copying.sent()
    assert "sample: leftover pi launch" in copy
    assert [copy] == copying.of_the_room()


def test_incomplete_leftover_coverage_is_copied(
    copying: Copying, coverage_clock: Callable[[int], None]
) -> None:
    scan_through(coverage_clock, 0, FOUR_HOURS)
    (copy,) = copying.sent()
    assert "Leftover-session coverage is partial." in copy
    assert [copy] == copying.of_the_room()


def test_the_daily_digest_is_not_copied(copying: Copying) -> None:
    (copying.config.parent / "digest.toml").write_text('room = "daily"\nat = "00:00"\n')
    assert main(NUDGE) == 0
    (key,) = copying.room.keys()
    assert key.startswith("slimemold-digest-")
    assert copying.sent() == []


@pytest.mark.parametrize("setting", [None, "agents = []\n"])
def test_without_named_agents_callboard_is_not_called(
    setting: str | None, copying: Copying, capsys: pytest.CaptureFixture[str]
) -> None:
    copying.config.unlink()
    if setting is not None:
        copying.config.write_text(setting)
    copying.room.failed_tick()
    capsys.readouterr()
    assert main(NUDGE) == 0
    assert len(copying.room.keys()) == 1
    assert (copying.sent(), reported(capsys)) == ([], [])


def test_faults_are_copied_once_while_the_room_cannot_take_any_of_them(copying: Copying) -> None:
    copying.room.sender("exit 3")
    failed = [copying.room.failed_tick() for _ in range(2)]
    assert main(NUDGE) == 0
    failed.append(copying.room.failed_tick())
    assert (main(NUDGE), copying.room.keys()) == (0, [])
    assert len(copying.sent()) == 3
    copying.room.sender(copying.room.record)
    assert main(NUDGE) == 0
    assert copying.room.keys() == [f"slimemold-run-{run}" for run in failed]
    assert copying.sent() == copying.of_the_room()


@pytest.mark.parametrize(
    ("body", "outcome"),
    [
        ("exit 1", ("error", "JSONDecodeError")),
        (
            """echo '{"status": "error", "error": {"message": "store is locked"}}'; exit 1""",
            ("refused", "store is locked"),
        ),
        ("exec sleep 60", ("error", "timed out")),
    ],
)
def test_a_failing_or_hanging_callboard_changes_neither_the_run_nor_the_room_message(
    body: str,
    outcome: tuple[str, str],
    copying: Copying,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    status, problem = outcome
    limit = 1 if problem == "timed out" else BOARD_SECONDS
    monkeypatch.setattr(
        "slimemold.scheduler.clock_io.request", lambda args, env, _: request(args, env, limit)
    )
    copying.answer(body)
    failed = copying.room.failed_tick()
    capsys.readouterr()
    assert main(NUDGE) == 0
    assert copying.room.keys() == [f"slimemold-run-{failed}"]
    finished = read(copying.room.store).records[-1].entry
    assert (finished.kind, finished.body["exit"]) == ("run-finish", 0)
    (event,) = reported(capsys)
    assert (event["event"], event["status"], event["agent"]) == ("alert-copy", status, "sample")
    assert event["key"] == f"slimemold-run-{failed}"
    assert problem in str(event["error"])
    assert main(NUDGE) == 0
    assert (len(copying.sent()), reported(capsys)) == (1, [])


def test_a_missing_callboard_is_reported(
    copying: Copying, capsys: pytest.CaptureFixture[str]
) -> None:
    copying.script.unlink()
    copying.room.failed_tick()
    capsys.readouterr()
    assert main(NUDGE) == 0
    (event,) = reported(capsys)
    assert event["status"] == "refused"
    assert len(copying.room.keys()) == 1


def test_a_slow_callboard_ends_the_copying_and_the_rest_is_counted(
    copying: Copying, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real, board, passed = time.monotonic, Services.board, [0.0]

    def slow(self: Services, *args: str) -> JSON:
        passed[0] += BOARD_SECONDS
        return board(self, *args)

    monkeypatch.setattr(time, "monotonic", lambda: real() + passed[0])
    monkeypatch.setattr(Services, "board", slow)
    failed = [copying.room.failed_tick() for _ in range(4)]
    capsys.readouterr()
    assert main(NUDGE) == 0
    assert len(copying.sent()) == 2
    (event,) = reported(capsys)
    assert (event["status"], event["key"], event["waiting"]) == (
        "out-of-time",
        f"slimemold-run-{failed[2]}",
        2,
    )


def test_a_copy_is_sent_after_the_room_messages_and_after_the_run_is_recorded(
    copying: Copying, monkeypatch: pytest.MonkeyPatch
) -> None:
    (copying.config.parent / "digest.toml").write_text('room = "daily"\nat = "00:00"\n')
    seen: list[tuple[int, str]] = []
    board = Services.board

    def watched(self: Services, *args: str) -> JSON:
        seen.append((len(copying.room.keys()), read(copying.room.store).records[-1].entry.kind))
        return board(self, *args)

    monkeypatch.setattr(Services, "board", watched)
    copying.room.failed_tick()
    assert main(NUDGE) == 0
    assert seen == [(2, "run-finish")]


def test_a_named_agent_the_clock_may_not_message_is_reported_and_the_others_get_the_copy(
    copying: Copying, capsys: pytest.CaptureFixture[str]
) -> None:
    copying.name("outsider", "sample")
    copying.room.failed_tick()
    capsys.readouterr()
    assert main(NUDGE) == 0
    (event,) = reported(capsys)
    assert (event["agent"], event["status"]) == ("outsider", "recipient-removed")
    assert copying.sent() == copying.of_the_room()


def test_the_administrators_list_also_bounds_who_gets_a_copy(
    copying: Copying, policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    policy.write_text('clock_recipients = ["other"]\n')
    copying.room.failed_tick()
    capsys.readouterr()
    assert main(NUDGE) == 0
    assert "recipient-removed" in [event["status"] for event in reported(capsys)]
    assert (len(copying.room.keys()), copying.sent()) == (1, [])


def test_an_agent_taken_off_the_list_between_two_copies_gets_no_more(
    copying: Copying,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    board = Services.board

    def then_off_the_list(self: Services, *args: str) -> JSON:
        reply = board(self, *args)
        with contextlib.redirect_stderr(io.StringIO()):
            install_list(copying.config.parent, tmp_path, "other")
        return reply

    install_list(copying.config.parent, tmp_path, "sample")
    monkeypatch.setattr(Services, "board", then_off_the_list)
    for _ in range(3):
        copying.room.failed_tick()
    capsys.readouterr()
    assert main(NUDGE) == 0
    assert len(copying.sent()) == 1
    assert [(row["status"], row["waiting"]) for row in reported(capsys)] == [
        ("recipient-removed", 2)
    ]


def test_a_pause_set_during_the_run_holds_the_copy(
    copying: Copying, policy: Path, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = marker_dir / "paused"
    set_marker(policy, marker)
    copying.room.sender(f'{copying.room.record}\ntouch "{marker}"')
    copying.room.failed_tick()
    capsys.readouterr()
    assert main(NUDGE) == 0
    assert [event["status"] for event in reported(capsys)] == ["paused"]
    assert (len(copying.room.keys()), copying.sent()) == (1, [])


def test_a_copy_for_an_agent_about_to_restart_is_stored_without_a_ring(copying: Copying) -> None:
    copying.room.failed_tick()
    soon = datetime.now() + timedelta(minutes=2)
    job = {"agent": "sample", "action": "restart", "cron": f"{soon.minute} {soon.hour} * * *"}
    copying.config.with_name("schedule.jsonl").write_text(json.dumps(job) + "\n")
    assert main(NUDGE) == 0
    (copy,) = copying.sent()
    assert copy.endswith("\n--no-ping\n--json")


@pytest.mark.parametrize("readable", [True, False])
def test_a_copy_for_an_agent_that_waits_for_its_provider_is_stored_without_a_ring(
    copying: Copying, readable: bool
) -> None:
    copying.room.failed_tick()
    record = waits(copying.config.parent, "sample") / "provider-out.json"
    if not readable:
        record.write_text("{")
    assert main(NUDGE) == (0 if readable else 1)
    copies = copying.sent()
    assert len(copies) == (1 if readable else 2)
    assert all(copy.endswith("\n--no-ping\n--json") for copy in copies)


def test_an_unreadable_schedule_is_reported_and_the_copy_is_stored_without_a_ring(
    copying: Copying, capsys: pytest.CaptureFixture[str]
) -> None:
    copying.room.failed_tick()
    copying.config.with_name("schedule.jsonl").write_text("not a schedule\n")
    capsys.readouterr()
    assert main(NUDGE) == 0
    (event,) = reported(capsys)
    assert (event["event"], event["status"]) == ("alert-copy", "schedule-unreadable")
    (copy,) = copying.sent()
    assert copy.endswith("\n--no-ping\n--json")


@pytest.mark.parametrize("pending", [Intent("restart", "dead00").encode(), "{"])
def test_a_copy_for_an_agent_whose_restart_is_unfinished_is_stored_without_a_ring(
    pending: str, copying: Copying
) -> None:
    copying.room.failed_tick()
    path = copying.ledger.parent / "pending/sample__20261224-0800.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(pending)
    assert main(NUDGE) == 0
    (copy,) = copying.sent()
    assert copy.endswith("\n--no-ping\n--json")


@pytest.mark.parametrize("damaged", ["setting", "ledger"])
def test_a_damaged_setting_or_ledger_is_reported_and_the_room_still_gets_its_message(
    damaged: str, copying: Copying, capsys: pytest.CaptureFixture[str]
) -> None:
    path = copying.config if damaged == "setting" else copying.ledger
    path.touch(mode=0o600)
    path.write_text("{")
    copying.room.failed_tick()
    capsys.readouterr()
    assert main(NUDGE) == 0
    (event,) = reported(capsys)
    assert (event["event"], event["status"]) == ("alert-copy", "error")
    assert (len(copying.room.keys()), copying.sent()) == (1, [])
    assert path.read_text() == "{"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        pytest.param(["poll", "--as-clock", "--apply"], 1, id="service-poll"),
        pytest.param(["poll", "--as-clock"], 0, id="preview"),
        pytest.param(["tick", "--as-clock", "--apply"], 0, id="tick"),
    ],
)
def test_only_the_applied_service_poll_starts_the_cleanup(
    clock_home: Path,
    policy: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    expected: int,
) -> None:
    started: list[Path] = []
    monkeypatch.setattr(
        "slimemold.commands.cleanup_cli.start_due",
        lambda paths, secrets, now: started.append(paths.state_dir),
    )
    monkeypatch.setattr("slimemold.commands.poll.run_poll_job", lambda *_, **__: 0)

    assert main(args) == 0
    assert started == [clock_home] * expected


def test_paused_clock_starts_no_cleanup(
    clock_home: Path, policy: Path, marker_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = marker_dir / "paused"
    marker.touch()
    set_marker(policy, marker)
    monkeypatch.setattr(
        "slimemold.commands.cleanup_cli.start_due",
        lambda *_: pytest.fail("started during a pause"),
    )

    assert main(["poll", "--as-clock", "--apply"]) == 0


def test_nudge_removes_old_cleanup_records(clock_home: Path, policy: Path) -> None:
    without_nudges(clock_home)
    old = cleanup_store.run_path(clock_home, datetime(2020, 1, 1, tzinfo=UTC), new_run_id())
    cleanup_store.save(old, {})

    main(["nudge", "--as-clock", "--apply"])

    assert not old.exists()
