import json
import os
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Literal

import pytest

from slimemold.cli import main
from slimemold.commands.common import BUILD as INSTALLED
from slimemold.config import clock_service
from slimemold.config.clock_install import ClockInstallation, MultipleClockAgentsError
from slimemold.config.service_policy import StartDecision
from slimemold.diagnostics.health import DAY, JOBS, Launchd, Observations, document, launchd_state
from slimemold.runtime import start_record
from slimemold.runtime._build import Build
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.start_record import StartRecord
from slimemold.runtime.store import NAME, Entry, Record, append, connect, window
from slimemold.scheduler.journal import Intent, Journal
from slimemold.scheduler.schedule import WINDOW, Cron, Job, Slot, recovery_deadline
from slimemold.scheduler.supervisor_state import (
    SCHEMA_VERSION as SUPERVISOR_SCHEMA,
)
from slimemold.scheduler.supervisor_state import (
    STATE_FILENAME,
    JobFailure,
    JobSnapshot,
    StartupError,
    SupervisorState,
    save_state,
)

NOW = 1_800_000_000
BUILD = Build("1.2.3", None)
NO_LAUNCHD = Launchd(None, warning="launchd evidence unavailable: test")
UNAVAILABLE = "launchd evidence unavailable: no last exit code for sample"
UNMATCHED = "launchd evidence withheld: it cannot be matched to the latest clock-tick run"


def run(
    name: str,
    start: int,
    exit: int | None = 0,
    *,
    job: str = "clock-tick",
    error: str | None = None,
) -> list[Entry]:
    entries = [Entry(start, name, None, "run-start", {"job": job, "service": True})]
    if error is not None:
        entries.append(Entry(start + 1, name, None, "event", {"event": "tick", "error": error}))
    if exit is not None:
        entries.append(Entry(start + 2, name, None, "run-finish", {"exit": exit}))
    return entries


def report(entries: list[Entry], launchd: Launchd = NO_LAUNCHD) -> dict[str, object]:
    return document(Observations([Record(0, e) for e in entries], launchd), NOW, BUILD)


def job(
    entries: list[Entry], launchd: Launchd = NO_LAUNCHD, name: str = "clock-tick"
) -> dict[str, object]:
    jobs = report(entries, launchd)["jobs"]
    assert isinstance(jobs, list)
    match = next(j for j in jobs if j["name"] == name)
    assert isinstance(match, dict)
    return match


def test_regular_successful_runs_are_healthy() -> None:
    entries = [e for n in range(12, 0, -1) for e in run(f"run_{n}", NOW - n * 300)]
    assert job(entries, Launchd(0)) == {
        "name": "clock-tick",
        "expected_interval_secs": 300,
        "last_run_at": NOW - 300,
        "last_success_at": NOW - 298,
        "last_error": None,
        "launchd_last_exit": 0,
        "failed_runs": [],
        "missed_slots": [],
        "unobserved_slots": [],
        "healthy": True,
        "reason": None,
    }


def test_a_later_success_keeps_the_earlier_failure_visible() -> None:
    entries = [
        *run("run_a", NOW - 900, 1, error="bellhop did not answer"),
        *run("run_b", NOW - 600),
        *run("run_c", NOW - 300),
    ]
    result = job(entries)
    assert result["healthy"] is True
    assert result["failed_runs"] == [{"started_at": NOW - 900, "exit": 1}]
    assert result["last_error"] == {"at": NOW - 898, "message": "bellhop did not answer"}


def test_a_failure_without_a_reported_error_names_its_exit_status() -> None:
    assert job(run("run_a", NOW - 300, 3))["last_error"] == {"at": NOW - 298, "message": "exit 3"}


def test_gaps_between_starts_are_unobserved_not_missed() -> None:
    result = job([*run("run_a", NOW - 1500), *run("run_b", NOW - 300)])
    assert result["missed_slots"] == []
    assert result["unobserved_slots"] == [NOW - 1200, NOW - 900, NOW - 600]
    late = job(run("run_a", NOW - 700))
    assert late["unobserved_slots"] == [NOW - 400]
    assert (late["healthy"], late["reason"]) == (False, "no successful run for 698 seconds")
    assert job(run("run_a", NOW - 599))["unobserved_slots"] == []


@pytest.mark.parametrize("name", ["clock-tick", "clock-nudge"])
def test_observed_pauses_are_not_runs_and_do_not_hide_other_gaps(name: str) -> None:
    before = NOW - 1800
    after = NOW - 300
    entries = [
        *run("run_before", before, job=name),
        Entry(
            NOW - 1500,
            "observed_pause",
            None,
            "event",
            {"event": name.removeprefix("clock-"), "status": "paused", "apply": True},
        ),
        *run("run_after", after, job=name),
    ]
    result = job(entries, name=name)
    assert result["last_run_at"] == after
    assert result["unobserved_slots"] == [NOW - 1200, NOW - 900, NOW - 600]
    assert (result["missed_slots"], result["failed_runs"]) == ([], [])


def test_a_paused_tick_does_not_replace_the_last_run_or_lend_it_launchd_exit() -> None:
    last_start = NOW - 600
    entries = [
        *run("run_before", last_start),
        Entry(
            NOW - 300,
            "observed_pause",
            None,
            "event",
            {"event": "tick", "status": "paused", "apply": True},
        ),
    ]
    result = job(entries, Launchd(0))
    assert (result["last_run_at"], result["last_success_at"]) == (last_start, last_start + 2)
    assert result["launchd_last_exit"] is None
    assert report(entries, Launchd(0))["warnings"] == [
        "launchd evidence withheld: a pause was observed since the latest clock-tick run"
    ]


@pytest.mark.parametrize(
    ("decision", "expected"),
    [("paused", "paused"), ("unavailable", "unavailable"), (None, "unavailable")],
)
def test_cli_reports_the_latest_applied_hold_without_counting_a_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    decision: str | None,
    expected: str,
) -> None:
    now = int(time.time())
    at = now - 60
    record_service_runs(tmp_path / NAME)
    earlier = {"event": "tick", "at": at, "status": "paused", "apply": True, "decision": "paused"}
    latest = {**earlier, "event": "nudge", "reason": "observed hold"}
    if decision is None:
        del latest["decision"]
    else:
        latest["decision"] = decision
    preview = {**earlier, "at": at + 1, "apply": False}
    save(
        tmp_path / NAME,
        [
            Entry(at, "earlier", None, "event", earlier),
            Entry(at, "latest", None, "event", latest),
            Entry(at + 1, "preview", None, "event", preview),
        ],
    )
    before = (tmp_path / NAME).read_bytes()
    code, result = health(tmp_path, capsys)
    assert (code, result["latest_pause"]) == (
        0,
        {"at": at, "job": "clock-nudge", "decision": expected, "reason": "observed hold"},
    )
    jobs = result["jobs"]
    assert isinstance(jobs, list)
    assert [(entry["name"], entry["failed_runs"], entry["missed_slots"]) for entry in jobs] == [
        ("clock-tick", [], []),
        ("clock-nudge", [], []),
    ]
    assert (tmp_path / NAME).read_bytes() == before


def test_a_long_run_overlapped_by_a_later_one_still_counts_its_recent_success() -> None:
    long_run = [
        Entry(NOW - 900, "run_long", None, "run-start", {"job": "clock-tick", "service": True}),
        Entry(NOW - 10, "run_long", None, "run-finish", {"exit": 0}),
    ]
    result = job([long_run[0], *run("run_busy", NOW - 700), long_run[1]])
    assert (result["last_success_at"], result["healthy"]) == (NOW - 10, True)


def test_an_unfinished_run_is_a_warning_and_never_a_failed_run() -> None:
    entries = [*run("run_a", NOW - 4000, None), *run("run_b", NOW - 300)]
    assert report(entries)["warnings"] == [
        NO_LAUNCHD.warning,
        f"clock-tick: run started at {NOW - 4000}: no finish observed",
    ]
    assert job(entries)["failed_runs"] == []
    assert report(run("run_a", NOW - 100, None))["warnings"] == [NO_LAUNCHD.warning]


def test_runs_started_by_hand_are_not_the_scheduled_job() -> None:
    by_hand = {"job": "clock-tick", "service": False}
    result = job(
        [
            Entry(NOW - 300, "run_a", None, "run-start", by_hand),
            Entry(NOW - 298, "run_a", None, "run-finish", {"exit": 0}),
        ]
    )
    assert (result["last_run_at"], result["healthy"], result["reason"]) == (
        None,
        False,
        "no run recorded",
    )


def test_only_failures_are_unhealthy_without_any_success() -> None:
    result = job(run("run_a", NOW - 300, 1))
    assert (result["healthy"], result["reason"]) == (False, "no successful run recorded")


def test_a_failed_launchd_exit_makes_the_tick_unhealthy_and_only_the_tick() -> None:
    entries = [
        *run("run_a", NOW - 600),
        *run("run_b", NOW - 300, 78),
        *run("run_n", NOW - 290, job="clock-nudge"),
    ]
    tick = job(entries, Launchd(78))
    assert (tick["launchd_last_exit"], tick["healthy"], tick["reason"]) == (
        78,
        False,
        "launchd reports exit 78",
    )
    nudge = job(entries, Launchd(78), "clock-nudge")
    assert (nudge["launchd_last_exit"], nudge["healthy"]) == (None, True)
    assert report(entries, Launchd(78))["warnings"] == []


