import json
import subprocess
import time
from contextlib import closing
from pathlib import Path

import pytest

from slimemold import __version__
from slimemold.cli import main
from slimemold.health import Launchd, document, launchd_exit
from slimemold.store import NAME, Entry, Record, connect, recording

NOW = 1_800_000_000
NO_LAUNCHD = Launchd(None)


def run(
    name: str,
    start: int,
    exit: int | None = 0,
    *,
    job: str = "clock-tick",
    error: str | None = None,
) -> list[Record]:
    entries = [Entry(start, name, None, "run-start", {"job": job, "service": True})]
    if error is not None:
        entries.append(Entry(start + 1, name, None, "event", {"event": "tick", "error": error}))
    if exit is not None:
        entries.append(Entry(start + 2, name, None, "run-finish", {"exit": exit}))
    return [Record(0, entry) for entry in entries]


def job(
    records: list[Record], launchd: Launchd = NO_LAUNCHD, name: str = "clock-tick"
) -> dict[str, object]:
    report = document(records, NOW, "1.2.3", launchd, [])
    jobs = report["jobs"]
    assert isinstance(jobs, list)
    return next(j for j in jobs if j["name"] == name)


def test_regular_successful_runs_are_healthy() -> None:
    records = [r for n in range(12, 0, -1) for r in run(f"run_{n}", NOW - n * 300)]
    assert job(records, Launchd(0)) == {
        "name": "clock-tick",
        "expected_interval_secs": 300,
        "last_run_at": NOW - 300,
        "last_success_at": NOW - 298,
        "last_error": None,
        "launchd_last_exit": 0,
        "failed_runs": [],
        "missed_slots": [],
        "healthy": True,
        "reason": None,
    }


def test_a_later_success_keeps_the_earlier_failure_visible() -> None:
    records = [
        *run("run_a", NOW - 900, 1, error="bellhop did not answer"),
        *run("run_b", NOW - 600),
        *run("run_c", NOW - 300),
    ]
    report = job(records)
    assert report["healthy"] is True
    assert report["failed_runs"] == [{"started_at": NOW - 900, "exit": 1}]
    assert report["last_error"] == {"at": NOW - 898, "message": "bellhop did not answer"}


def test_a_failure_without_a_reported_error_names_its_exit_status() -> None:
    assert job([*run("run_a", NOW - 300, 3)])["last_error"] == {
        "at": NOW - 298,
        "message": "exit 3",
    }


def test_gaps_between_starts_are_missed_slots_once_the_next_one_was_due() -> None:
    records = [*run("run_a", NOW - 1500), *run("run_b", NOW - 300)]
    assert job(records)["missed_slots"] == [NOW - 1200, NOW - 900, NOW - 600]
    late = job([*run("run_a", NOW - 700)])
    assert late["missed_slots"] == [NOW - 400]
    assert (late["healthy"], late["reason"]) == (False, "no successful run for 698 seconds")
    assert job([*run("run_a", NOW - 599)])["missed_slots"] == []


def test_an_unfinished_run_is_a_warning_and_never_a_failed_run() -> None:
    records = [*run("run_a", NOW - 4000, None), *run("run_b", NOW - 300)]
    report = document(records, NOW, "1.2.3", NO_LAUNCHD, ["earlier note"])
    assert report["warnings"] == [
        "earlier note",
        f"clock-tick: run started at {NOW - 4000}: no finish observed",
    ]
    assert job(records)["failed_runs"] == []
    running = document([*run("run_a", NOW - 100, None)], NOW, "1.2.3", NO_LAUNCHD, [])
    assert running["warnings"] == []


def test_runs_started_by_hand_are_not_the_scheduled_job() -> None:
    by_hand = {"job": "clock-tick", "service": False}
    report = job(
        [
            Record(0, Entry(NOW - 300, "run_a", None, "run-start", by_hand)),
            Record(0, Entry(NOW - 298, "run_a", None, "run-finish", {"exit": 0})),
        ]
    )
    assert (report["last_run_at"], report["healthy"], report["reason"]) == (
        None,
        False,
        "no run recorded in the last 24 hours",
    )


def test_only_failures_are_unhealthy_without_any_success() -> None:
    report = job([*run("run_a", NOW - 300, 1)])
    assert (report["healthy"], report["reason"]) == (
        False,
        "no successful run in the last 24 hours",
    )


