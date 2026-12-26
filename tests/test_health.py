import json
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Literal

import pytest

from slimemold._build import Build
from slimemold.cli import BUILD as INSTALLED
from slimemold.cli import main
from slimemold.clock_install import ClockInstallation
from slimemold.health import DAY, JOBS, Launchd, Observations, document, launchd_state
from slimemold.journal import Intent, Journal
from slimemold.schedule import WINDOW, Cron, Job, Slot, recovery_deadline
from slimemold.service_policy import StartDecision
from slimemold.store import NAME, Entry, Record, append, connect, window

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
    return next(j for j in jobs if j["name"] == name)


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


def test_a_stopped_state_file_appears_in_health_warnings_until_a_clean_run_follows() -> None:
    damaged = Entry(
        NOW - 295,
        "run_poll_1",
        None,
        "event",
        {
            "event": "state-file-damaged",
            "at": NOW - 295,
            "file": "parked.json",
            "rule": "stop",
            "reason": "invalid JSON",
            "fingerprint": "0123456789abcdef",
        },
    )
    poll_stopped = [
        Entry(NOW - 300, "run_poll_1", None, "run-start", {"job": "clock-poll", "service": True}),
        damaged,
        Entry(NOW - 290, "run_poll_1", None, "run-finish", {"exit": 0}),
    ]
    base = [*run("run_a", NOW - 300), *run("run_n", NOW - 290, job="clock-nudge")]
    assert report([*base, *poll_stopped], Launchd(0))["warnings"] == [
        "parked.json is damaged (invalid JSON); its round stopped"
    ]
    poll_clean = [
        Entry(NOW - 60, "run_poll_2", None, "run-start", {"job": "clock-poll", "service": True}),
        Entry(NOW - 50, "run_poll_2", None, "run-finish", {"exit": 0}),
    ]
    assert report([*base, *poll_stopped, *poll_clean], Launchd(0))["warnings"] == []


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
    monkeypatch: pytest.MonkeyPatch, code: int, output: str, expected: Launchd
) -> None:
    def fake(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv == ["/bin/launchctl", "print", "gui/501/sample"]
        return subprocess.CompletedProcess(argv, code, output, "")

    monkeypatch.setattr("slimemold.health.subprocess.run", fake)
    assert launchd_state("sample", 501) == expected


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
        "slimemold.clock_install.discover", lambda home, uid: ClockInstallation(label)
    )

    def launchctl(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv[:2] == ["/bin/launchctl", "print"] and argv[2].endswith(f"/{label}")
        return subprocess.CompletedProcess(argv, 0, "state = not running\nlast exit code = 0\n", "")

    monkeypatch.setattr("slimemold.health.subprocess.run", launchctl)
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
    monkeypatch.setattr("slimemold.cli.time.time", lambda: NOW + elapsed)
    monkeypatch.setattr(
        "slimemold.cli.service_policy.installed_start_decision",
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
    monkeypatch.setattr("slimemold.cli.time.time", lambda: NOW + 36 * 60)
    monkeypatch.setattr(
        "slimemold.cli.service_policy.installed_start_decision",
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
    monkeypatch.setattr("slimemold.cli.time.time", lambda: now)
    monkeypatch.setattr(
        "slimemold.cli.service_policy.installed_start_decision",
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
    monkeypatch.setattr("slimemold.cli.time.time", lambda: now)
    monkeypatch.setattr(
        "slimemold.cli.service_policy.installed_start_decision",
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
    monkeypatch.setattr("slimemold.cli.time.time", lambda: now)
    monkeypatch.setattr(
        "slimemold.cli.service_policy.installed_start_decision",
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
    monkeypatch.setattr("slimemold.cli.time.time", lambda: now)
    monkeypatch.setattr(
        "slimemold.cli.service_policy.installed_start_decision",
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