def test_a_launchd_exit_that_contradicts_the_latest_tick_is_withheld_by_name() -> None:
    entries = [*run("run_a", NOW - 300), *run("run_n", NOW - 290, job="clock-nudge")]
    assert job(entries, Launchd(78))["launchd_last_exit"] is None
    assert report(entries, Launchd(78))["warnings"] == [
        "launchd evidence withheld: exit 78 does not match the latest clock-tick run (exit 0)"
    ]


@pytest.mark.parametrize(
    ("entries", "launchd"),
    [
        (
            [*run("run_a", NOW - 300), *run("run_n", NOW - 290, job="clock-nudge")],
            Launchd(0, "running"),
        ),
        (
            [*run("run_a", NOW - 300), *run("run_n", NOW - 290, job="clock-nudge")],
            Launchd(0, "spawn scheduled"),
        ),
        ([*run("run_a", NOW - 300), *run("run_n", NOW - 290, job="clock-nudge")], Launchd(0, None)),
        ([*run("run_a", NOW - 300), *run("run_b", NOW - 20, None)], Launchd(0)),
        ([*run("run_b", NOW - 20, None), *run("run_n", NOW - 10, job="clock-nudge")], Launchd(78)),
        ([*run("run_a", NOW - 20), *run("run_n", NOW - 10, None, job="clock-nudge")], Launchd(0)),
        (run("run_n", NOW - 290, job="clock-nudge"), Launchd(0)),
    ],
    ids=[
        "wrapper running",
        "unrecognised state",
        "no state",
        "tick unfinished",
        "tick unfinished, later nudge finished",
        "nudge unfinished",
        "no tick run",
    ],
)
def test_launchd_evidence_is_withheld_unless_it_matches_the_latest_tick(
    entries: list[Entry], launchd: Launchd
) -> None:
    assert job(entries, launchd)["launchd_last_exit"] is None
    assert report(entries, launchd)["warnings"] == [UNMATCHED]


@pytest.mark.parametrize("active_domain", ["user", "gui"])
@pytest.mark.parametrize(
    ("code", "output", "expected"),
    [
        (0, "\tstate = not running\n\tlast exit code = 78\n", Launchd(78)),
        (0, "\tstate = running\n\tlast exit code = 0\n", Launchd(0, "running")),
        (0, "\tlast exit code = 0\n", Launchd(0, None)),
        (0, "\tstate = running\n", Launchd(None, warning=UNAVAILABLE)),
        (113, "", Launchd(None, warning=UNAVAILABLE)),
    ],
)
def test_launchd_state_is_read_or_reported_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    active_domain: str,
    code: int,
    output: str,
    expected: Launchd,
) -> None:
    asked: list[list[str]] = []

    def fake(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        asked.append(argv)
        if argv == ["/bin/launchctl", "print", f"{active_domain}/501/sample"]:
            return subprocess.CompletedProcess(argv, code, output, "")
        return subprocess.CompletedProcess(argv, 113, "", "")

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", fake)
    assert launchd_state("sample", 501) == expected
    assert asked == [
        ["/bin/launchctl", "print", "user/501/sample"],
        ["/bin/launchctl", "print", "gui/501/sample"],
    ]


def save(path: Path, entries: list[Entry]) -> None:
    with closing(connect(path)) as connection:
        for entry in entries:
            append(connection, entry)


def start(job_name: str) -> dict[str, object]:
    return {"job": job_name, "version": "1.2.3", "service": True, "pid": 1}


def stored(name: str, job_name: str, begin: int, end: int, exit: int) -> list[Entry]:
    return [
        Entry(begin, name, None, "run-start", start(job_name)),
        Entry(end, name, None, "run-finish", {"exit": exit}),
    ]


def test_the_window_keeps_a_run_that_crosses_its_edge_and_the_latest_older_runs(
    tmp_path: Path,
) -> None:
    day = 24 * 60 * 60
    save(
        tmp_path / NAME,
        [
            *stored("run_ancient", "clock-tick", NOW - 3 * day, NOW - 3 * day + 2, 0),
            *stored("run_success", "clock-tick", NOW - 2 * day, NOW - 2 * day + 2, 0),
            *stored("run_failed", "clock-tick", NOW - 2 * day + 300, NOW - 2 * day + 302, 1),
            *stored("run_crossing", "clock-nudge", NOW - day - 100, NOW - day + 100, 1),
        ],
    )
    page = window(tmp_path / NAME, NOW - day, JOBS)
    assert [r.entry.run_id for r in page.records] == [
        "run_success",
        "run_success",
        "run_failed",
        "run_failed",
        "run_crossing",
        "run_crossing",
    ]
    result = document(Observations(page.records, NO_LAUNCHD), NOW, BUILD)
    jobs = result["jobs"]
    assert isinstance(jobs, list)
    tick, nudge = jobs
    assert (tick["last_run_at"], tick["last_success_at"]) == (
        NOW - 2 * day + 300,
        NOW - 2 * day + 2,
    )
    assert tick["failed_runs"] == []
    assert tick["last_error"] == {"at": NOW - 2 * day + 302, "message": "exit 1"}
    gaps = tick["unobserved_slots"]
    assert (len(gaps), gaps[0], gaps[-1]) == (287, NOW - day + 300, NOW - 300)
    assert nudge["failed_runs"] == [{"started_at": NOW - day - 100, "exit": 1}]


def test_the_latest_failure_is_kept_when_it_is_older_than_the_window(tmp_path: Path) -> None:
    day = 24 * 60 * 60
    save(
        tmp_path / NAME,
        [
            *stored("run_failed", "clock-tick", NOW - 2 * day, NOW - 2 * day + 2, 1),
            *stored("run_between", "clock-tick", NOW - 2 * day + 300, NOW - 2 * day + 302, 0),
            *stored("run_recent", "clock-tick", NOW - 300, NOW - 298, 0),
        ],
    )
    page = window(tmp_path / NAME, NOW - day, JOBS)
    assert {r.entry.run_id for r in page.records} == {"run_failed", "run_recent"}
    jobs = document(Observations(page.records, NO_LAUNCHD), NOW, BUILD)["jobs"]
    assert isinstance(jobs, list)
    assert jobs[0]["last_error"] == {"at": NOW - 2 * day + 2, "message": "exit 1"}
    assert (jobs[0]["failed_runs"], jobs[0]["healthy"]) == ([], True)


def test_latest_runs_are_chosen_by_observed_time_not_insertion_order(tmp_path: Path) -> None:
    day = 24 * 60 * 60
    save(
        tmp_path / NAME,
        [
            *stored("run_newer", "clock-tick", NOW - 2 * day, NOW - 2 * day + 2, 0),
            *stored("run_older", "clock-tick", NOW - 3 * day, NOW - 3 * day + 2, 0),
        ],
    )
    page = window(tmp_path / NAME, NOW - day, JOBS)
    assert {r.entry.run_id for r in page.records} == {"run_newer"}


def record_service_runs(path: Path) -> None:
    now = int(time.time())
    save(path, [e for name in JOBS for e in stored(f"run_{name}", name, now - 5, now - 4, 0)])


def test_health_correlates_the_installed_label_without_a_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    record_service_runs(tmp_path / NAME)
    label = "org.example.slimemold-tick"
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover", lambda home, uid: ClockInstallation(label)
    )

    def launchctl(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv[:2] == ["/bin/launchctl", "print"] and argv[2].endswith(f"/{label}")
        if argv[2].startswith("user/"):
            return subprocess.CompletedProcess(
                argv, 0, "state = not running\nlast exit code = 0\n", ""
            )
        return subprocess.CompletedProcess(argv, 113, "", "")

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", launchctl)
    assert main(["health", "--state-dir", str(tmp_path)]) == 0
    tick, nudge = json.loads(capsys.readouterr().out)["jobs"]
    assert (tick["name"], tick["launchd_last_exit"]) == ("clock-tick", 0)
    assert (nudge["name"], nudge["launchd_last_exit"]) == ("clock-nudge", None)


def health(state: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, object]]:
    code = main(["health", "--json", "--state-dir", str(state), "--launchd-label", "no.such.label"])
    result = json.loads(capsys.readouterr().out)
    assert isinstance(result, dict)
    return code, result


def test_cli_reports_recent_service_runs_as_healthy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record_service_runs(tmp_path / NAME)
    before = (tmp_path / NAME).read_bytes()
    code, result = health(tmp_path, capsys)
    assert code == 0
    assert (result["schema_version"], result["version"], result["status"]) == (
        1,
        INSTALLED.version,
        "ok",
    )
    assert result["latest_pause"] is None
    warnings = result["warnings"]
    assert isinstance(warnings, list) and len(warnings) == 1
    assert warnings[0].startswith("launchd evidence unavailable: ")
    jobs = result["jobs"]
    assert isinstance(jobs, list)
    assert [(j["name"], j["healthy"]) for j in jobs] == [
        ("clock-tick", True),
        ("clock-nudge", True),
    ]
    assert (tmp_path / NAME).read_bytes() == before