def test_a_failed_launchd_exit_makes_the_tick_unhealthy_and_only_the_tick() -> None:
    records = [*run("run_a", NOW - 300), *run("run_n", NOW - 290, job="clock-nudge")]
    tick = job(records, Launchd(78))
    assert (tick["launchd_last_exit"], tick["healthy"], tick["reason"]) == (
        78,
        False,
        "launchd reports exit 78",
    )
    nudge = job(records, Launchd(78), "clock-nudge")
    assert (nudge["launchd_last_exit"], nudge["healthy"]) == (None, True)


def test_launchd_evidence_is_withheld_while_the_latest_tick_is_running() -> None:
    records = [*run("run_a", NOW - 300), *run("run_b", NOW - 20, None)]
    report = document(records, NOW, "1.2.3", Launchd(1), [])
    assert job(records, Launchd(1))["launchd_last_exit"] is None
    assert report["warnings"] == [
        "launchd evidence withheld: the latest clock-tick run has not finished"
    ]


@pytest.mark.parametrize(
    ("code", "output", "expected"),
    [
        (0, "\tstate = not running\n\tlast exit code = 78\n", Launchd(78)),
        (
            0,
            "\tstate = running\n",
            Launchd(None, "launchd evidence unavailable: no last exit code for sample"),
        ),
        (113, "", Launchd(None, "launchd evidence unavailable: no last exit code for sample")),
    ],
)
def test_launchd_last_exit_is_read_or_reported_unavailable(
    monkeypatch: pytest.MonkeyPatch, code: int, output: str, expected: Launchd
) -> None:
    def fake(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv == ["/bin/launchctl", "print", "gui/501/sample"]
        return subprocess.CompletedProcess(argv, code, output, "")

    monkeypatch.setattr("slimemold.health.subprocess.run", fake)
    assert launchd_exit("sample", 501) == expected


def test_no_launchd_label_is_reported_not_guessed() -> None:
    assert launchd_exit(None, 501) == Launchd(
        None, "launchd evidence unavailable: no --launchd-label given"
    )


def record_service_runs(path: Path) -> None:
    for name in ("clock-tick", "clock-nudge"):
        start = {"job": name, "version": __version__, "service": True, "pid": 1}
        with recording(path, start, f"run_{name}", time.time, lambda run: None):
            pass


def health(state: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, object]]:
    code = main(["health", "--json", "--state-dir", str(state)])
    report = json.loads(capsys.readouterr().out)
    assert isinstance(report, dict)
    return code, report


def test_cli_reports_recent_service_runs_as_healthy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record_service_runs(tmp_path / NAME)
    before = (tmp_path / NAME).read_bytes()
    code, report = health(tmp_path, capsys)
    assert code == 0
    assert (report["schema_version"], report["version"], report["status"]) == (1, __version__, "ok")
    assert report["warnings"] == ["launchd evidence unavailable: no --launchd-label given"]
    jobs = report["jobs"]
    assert isinstance(jobs, list)
    assert [(j["name"], j["healthy"]) for j in jobs] == [
        ("clock-tick", True),
        ("clock-nudge", True),
    ]
    assert (tmp_path / NAME).read_bytes() == before


def test_cli_without_history_is_a_valid_unhealthy_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, report = health(tmp_path / "state", capsys)
    jobs = report["jobs"]
    assert isinstance(jobs, list)
    assert (code, report["status"]) == (1, "ok")
    assert report["warnings"] == [
        "no run history yet",
        "launchd evidence unavailable: no --launchd-label given",
    ]
    assert [j["reason"] for j in jobs] == ["no run recorded in the last 24 hours"] * 2
    assert not (tmp_path / "state").exists()


def test_cli_with_an_unreadable_store_exits_2_with_an_error_document(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / NAME).write_text("not a database")
    code, report = health(tmp_path, capsys)
    assert code == 2
    assert {k: report[k] for k in ("schema_version", "status", "warnings")} == {
        "schema_version": 1,
        "status": "error",
        "warnings": [],
    }
    error = report["error"]
    assert isinstance(error, dict)
    assert error["code"] == "store_unreadable" and "DatabaseError" in error["message"]
    assert "jobs" not in report


def test_cli_names_unreadable_history_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record_service_runs(tmp_path / NAME)
    insert = "INSERT INTO events (at, run_id, trigger_id, kind, body) VALUES (?, ?, ?, ?, ?)"
    with closing(connect(tmp_path / NAME)) as connection:
        connection.execute(insert, (int(time.time()), "run_x", None, "event", "{not json"))
    code, report = health(tmp_path, capsys)
    warnings = report["warnings"]
    assert isinstance(warnings, list)
    assert (code, warnings[0]) == (0, "history row 5: body is not JSON")