def pending_restart(journal: Journal, agent: str, due_at: int, intent: Intent) -> Slot:
    slot = Slot(Job(agent, "restart", Cron.parse("* * * * *")), due_at // 60)
    journal.save(slot, intent)
    return slot


@pytest.mark.parametrize("elapsed", [35 * 60 + 59, 36 * 60])
def test_cli_counts_each_issued_restart_only_at_its_recovery_deadline(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    elapsed: int,
) -> None:
    monkeypatch.setattr("time.time", lambda: NOW + elapsed)
    monkeypatch.setattr(
        "slimemold.config.service_policy.installed_start_decision",
        lambda: StartDecision("allowed", "test policy"),
    )
    record_service_runs(tmp_path / NAME)
    journal = Journal(tmp_path)
    issued = Intent("restart", "old-session", sending=True, message="cb_123456789abc")
    slots = [pending_restart(journal, agent, NOW, issued) for agent in ("one", "two")]
    pending_restart(journal, "unset", NOW, Intent("restart", "old-session"))
    pending_restart(journal, "launch", NOW, Intent("launch", None))
    pending_restart(journal, "ancient", NOW - 2 * 86400, issued)
    fired = pending_restart(journal, "done", NOW, issued)
    journal.finish(fired, "new-session")
    journal.save(fired, issued)
    inputs = [journal.file("pending", slot) for slot in (*slots, fired)]
    before = [path.read_bytes() for path in inputs]

    code, result = health(tmp_path, capsys)
    assert (code, result["restart_misses"]) == (
        0,
        []
        if elapsed < 36 * 60
        else [
            {"agent": agent, "due_at": NOW, "deadline_at": NOW + elapsed}
            for agent in ("one", "two")
        ],
    )
    jobs = result["jobs"]
    assert isinstance(jobs, list)
    assert [(j["name"], j["healthy"], j["missed_slots"]) for j in jobs] == [
        ("clock-tick", True, []),
        ("clock-nudge", True, []),
    ]
    assert [path.read_bytes() for path in inputs] == before


@pytest.mark.parametrize("held", ["paused", "unavailable"])
def test_cli_withholds_restart_deadline_evidence_while_autonomous_work_is_held(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    held: Literal["paused", "unavailable"],
) -> None:
    monkeypatch.setattr("time.time", lambda: NOW + 36 * 60)
    monkeypatch.setattr(
        "slimemold.config.service_policy.installed_start_decision",
        lambda: StartDecision(held, "test hold"),
    )
    record_service_runs(tmp_path / NAME)
    pending_restart(
        Journal(tmp_path), "one", NOW, Intent("restart", "old", True, "cb_123456789abc")
    )
    code, result = health(tmp_path, capsys)
    warnings = result["warnings"]
    assert isinstance(warnings, list)
    assert (code, result["restart_misses"], warnings[-1]) == (
        0,
        None,
        "restart evidence withheld: test hold",
    )


def test_cli_omits_a_miss_when_a_recorded_hold_fell_in_that_slots_recovery_window(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = NOW + 37 * 60
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr(
        "slimemold.config.service_policy.installed_start_decision",
        lambda: StartDecision("allowed", "test policy"),
    )
    record_service_runs(tmp_path / NAME)
    journal = Journal(tmp_path)
    issued = Intent("restart", "old", True, "cb_123456789abc")
    pending_restart(journal, "held", NOW, issued)
    pending_restart(journal, "earlier", NOW - 40 * 60, issued)
    hold = now - 60
    save(
        tmp_path / NAME,
        [
            Entry(
                hold,
                "hold",
                None,
                "event",
                {
                    "event": "tick",
                    "at": hold,
                    "status": "paused",
                    "decision": "paused",
                    "apply": True,
                },
            )
        ],
    )
    code, result = health(tmp_path, capsys)
    warnings = result["warnings"]
    assert isinstance(warnings, list)
    assert (code, result["restart_misses"]) == (
        0,
        [{"agent": "earlier", "due_at": NOW - 40 * 60, "deadline_at": NOW - 4 * 60}],
    )
    assert (
        warnings[-1]
        == f"restart held due {NOW}: clock hold observed in its slot or recovery window"
    )


def test_an_old_hold_still_applies_at_the_last_eligible_restart_deadline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    deadline = recovery_deadline(NOW // 60)
    now = deadline + DAY
    hold = NOW - WINDOW * 60
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr(
        "slimemold.config.service_policy.installed_start_decision",
        lambda: StartDecision("allowed", "test policy"),
    )
    record_service_runs(tmp_path / NAME)
    issued = Intent("restart", "old", True, "cb_123456789abc")
    journal = Journal(tmp_path)
    pending_restart(journal, "held", NOW, issued)
    unrelated = NOW + 60
    pending_restart(journal, "other", unrelated, issued)
    save(
        tmp_path / NAME,
        [
            Entry(
                hold,
                "hold",
                None,
                "event",
                {
                    "event": "tick",
                    "at": hold,
                    "status": "paused",
                    "apply": True,
                    "decision": "paused",
                },
            )
        ],
    )

    code, result = health(tmp_path, capsys)
    assert (code, result["latest_pause"], result["restart_misses"]) == (
        0,
        None,
        [{"agent": "other", "due_at": unrelated, "deadline_at": deadline + 60}],
    )
    warnings = result["warnings"]
    assert isinstance(warnings, list)
    assert f"restart held due {NOW}: clock hold observed in its slot or recovery window" in warnings


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        ("", "Expecting value"),
        (
            json.dumps({"target_minute": NOW // 60 + 1, "session_id": "new-session"}),
            "fired record does not identify this slot",
        ),
        (
            json.dumps({"target_minute": NOW // 60, "session_id": ""}),
            "invalid service identifier",
        ),
    ],
)
def test_invalid_fired_evidence_withholds_only_its_own_miss(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    contents: str,
    message: str,
) -> None:
    now = recovery_deadline(NOW // 60)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr(
        "slimemold.config.service_policy.installed_start_decision",
        lambda: StartDecision("allowed", "test policy"),
    )
    record_service_runs(tmp_path / NAME)
    journal = Journal(tmp_path)
    intent = Intent("restart", "old", True, "cb_123456789abc")
    slot = pending_restart(journal, "bad", NOW, intent)
    pending_restart(journal, "valid", NOW, intent)
    fired = journal.file("fired", slot)
    fired.parent.mkdir()
    fired.write_text(contents)

    code, result = health(tmp_path, capsys)
    warnings = result["warnings"]
    assert isinstance(warnings, list)
    assert (code, result["restart_misses"]) == (
        0,
        [{"agent": "valid", "due_at": NOW, "deadline_at": now}],
    )
    assert warnings[-1].startswith(f"restart evidence unavailable for {fired.name}: {message}")
    assert fired.read_text() == contents


def test_cli_preserves_confirmed_misses_alongside_unreadable_pending_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = NOW + 36 * 60
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr(
        "slimemold.config.service_policy.installed_start_decision",
        lambda: StartDecision("allowed", "test policy"),
    )
    record_service_runs(tmp_path / NAME)
    journal = Journal(tmp_path)
    issued = Intent("restart", "old", True, "cb_123456789abc")
    pending_restart(journal, "valid", NOW, issued)
    bad = journal.file("pending", pending_restart(journal, "bad", NOW, issued))
    bad.write_text("not JSON")
    code, result = health(tmp_path, capsys)
    warnings = result["warnings"]
    assert isinstance(warnings, list)
    assert (code, result["restart_misses"]) == (
        0,
        [{"agent": "valid", "due_at": NOW, "deadline_at": now}],
    )
    assert warnings[-1].startswith(f"restart evidence unavailable for {bad.name}:")
    assert bad.read_text() == "not JSON"


def test_cli_without_history_is_a_valid_unhealthy_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, result = health(tmp_path / "state", capsys)
    jobs = result["jobs"]
    warnings = result["warnings"]
    assert isinstance(jobs, list) and isinstance(warnings, list)
    assert (code, result["status"], warnings[0]) == (1, "ok", "no run history yet")
    assert [j["reason"] for j in jobs] == ["no run recorded"] * 2
    assert not (tmp_path / "state").exists()


def test_cli_with_an_unreadable_store_exits_2_with_an_error_document(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / NAME).write_text("not a database")
    code, result = health(tmp_path, capsys)
    assert code == 2
    assert {k: result[k] for k in ("schema_version", "status", "warnings")} == {
        "schema_version": 1,
        "status": "error",
        "warnings": [],
    }
    error = result["error"]
    assert isinstance(error, dict)
    assert error["code"] == "store_unreadable" and "DatabaseError" in error["message"]
    assert "jobs" not in result


def test_cli_with_an_inaccessible_state_directory_exits_2_with_an_error_document(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    state.chmod(0)
    try:
        code, result = health(state, capsys)
    finally:
        state.chmod(0o700)
    error = result["error"]
    assert isinstance(error, dict)
    assert (code, result["status"], error["code"]) == (2, "error", "store_unreadable")
    assert "PermissionError" in error["message"]


def test_cli_names_unreadable_history_rows_and_still_judges_the_rest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record_service_runs(tmp_path / NAME)
    insert = "INSERT INTO events (at, run_id, trigger_id, kind, body) VALUES (?, ?, ?, ?, ?)"
    with closing(connect(tmp_path / NAME)) as connection:
        connection.execute(insert, (int(time.time()), "run_x", None, "run-start", "{not json"))
    code, result = health(tmp_path, capsys)
    warnings = result["warnings"]
    assert isinstance(warnings, list)
    assert (code, warnings[0]) == (0, "history row 5: body is not JSON")


def write_antigravity_launcher(config_home: Path, app_home: Path, fleet_root: Path) -> Path:
    launcher = config_home / "slimemold/launcher.toml"
    launcher.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    launcher.write_text(
        "[antigravity]\n"
        f'home = "{app_home}"\n'
        f'fleet_root = "{fleet_root}"\n'
        'hooklinesinker = "/fixture/bin/hooklinesinker"\n'
        'startup_hook = "/fixture/bin/python -I -m slimemold.antigravity_hook"\n'
        "required_settings = {}\n",
        encoding="utf-8",
    )
    return launcher


@pytest.mark.parametrize(
    ("place_state", "expected_fragment"),
    [
        ("right_link", None),
        ("missing", None),
        ("folder", "blocked by a directory"),
        ("file", "blocked by something else"),
        ("broken_link", "is broken"),
        ("other_link", "points to"),
    ],
)
def test_health_warns_when_antigravity_fleet_root_link_is_blocked_or_wrong(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    place_state: str,
    expected_fragment: str | None,
) -> None:
    root = tmp_path.resolve()
    config_home = root / "config"
    state_dir = root / "state"
    state_dir.mkdir(parents=True)
    app_home = root / "antigravity"
    app_home.mkdir(mode=0o700)
    fleet_root = root / "catalog"
    fleet_root.mkdir()
    other = root / "other"
    other.mkdir()
    write_antigravity_launcher(config_home, app_home, fleet_root)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))

    place = app_home / fleet_root.name
    if place_state == "right_link":
        place.symlink_to(fleet_root, target_is_directory=True)
    elif place_state == "folder":
        place.mkdir()
    elif place_state == "file":
        place.write_text("occupied", encoding="utf-8")
    elif place_state == "broken_link":
        place.symlink_to(root / "gone")
    elif place_state == "other_link":
        place.symlink_to(other, target_is_directory=True)

    record_service_runs(state_dir / NAME)
    code, result = health(state_dir, capsys)
    warnings = result["warnings"]
    assert isinstance(warnings, list)
    assert code == 0
    link_warnings = [w for w in warnings if "Antigravity fleet root link" in w]
    if expected_fragment is None:
        assert link_warnings == []
    else:
        assert len(link_warnings) == 1
        assert expected_fragment in link_warnings[0]
        assert str(place) in link_warnings[0]


def test_health_warns_when_launcher_file_for_antigravity_link_is_unreadable(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    config_home = root / "config"
    state_dir = root / "state"
    state_dir.mkdir(parents=True)
    bad_launcher = config_home / "slimemold/launcher.toml"
    bad_launcher.parent.mkdir(mode=0o700, parents=True)
    bad_launcher.write_text("not valid toml = [", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))

    record_service_runs(state_dir / NAME)
    code, result = health(state_dir, capsys)
    warnings = result["warnings"]
    assert isinstance(warnings, list)
    assert code == 0
    assert any(w.startswith("Antigravity fleet root link not checked:") for w in warnings)


@pytest.mark.parametrize(
    ("code", "output", "expected"),
    [
        (
            0,
            "\tstate = running\n\tlast exit code = (never exited)\n",
            Launchd(None, "running", supervised=True),
        ),
        (
            0,
            "\tstate = running\n\tlast exit code = 0\n",
            Launchd(0, "running", supervised=True),
        ),
        (
            0,
            "\tstate = not running\n\tlast exit code = 1\n",
            Launchd(1, "not running", supervised=True),
        ),
        (
            0,
            "\tother = value\n",
            Launchd(
                None,
                state=None,
                warning="launchd evidence unavailable: no state for sample",
                supervised=True,
            ),
        ),
        (
            113,
            "",
            Launchd(None, state=None, supervised=True, unloaded=True),
        ),
        (
            1,
            "",
            Launchd(
                None,
                state=None,
                warning="launchd evidence unavailable: gui/501: launchctl exited 1 for sample",
                supervised=True,
            ),
        ),
    ],
)
def test_launchd_state_supervised_handles_never_exited_and_unloaded(
    monkeypatch: pytest.MonkeyPatch, code: int, output: str, expected: Launchd
) -> None:
    asked: list[list[str]] = []

    def fake(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        asked.append(argv)
        if argv == ["/bin/launchctl", "print", "gui/501/sample"]:
            return subprocess.CompletedProcess(argv, code, output, "")
        return subprocess.CompletedProcess(argv, 113, "", "")

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", fake)
    assert launchd_state("sample", 501, supervised=True) == expected
    assert asked == [
        ["/bin/launchctl", "print", "user/501/sample"],
        ["/bin/launchctl", "print", "gui/501/sample"],
    ]


def test_launchd_state_reports_conflict_and_second_domain_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def both_loaded(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, "\tstate = running\n\tlast exit code = 0\n", "")

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", both_loaded)
    assert launchd_state("sample", 501, supervised=True) == Launchd(
        None,
        state=None,
        warning="launchd conflict: sample is loaded in both user/501 and gui/501",
        supervised=True,
        conflict=True,
    )

    def user_ok_gui_no_login_error(
        argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "print", "user/501/sample"]:
            return subprocess.CompletedProcess(
                argv, 0, "\tstate = running\n\tlast exit code = 0\n", ""
            )
        return subprocess.CompletedProcess(argv, 125, "SECRET_RAW_STDOUT", "SECRET_RAW_STDERR")

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", user_ok_gui_no_login_error)
    errored = launchd_state("sample", 501, supervised=True)
    assert errored == Launchd(
        None,
        state=None,
        warning="launchd evidence unavailable: gui/501: launchctl exited 125 for sample",
        supervised=True,
    )
    assert "SECRET_RAW_STDOUT" not in (errored.warning or "")
    assert "SECRET_RAW_STDERR" not in (errored.warning or "")

    def user_ok_gui_timeout(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "print", "user/501/sample"]:
            return subprocess.CompletedProcess(
                argv, 0, "\tstate = running\n\tlast exit code = 0\n", ""
            )
        raise subprocess.TimeoutExpired(argv, 5)

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", user_ok_gui_timeout)
    timed_out = launchd_state("sample", 501, supervised=True)
    assert timed_out.conflict is False
    assert timed_out.warning is not None
    assert timed_out.warning.startswith("launchd evidence unavailable: gui/501: ")
    assert "timed out" in timed_out.warning


def test_launchd_state_allows_absent_gui_domain_and_refuses_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def user_ok_gui_absent(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "print", "user/501/sample"]:
            return subprocess.CompletedProcess(
                argv, 0, "\tstate = running\n\tlast exit code = 0\n", ""
            )
        return subprocess.CompletedProcess(
            argv, 112, "", "Could not find domain for user gui: 501\n"
        )

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", user_ok_gui_absent)
    assert launchd_state("sample", 501, supervised=True) == Launchd(0, "running", supervised=True)

    def user_missing_gui_absent(
        argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "print", "user/501/sample"]:
            return subprocess.CompletedProcess(argv, 113, "", "")
        return subprocess.CompletedProcess(
            argv, 112, "", "Could not find domain for user gui: 501\n"
        )

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", user_missing_gui_absent)
    assert launchd_state("sample", 501, supervised=True) == Launchd(
        None, state=None, supervised=True, unloaded=True
    )

    def user_ok_gui_wrong_uid(
        argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "print", "user/501/sample"]:
            return subprocess.CompletedProcess(
                argv, 0, "\tstate = running\n\tlast exit code = 0\n", ""
            )
        return subprocess.CompletedProcess(
            argv, 112, "", "Could not find domain for user gui: 502\n"
        )

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", user_ok_gui_wrong_uid)
    wrong_uid = launchd_state("sample", 501, supervised=True)
    assert wrong_uid == Launchd(
        None,
        state=None,
        warning="launchd evidence unavailable: gui/501: launchctl exited 112 for sample",
        supervised=True,
    )
    assert "502" not in (wrong_uid.warning or "")


def test_health_paused_semantics_with_user_113_and_absent_gui_domain(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    record_service_runs(tmp_path / NAME)
    label = "org.example.slimemold-clock"
    uid = os.getuid()
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover",
        lambda home, uid: ClockInstallation(label, supervised=True),
    )

    def user_113_gui_absent(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[2].startswith("user/"):
            return subprocess.CompletedProcess(argv, 113, "", "")
        return subprocess.CompletedProcess(
            argv, 112, "", f"Could not find domain for user gui: {uid}\n"
        )

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", user_113_gui_absent)
    monkeypatch.setattr(
        "slimemold.config.service_policy.installed_start_decision",
        lambda: StartDecision("paused", "pause marker present"),
    )
    code = main(["health", "--json", "--state-dir", str(tmp_path)])
    result = json.loads(capsys.readouterr().out)
    assert (code, result["warnings"]) == (0, [])

    monkeypatch.setattr(
        "slimemold.config.service_policy.installed_start_decision",
        lambda: StartDecision("allowed", "pause marker absent"),
    )
    code = main(["health", "--json", "--state-dir", str(tmp_path)])
    result = json.loads(capsys.readouterr().out)
    assert (code, result["warnings"]) == (0, ["supervisor LaunchAgent is not loaded"])


def test_health_marks_clock_tick_unhealthy_on_dual_domain_conflict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    record_service_runs(tmp_path / NAME)
    label = "org.example.slimemold-clock"
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover",
        lambda home, uid: ClockInstallation(label, supervised=True),
    )

    def both_domains(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, "\tstate = running\n\tlast exit code = 0\n", "")

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", both_domains)
    code = main(["health", "--json", "--state-dir", str(tmp_path)])
    result = json.loads(capsys.readouterr().out)
    assert code == 1
    expected_msg = (
        f"launchd conflict: {label} is loaded in both user/{os.getuid()} and gui/{os.getuid()}"
    )
    assert expected_msg in result["warnings"]
    tick, nudge = result["jobs"]
    assert (tick["healthy"], tick["reason"]) == (False, expected_msg)
    assert nudge["healthy"] is True


def test_legacy_health_document_omits_supervisor_field() -> None:
    entries = [*run("run_t", NOW - 300), *run("run_n", NOW - 290, job="clock-nudge")]
    doc = report(entries, Launchd(0))
    assert "supervisor" not in doc


def test_supervised_running_launchd_is_healthy_with_null_launchd_exit_and_supervisor_doc(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    record_service_runs(tmp_path / NAME)
    state = SupervisorState(
        schema_version=SUPERVISOR_SCHEMA,
        pid=43210,
        started_at=now - 600,
        updated_at=now - 5,
        active=(),
        jobs={
            "tick": JobSnapshot(
                running=False,
                last_started_at=now - 5,
                last_finished_at=now - 4,
                last_exit=0,
                last_status="ok",
            ),
            "nudge": JobSnapshot(
                running=False,
                last_started_at=now - 5,
                last_finished_at=now - 4,
                last_exit=0,
                last_status="ok",
            ),
        },
    )
    save_state(tmp_path, state)
    label = "org.example.slimemold-clock"
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover",
        lambda home, uid: ClockInstallation(label, supervised=True),
    )

    def launchctl(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv[:2] == ["/bin/launchctl", "print"] and argv[2].endswith(f"/{label}")
        if argv[2].startswith("user/"):
            return subprocess.CompletedProcess(
                argv, 0, "\tstate = running\n\tlast exit code = (never exited)\n", ""
            )
        return subprocess.CompletedProcess(argv, 113, "", "")

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", launchctl)
    code = main(["health", "--json", "--state-dir", str(tmp_path)])
    result = json.loads(capsys.readouterr().out)
    assert code == 0
    assert result["schema_version"] == 1
    assert result["warnings"] == []
    assert [(j["name"], j["launchd_last_exit"], j["healthy"]) for j in result["jobs"]] == [
        ("clock-tick", None, True),
        ("clock-nudge", None, True),
    ]
    assert result["supervisor"] == {
        "pid": 43210,
        "started_at": now - 600,
        "updated_at": now - 5,
        "launchd_state": "running",
        "launchd_last_exit": None,
        "startup_error": None,
        "config_error": None,
        "conflict_error": None,
        "held_lanes": [],
        "jobs": {
            "tick": {
                "running": False,
                "pid": None,
                "last_started_at": now - 5,
                "last_finished_at": now - 4,
                "last_duration_secs": None,
                "last_exit": 0,
                "last_status": "ok",
                "restarts": 0,
            },
            "nudge": {
                "running": False,
                "pid": None,
                "last_started_at": now - 5,
                "last_finished_at": now - 4,
                "last_duration_secs": None,
                "last_exit": 0,
                "last_status": "ok",
                "restarts": 0,
            },
        },
    }


def test_supervised_stopped_launchd_emits_warning_and_exposes_supervisor_fields() -> None:
    entries = [*run("run_t", NOW - 300), *run("run_n", NOW - 290, job="clock-nudge")]
    doc = document(
        Observations(
            [Record(0, e) for e in entries],
            Launchd(1, "not running", supervised=True),
        ),
        NOW,
        BUILD,
    )
    assert doc["warnings"] == [
        "supervisor LaunchAgent is not running (state: not running, last exit: 1)"
    ]
    assert doc["supervisor"] == {
        "pid": None,
        "started_at": None,
        "updated_at": None,
        "launchd_state": "not running",
        "launchd_last_exit": 1,
        "startup_error": None,
        "config_error": None,
        "conflict_error": None,
        "held_lanes": [],
        "jobs": {},
    }


def test_supervised_startup_error_marks_clock_tick_unhealthy_immediately(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    record_service_runs(tmp_path / NAME)
    state = SupervisorState(
        schema_version=SUPERVISOR_SCHEMA,
        pid=54321,
        started_at=now - 10,
        updated_at=now - 1,
        active=(),
        jobs={},
        startup_error=StartupError(at=now - 1, message="conflicting LaunchAgents are loaded"),
    )
    save_state(tmp_path, state)
    label = "org.example.slimemold-clock"
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover",
        lambda home, uid: ClockInstallation(label, supervised=True),
    )

    def launchctl(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[2].startswith("user/"):
            return subprocess.CompletedProcess(
                argv, 0, "\tstate = not running\n\tlast exit code = 1\n", ""
            )
        return subprocess.CompletedProcess(argv, 113, "", "")

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", launchctl)
    code = main(["health", "--json", "--state-dir", str(tmp_path)])
    result = json.loads(capsys.readouterr().out)
    assert code == 1
    assert "supervisor startup failed: conflicting LaunchAgents are loaded" in result["warnings"]
    assert result["supervisor"]["startup_error"] == {
        "at": now - 1,
        "message": "conflicting LaunchAgents are loaded",
    }
    tick, nudge = result["jobs"]
    assert (tick["healthy"], tick["reason"]) == (
        False,
        "supervisor startup failed: conflicting LaunchAgents are loaded",
    )
    assert nudge["healthy"] is True


def test_supervised_job_failure_before_sqlite_surfaces_without_duplicating_recorded_failures() -> (
    None
):
    entries = [
        *run("run_t_ok", NOW - 500),
        *run("run_n_ok", NOW - 490, job="clock-nudge"),
    ]
    sup = SupervisorState(
        schema_version=SUPERVISOR_SCHEMA,
        pid=1234,
        started_at=NOW - 1000,
        updated_at=NOW - 10,
        active=(),
        jobs={
            "tick": JobSnapshot(
                running=False,
                last_started_at=NOW - 200,
                last_finished_at=NOW - 20,
                last_exit=-15,
                last_status="timeout",
            ),
            "nudge": JobSnapshot(
                running=False,
                last_started_at=NOW - 490,
                last_finished_at=NOW - 488,
                last_exit=0,
                last_status="ok",
            ),
        },
    )
    doc = document(
        Observations(
            [Record(0, e) for e in entries],
            Launchd(None, "running", supervised=True),
            supervisor=sup,
        ),
        NOW,
        BUILD,
    )
    jobs = doc["jobs"]
    assert isinstance(jobs, list)
    tick, nudge = jobs
    assert tick["failed_runs"] == [{"started_at": NOW - 200, "exit": -15}]
    assert tick["last_error"] == {
        "at": NOW - 20,
        "message": "supervisor reports timeout (exit -15)",
    }
    assert (tick["healthy"], tick["reason"]) == (
        False,
        "supervisor reports timeout (exit -15)",
    )
    assert nudge["healthy"] is True

    # Already-recorded SQLite failure is not duplicated and keeps SQLite's message.
    recorded_entries = [
        *run("run_t_ok", NOW - 500),
        *run("run_t_fail", NOW - 200, 1, error="bellhop did not answer"),
        *run("run_n_ok", NOW - 490, job="clock-nudge"),
    ]
    recorded_sup = SupervisorState(
        schema_version=SUPERVISOR_SCHEMA,
        pid=1234,
        started_at=NOW - 1000,
        updated_at=NOW - 190,
        active=(),
        jobs={
            "tick": JobSnapshot(
                running=False,
                last_started_at=NOW - 201,
                last_finished_at=NOW - 198,
                last_exit=1,
                last_status="failed",
            ),
        },
    )
    doc_recorded = document(
        Observations(
            [Record(0, e) for e in recorded_entries],
            Launchd(None, "running", supervised=True),
            supervisor=recorded_sup,
        ),
        NOW,
        BUILD,
    )
    recorded_jobs = doc_recorded["jobs"]
    assert isinstance(recorded_jobs, list)
    assert recorded_jobs[0]["failed_runs"] == [{"started_at": NOW - 200, "exit": 1}]
    assert recorded_jobs[0]["last_error"] == {
        "at": NOW - 198,
        "message": "bellhop did not answer",
    }
    assert (recorded_jobs[0]["healthy"], recorded_jobs[0]["reason"]) == (
        False,
        "supervisor reports exit 1",
    )

    # An in-flight rerun after a failure must not fabricate a failed_runs entry for the new start.
    inflight_sup = SupervisorState(
        schema_version=SUPERVISOR_SCHEMA,
        pid=1234,
        started_at=NOW - 1000,
        updated_at=NOW - 5,
        active=(),
        jobs={
            "tick": JobSnapshot(
                running=True,
                pid=9999,
                last_started_at=NOW - 5,
                last_finished_at=NOW - 198,
                last_exit=1,
                last_status="failed",
            ),
        },
    )
    doc_inflight = document(
        Observations(
            [Record(0, e) for e in recorded_entries],
            Launchd(None, "running", supervised=True),
            supervisor=inflight_sup,
        ),
        NOW,
        BUILD,
    )
    inflight_jobs = doc_inflight["jobs"]
    assert isinstance(inflight_jobs, list)
    assert inflight_jobs[0]["failed_runs"] == [{"started_at": NOW - 200, "exit": 1}]


def test_supervised_corrupt_state_file_is_reported_in_warnings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    record_service_runs(tmp_path / NAME)
    corrupt = tmp_path / STATE_FILENAME
    corrupt.write_text("{not valid json", encoding="utf-8")
    corrupt.chmod(0o600)
    label = "org.example.slimemold-clock"
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover",
        lambda home, uid: ClockInstallation(label, supervised=True),
    )
    monkeypatch.setattr(
        "slimemold.config.clock_service.subprocess.run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv,
            0 if argv[2].startswith("user/") else 113,
            "\tstate = running\n\tlast exit code = (never exited)\n"
            if argv[2].startswith("user/")
            else "",
            "",
        ),
    )
    code = main(["health", "--json", "--state-dir", str(tmp_path)])
    result = json.loads(capsys.readouterr().out)
    assert code == 0
    assert any(w.startswith("supervisor state unavailable:") for w in result["warnings"])


def test_supervised_pause_and_shutdown_request_hold_keep_clean_warnings() -> None:
    entries = [
        *run("run_t", NOW - 300),
        *run("run_n", NOW - 290, job="clock-nudge"),
        Entry(
            NOW - 60,
            "shutdown_hold",
            None,
            "event",
            {
                "event": "tick",
                "status": "paused",
                "decision": "paused",
                "reason": "cycle shutdown requested",
                "apply": True,
            },
        ),
    ]
    doc = document(
        Observations(
            [Record(0, e) for e in entries],
            Launchd(None, "running", supervised=True),
        ),
        NOW,
        BUILD,
    )
    assert doc["warnings"] == []
    assert doc["latest_pause"] == {
        "at": NOW - 60,
        "job": "clock-tick",
        "decision": "paused",
        "reason": "cycle shutdown requested",
    }
    jobs = doc["jobs"]
    assert isinstance(jobs, list)
    assert [(j["name"], j["launchd_last_exit"], j["healthy"]) for j in jobs] == [
        ("clock-tick", None, True),
        ("clock-nudge", None, True),
    ]


def test_legacy_health_ignores_leftover_supervisor_state_on_disk(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    record_service_runs(tmp_path / NAME)
    save_state(
        tmp_path,
        SupervisorState(
            schema_version=SUPERVISOR_SCHEMA,
            pid=0,
            started_at=now - 120,
            updated_at=now - 10,
            active=(),
            jobs={
                "tick": JobSnapshot(
                    running=False,
                    last_started_at=now - 60,
                    last_finished_at=now - 50,
                    last_exit=1,
                    last_status="failed",
                )
            },
            startup_error=StartupError(at=now - 10, message="conflicting LaunchAgents are loaded"),
        ),
    )
    label = "org.example.slimemold-tick"
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover", lambda home, uid: ClockInstallation(label)
    )
    monkeypatch.setattr(
        "slimemold.config.clock_service.subprocess.run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv,
            0 if argv[2].startswith("user/") else 113,
            "\tstate = not running\n\tlast exit code = 0\n" if argv[2].startswith("user/") else "",
            "",
        ),
    )

    code = main(["health", "--json", "--state-dir", str(tmp_path)])
    result = json.loads(capsys.readouterr().out)
    assert code == 0
    assert "supervisor" not in result
    assert result["warnings"] == []
    tick, nudge = result["jobs"]
    assert (
        tick["healthy"],
        tick["launchd_last_exit"],
        tick["failed_runs"],
        tick["last_error"],
    ) == (
        True,
        0,
        [],
        None,
    )
    assert nudge["healthy"] is True

    corrupt = tmp_path / STATE_FILENAME
    corrupt.write_text("{not valid json", encoding="utf-8")
    corrupt.chmod(0o600)
    code_corrupt = main(["health", "--json", "--state-dir", str(tmp_path)])
    result_corrupt = json.loads(capsys.readouterr().out)
    assert code_corrupt == 0
    assert "supervisor" not in result_corrupt
    assert result_corrupt["warnings"] == []


def test_legacy_document_ignores_passed_supervisor_state_and_warning() -> None:
    entries = [*run("run_t", NOW - 300), *run("run_n", NOW - 290, job="clock-nudge")]
    sup = SupervisorState(
        schema_version=SUPERVISOR_SCHEMA,
        pid=0,
        started_at=NOW - 100,
        updated_at=NOW - 5,
        active=(),
        jobs={
            "tick": JobSnapshot(
                running=False,
                last_started_at=NOW - 50,
                last_finished_at=NOW - 40,
                last_exit=1,
                last_status="failed",
            )
        },
        startup_error=StartupError(at=NOW - 5, message="broken"),
    )
    doc = document(
        Observations(
            [Record(0, e) for e in entries],
            Launchd(0, supervised=False),
            supervisor=sup,
            supervisor_warning="supervisor state unavailable: corrupt",
        ),
        NOW,
        BUILD,
    )
    assert "supervisor" not in doc
    assert doc["warnings"] == []
    jobs = doc["jobs"]
    assert isinstance(jobs, list)
    assert (jobs[0]["healthy"], jobs[0]["failed_runs"], jobs[0]["last_error"]) == (True, [], None)


@pytest.mark.parametrize(
    "start_decision",
    [None, StartDecision("paused", "pause marker present")],
)
def test_supervised_running_with_nonzero_exit_warns_even_when_paused(
    start_decision: StartDecision | None,
) -> None:
    entries = [*run("run_t", NOW - 300), *run("run_n", NOW - 290, job="clock-nudge")]
    doc = document(
        Observations(
            [Record(0, e) for e in entries],
            Launchd(1, "running", supervised=True),
            start_decision=start_decision,
        ),
        NOW,
        BUILD,
    )
    assert doc["warnings"] == ["supervisor LaunchAgent last exited 1 (state: running)"]


@pytest.mark.parametrize(
    "case",
    [
        (113, "", StartDecision("paused", "pause marker present"), []),
        (
            113,
            "",
            StartDecision("allowed", "pause marker absent"),
            ["supervisor LaunchAgent is not loaded"],
        ),
        (
            113,
            "",
            StartDecision("unavailable", "cannot trust pause marker directory"),
            ["supervisor LaunchAgent is not loaded"],
        ),
        (
            0,
            "\tstate = not running\n\tlast exit code = 0\n",
            StartDecision("paused", "pause marker present"),
            [],
        ),
        (
            0,
            "\tstate = not running\n\tlast exit code = 0\n",
            StartDecision("allowed", "pause marker absent"),
            ["supervisor LaunchAgent is not running (state: not running, last exit: 0)"],
        ),
        (
            0,
            "\tstate = not running\n\tlast exit code = 1\n",
            StartDecision("paused", "pause marker present"),
            ["supervisor LaunchAgent is not running (state: not running, last exit: 1)"],
        ),
        (
            -15,
            "",
            StartDecision("paused", "pause marker present"),
            [
                (
                    f"launchd evidence unavailable: user/{os.getuid()}: launchctl exited -15; "
                    f"gui/{os.getuid()}: launchctl exited -15 for org.example.slimemold-clock"
                )
            ],
        ),
    ],
)
def test_supervised_launchd_pause_marker_behavior(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[int, str, StartDecision, list[str]],
) -> None:
    returncode, stdout, decision, expected_warnings = case
    record_service_runs(tmp_path / NAME)
    label = "org.example.slimemold-clock"
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover",
        lambda home, uid: ClockInstallation(label, supervised=True),
    )

    def fake_launchctl(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if returncode == 0 and argv[2].startswith("gui/"):
            return subprocess.CompletedProcess(argv, 113, "", "")
        return subprocess.CompletedProcess(argv, returncode, stdout, "")

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", fake_launchctl)
    monkeypatch.setattr(
        "slimemold.config.service_policy.installed_start_decision",
        lambda: decision,
    )
    code = main(["health", "--json", "--state-dir", str(tmp_path)])
    result = json.loads(capsys.readouterr().out)
    assert code == 0
    assert result["warnings"] == expected_warnings
    assert result["restart_misses"] == []
    assert "supervisor" in result


def test_supervised_start_failed_and_clock_nudge_failures() -> None:
    entries = [*run("run_t_ok", NOW - 300), *run("run_n_ok", NOW - 290, job="clock-nudge")]
    sup = SupervisorState(
        schema_version=SUPERVISOR_SCHEMA,
        pid=1234,
        started_at=NOW - 1000,
        updated_at=NOW - 5,
        active=(),
        jobs={
            "tick": JobSnapshot(
                running=False,
                last_started_at=NOW - 100,
                last_finished_at=NOW - 99,
                last_exit=None,
                last_status="start_failed",
            ),
            "nudge": JobSnapshot(
                running=False,
                last_started_at=NOW - 80,
                last_finished_at=NOW - 78,
                last_exit=1,
                last_status="failed",
            ),
        },
    )
    doc = document(
        Observations(
            [Record(0, e) for e in entries],
            Launchd(None, "running", supervised=True),
            supervisor=sup,
        ),
        NOW,
        BUILD,
    )
    jobs = doc["jobs"]
    assert isinstance(jobs, list)
    tick, nudge = jobs
    assert tick["healthy"] is False
    assert tick["reason"] == "supervisor reports start_failed"
    assert tick["failed_runs"] == []
    assert tick["last_error"] == {"at": NOW - 99, "message": "supervisor reports start_failed"}

    assert nudge["healthy"] is False
    assert nudge["reason"] == "supervisor reports exit 1"
    assert nudge["failed_runs"] == [{"started_at": NOW - 80, "exit": 1}]
    assert nudge["last_error"] == {"at": NOW - 78, "message": "supervisor reports exit 1"}


def test_health_with_explicit_label_surfaces_discovery_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    record_service_runs(tmp_path / NAME)

    def broken(label: str, home: Path, uid: int) -> ClockInstallation | None:
        raise ValueError(f"cannot read clock LaunchAgent {label}.plist: damaged")

    def fail_if_called(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"launchctl should not run: {argv}")

    monkeypatch.setattr("slimemold.config.clock_install.discover_label", broken)
    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", fail_if_called)

    code = main(
        [
            "health",
            "--json",
            "--state-dir",
            str(tmp_path),
            "--launchd-label",
            "org.example.slimemold-clock",
        ]
    )
    result = json.loads(capsys.readouterr().out)
    assert code == 0
    assert result["warnings"] == [
        (
            "launchd evidence unavailable: cannot read clock LaunchAgent"
            " org.example.slimemold-clock.plist: damaged"
        )
    ]
    assert "supervisor" not in result
    assert result["jobs"][0]["launchd_last_exit"] is None


def test_supervised_recent_failures_survive_later_success_and_dedup_by_finished_at() -> None:
    # A prior unrecorded timeout stays in failed_runs even after a newer run succeeded,
    # while a SQLite-recorded failure whose started_at drifted > 5s from supervisor spawn
    # is deduplicated by finished_at + matching exit code.
    entries = [
        *run("run_t_fail_slow_start", NOW - 380, 1, error="bellhop slow startup"),
        *run("run_t_ok", NOW - 60),
        *run("run_n_ok", NOW - 50, job="clock-nudge"),
    ]
    sup = SupervisorState(
        schema_version=SUPERVISOR_SCHEMA,
        pid=1234,
        started_at=NOW - 1000,
        updated_at=NOW - 40,
        active=(),
        jobs={
            "tick": JobSnapshot(
                running=False,
                last_started_at=NOW - 60,
                last_finished_at=NOW - 58,
                last_exit=0,
                last_status="ok",
            ),
            "nudge": JobSnapshot(
                running=False,
                last_started_at=NOW - 50,
                last_finished_at=NOW - 48,
                last_exit=0,
                last_status="ok",
            ),
        },
        recent_failures=(
            # Unrecorded failure before SQLite opened, older than latest success:
            JobFailure(
                job="tick",
                started_at=NOW - 700,
                finished_at=NOW - 690,
                exit=-15,
                status="timeout",
            ),
            # Same failure as run_t_fail_slow_start (started 10s earlier in supervisor,
            # finished at NOW - 378 matching SQLite finished_at = NOW - 378):
            JobFailure(
                job="tick",
                started_at=NOW - 390,
                finished_at=NOW - 378,
                exit=1,
                status="failed",
            ),
            # Unrecorded nudge failure:
            JobFailure(
                job="nudge",
                started_at=NOW - 500,
                finished_at=NOW - 498,
                exit=1,
                status="start_failed",
            ),
        ),
    )
    doc = document(
        Observations(
            [Record(0, e) for e in entries],
            Launchd(None, "running", supervised=True),
            supervisor=sup,
        ),
        NOW,
        BUILD,
    )
    jobs = doc["jobs"]
    assert isinstance(jobs, list)
    tick, nudge = jobs
    assert tick["healthy"] is True
    assert tick["failed_runs"] == [
        {"started_at": NOW - 700, "exit": -15},
        {"started_at": NOW - 380, "exit": 1},
    ]
    assert tick["last_error"] == {"at": NOW - 378, "message": "bellhop slow startup"}
    assert nudge["healthy"] is True
    assert nudge["failed_runs"] == [{"started_at": NOW - 500, "exit": 1}]
    assert nudge["last_error"] == {
        "at": NOW - 498,
        "message": "supervisor reports start_failed (exit 1)",
    }


def test_supervised_health_propagates_configured_tick_interval_secs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    # Last success was 900s ago: stale under default 300s (2*300=600), healthy under 600s (2*600=1200).
    entries = [
        *stored("run_t", "clock-tick", now - 900, now - 898, 0),
        *stored("run_n", "clock-nudge", now - 890, now - 888, 0),
    ]
    save(tmp_path / NAME, entries)
    cfg_path = tmp_path / "clock-service.toml"
    cfg_path.write_text("[jobs.tick]\ninterval_secs = 600\n", encoding="utf-8")
    cfg_path.chmod(0o600)
    loaded = clock_service.read_clock_service_config(cfg_path, tmp_path, require_protected=False)

    label = "org.example.slimemold-clock"
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover",
        lambda home, uid: ClockInstallation(label, supervised=True, service_config=cfg_path),
    )
    monkeypatch.setattr(
        clock_service,
        "read_clock_service_config",
        lambda path, home, **kwargs: loaded,
    )
    monkeypatch.setattr(
        "slimemold.config.clock_service.subprocess.run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv,
            0 if argv[2].startswith("user/") else 113,
            "\tstate = running\n\tlast exit code = (never exited)\n"
            if argv[2].startswith("user/")
            else "",
            "",
        ),
    )
    code = main(["health", "--json", "--state-dir", str(tmp_path)])
    result = json.loads(capsys.readouterr().out)
    assert code == 0
    tick, nudge = result["jobs"]
    assert (tick["expected_interval_secs"], tick["healthy"]) == (600, True)
    assert (nudge["expected_interval_secs"], nudge["healthy"]) == (600, True)


@pytest.mark.parametrize("status", ["timeout", "drain_killed"])
def test_supervised_timeout_or_drain_killed_with_zero_exit_marks_unhealthy(status: str) -> None:
    entries = [
        *run("run_t", NOW - 30, exit=0),
        *run("run_n", NOW - 25, job="clock-nudge", exit=0),
    ]
    sup = SupervisorState(
        schema_version=SUPERVISOR_SCHEMA,
        pid=43210,
        started_at=NOW - 1000,
        updated_at=NOW - 5,
        active=(),
        jobs={
            "tick": JobSnapshot(
                running=False,
                last_started_at=NOW - 30,
                last_finished_at=NOW - 10,
                last_exit=0,
                last_status=status,
            ),
            "nudge": JobSnapshot(
                running=False,
                last_started_at=NOW - 25,
                last_finished_at=NOW - 24,
                last_exit=0,
                last_status="ok",
            ),
        },
        recent_failures=(
            JobFailure(
                job="tick",
                started_at=NOW - 30,
                finished_at=NOW - 10,
                exit=1,
                status=status,
            ),
        ),
    )
    doc = document(
        Observations(
            [Record(0, e) for e in entries],
            Launchd(None, "running", supervised=True),
            supervisor=sup,
        ),
        NOW,
        BUILD,
    )
    jobs = doc["jobs"]
    assert isinstance(jobs, list)
    tick = jobs[0]
    assert tick["healthy"] is False
    assert tick["last_error"] == {
        "at": NOW - 10,
        "message": f"supervisor reports {status} (exit 1)",
    }
    assert tick["failed_runs"] == [{"started_at": NOW - 30, "exit": 1}]


def test_supervised_config_error_surfaces_in_health_warnings_and_supervisor_doc() -> None:
    entries = [*run("run_t", NOW - 60), *run("run_n", NOW - 55, job="clock-nudge")]
    sup = SupervisorState(
        schema_version=SUPERVISOR_SCHEMA,
        pid=43210,
        started_at=NOW - 600,
        updated_at=NOW - 5,
        active=(),
        jobs={},
        config_error=StartupError(
            at=NOW - 5, message="/etc/slimemold/clock-service.toml: invalid TOML"
        ),
    )
    doc = document(
        Observations(
            [Record(0, e) for e in entries],
            Launchd(None, "running", supervised=True),
            supervisor=sup,
        ),
        NOW,
        BUILD,
    )
    assert doc["warnings"] == [
        "supervisor config reload failed: /etc/slimemold/clock-service.toml: invalid TOML"
    ]
    sup_doc = doc["supervisor"]
    assert isinstance(sup_doc, dict)
    assert sup_doc["config_error"] == {
        "at": NOW - 5,
        "message": "/etc/slimemold/clock-service.toml: invalid TOML",
    }
    jobs = doc["jobs"]
    assert isinstance(jobs, list)
    assert all(j["healthy"] is True for j in jobs)


def test_health_fails_on_multiple_clock_agents_without_guessing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    record_service_runs(tmp_path / NAME)

    def raise_multiple(_home: Path, _uid: int) -> ClockInstallation | None:
        raise MultipleClockAgentsError(
            "multiple installed clock LaunchAgents match: "
            "org.example.slimemold-clock.plist, org.example.slimemold-tick.plist"
        )

    def fail_if_called(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"launchctl should not run: {argv}")

    monkeypatch.setattr("slimemold.config.clock_install.discover", raise_multiple)
    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", fail_if_called)

    code = main(["health", "--json", "--state-dir", str(tmp_path)])
    result = json.loads(capsys.readouterr().out)
    assert code == 1
    assert any(
        "multiple installed clock LaunchAgents match" in warning for warning in result["warnings"]
    )
    tick, nudge = result["jobs"]
    assert tick["healthy"] is False
    assert "multiple installed clock LaunchAgents match" in tick["reason"]
    assert nudge["healthy"] is True


def test_supervised_conflict_error_and_held_lanes_surface_in_health() -> None:
    entries = [*run("run_t", NOW - 60), *run("run_n", NOW - 55, job="clock-nudge")]
    sup = SupervisorState(
        schema_version=SUPERVISOR_SCHEMA,
        pid=43210,
        started_at=NOW - 600,
        updated_at=NOW - 5,
        active=(),
        jobs={},
        conflict_error=StartupError(
            at=NOW - 5,
            message="conflicting LaunchAgents are loaded: org.example.slimemold-tick",
        ),
        held_lanes=("poll",),
    )
    doc = document(
        Observations(
            [Record(0, e) for e in entries],
            Launchd(None, "running", supervised=True),
            supervisor=sup,
        ),
        NOW,
        BUILD,
    )
    warnings = doc["warnings"]
    assert isinstance(warnings, list)
    assert (
        "supervisor conflict: conflicting LaunchAgents are loaded: org.example.slimemold-tick"
        in warnings
    )
    assert "supervisor lanes waiting for existing lock holder: poll" in warnings
    sup_doc = doc["supervisor"]
    assert isinstance(sup_doc, dict)
    assert sup_doc["conflict_error"] == {
        "at": NOW - 5,
        "message": "conflicting LaunchAgents are loaded: org.example.slimemold-tick",
    }
    assert sup_doc["held_lanes"] == ["poll"]
    jobs = doc["jobs"]
    assert isinstance(jobs, list)
    tick, nudge = jobs
    assert tick["healthy"] is False
    assert "supervisor conflict:" in tick["reason"]
    assert nudge["healthy"] is True


def test_health_reports_managed_start_warnings_and_clears_resolved_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = int(time.time())
    sock_path = str(tmp_path / "claude-stuck.tmux")
    record_service_runs(tmp_path / NAME)
    starts = start_record.starts_dir(tmp_path)
    starts.mkdir(mode=0o700, parents=True)
    bad = starts / "bad.json"
    bad.write_text("{corrupt", encoding="utf-8")
    bad.chmod(0o600)
    stuck = starts / "stuck.json"
    start_record.save(
        tmp_path,
        StartRecord(
            agent="stuck",
            attempt_id="att-stuck",
            state="opening",
            source="clock",
            harness="claude",
            created_at=now - 300,
            deadline=now - 60,
            updated_at=now - 300,
            socket=sock_path,
            tmux_server=Generation(200, now - 300),
        ),
    )
    start_record.save(
        tmp_path,
        StartRecord(
            agent="restarted",
            attempt_id="att-live",
            state="live",
            source="manual",
            harness="claude",
            created_at=now - 5,
            deadline=now + 115,
            updated_at=now - 5,
            session_id="sess-live",
        ),
    )
    start_record.save(
        tmp_path,
        StartRecord(
            agent="relapsed",
            attempt_id="att-old",
            state="live",
            source="manual",
            harness="claude",
            created_at=now - 40,
            deadline=now + 80,
            updated_at=now - 40,
            session_id="sess-old",
        ),
    )
    start_record.save(
        tmp_path,
        StartRecord(
            agent="same_second",
            attempt_id="att-same",
            state="live",
            source="manual",
            harness="claude",
            created_at=now - 20,
            deadline=now + 100,
            updated_at=now - 20,
            session_id="sess-same",
        ),
    )
    save(
        tmp_path / NAME,
        [
            Entry(
                now - 20,
                "tick-1",
                None,
                "event",
                {
                    "event": "managed-start",
                    "at": now - 20,
                    "agent": "same_second",
                    "status": "deferred",
                    "reason": "binding_unclear",
                    "message": "same second as live record",
                    "path": str(starts / "same_second.json"),
                },
            ),
            Entry(
                now - 20,
                "tick-1",
                None,
                "event",
                {
                    "event": "managed-start",
                    "at": now - 20,
                    "agent": "restarted",
                    "status": "deferred",
                    "reason": "binding_unclear",
                    "message": "cleared by live record",
                    "path": str(starts / "restarted.json"),
                },
            ),
            Entry(
                now - 20,
                "tick-1",
                None,
                "event",
                {
                    "event": "managed-start",
                    "at": now - 20,
                    "agent": "relapsed",
                    "status": "deferred",
                    "reason": "binding_unclear",
                    "message": "newer than live record",
                    "path": str(starts / "relapsed.json"),
                },
            ),
            Entry(
                now - 30,
                "tick-1",
                None,
                "event",
                {
                    "event": "managed-start",
                    "at": now - 30,
                    "agent": "unstopped",
                    "status": "deferred",
                    "reason": "terminal_stop_unverified",
                    "message": "tmux did not exit",
                    "path": str(starts / "unstopped.json"),
                },
            ),
            Entry(
                now - 25,
                "tick-1",
                None,
                "event",
                {
                    "event": "managed-start",
                    "at": now - 25,
                    "agent": "unclear",
                    "status": "deferred",
                    "reason": "binding_unclear",
                    "message": "ambiguous binding",
                    "path": str(starts / "unclear.json"),
                },
            ),
            Entry(
                now - 20,
                "tick-1",
                None,
                "event",
                {
                    "event": "managed-start",
                    "at": now - 20,
                    "agent": "fixed",
                    "status": "deferred",
                    "reason": "binding_unclear",
                    "message": "old issue",
                },
            ),
            Entry(
                now - 10,
                "tick-2",
                None,
                "event",
                {
                    "event": "managed-start",
                    "at": now - 10,
                    "agent": "fixed",
                    "status": "settled",
                },
            ),
        ],
    )

    code, result = health(tmp_path, capsys)
    assert code == 0
    warnings = result["warnings"]
    assert isinstance(warnings, list)
    assert any(str(bad) in w and "unreadable" in w for w in warnings)
    assert any(str(stuck) in w and "tmux_server=200:" in w and sock_path in w for w in warnings)
    assert any("terminal_stop_unverified" in w and "unstopped.json" in w for w in warnings)
    assert any("binding_unclear" in w and "unclear.json" in w for w in warnings)
    assert any("binding_unclear" in w and "relapsed.json" in w for w in warnings)
    assert any("binding_unclear" in w and "same_second.json" in w for w in warnings)
    assert all("restarted.json" not in w for w in warnings)
    assert all("fixed.json" not in w for w in warnings)


def test_health_warns_when_starts_dir_is_symlink(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record_service_runs(tmp_path / NAME)
    other = tmp_path / "other"
    other.mkdir()
    (tmp_path / "starts").symlink_to(other, target_is_directory=True)
    code, result = health(tmp_path, capsys)
    assert code == 0
    warnings = result["warnings"]
    assert isinstance(warnings, list)
    assert any("managed start directory is a symlink" in w for w in warnings)


def test_health_warns_on_requests_dir_symlink_unreadable_and_stuck(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = int(time.time())
    record_service_runs(tmp_path / NAME)
    start_record.starts_dir(tmp_path).mkdir(mode=0o700, parents=True)
    req_dir = start_record.requests_dir(tmp_path)
    req_dir.mkdir(mode=0o700)
    bad = req_dir / "bad.json"
    bad.write_text('{"state": []}', encoding="utf-8")
    bad.chmod(0o600)
    start_record.save_request(
        tmp_path,
        StartRecord(
            agent="stuck",
            attempt_id="req-stuck",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now - 800,
            deadline=now - 50,
            updated_at=now - 800,
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    code, result = health(tmp_path, capsys)
    assert code == 0
    warnings = result["warnings"]
    assert isinstance(warnings, list)
    assert any("managed start request unreadable" in w and "bad.json" in w for w in warnings)
    assert any(
        "managed start request stuck past deadline" in w and "stuck.json" in w for w in warnings
    )

    # Symlinked .requests dir warns without raising.
    for p in list(req_dir.iterdir()):
        p.unlink()
    req_dir.rmdir()
    other = tmp_path / "other"
    other.mkdir()
    req_dir.symlink_to(other, target_is_directory=True)
    code2, result2 = health(tmp_path, capsys)
    assert code2 == 0
    warnings2 = result2["warnings"]
    assert isinstance(warnings2, list)
    assert any("managed start requests directory is a symlink" in w for w in warnings2)
