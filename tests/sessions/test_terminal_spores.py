import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from fixtures.dispatch_fixture import Worker, finish_worker
from fixtures.pty_driver import Driver, terminal_on
from sessions.test_terminal import (
    ALDER,
    ALDER_LIVE,
    BEGAN,
    OTHER,
    RUNNING,
    Answers,
    envelope,
    fleet,
)
from slimemold.cli import main
from slimemold.fleet_cycle import cycle
from slimemold.runtime.leftover_sessions import FileVersion, copy_snapshot_file
from slimemold.runtime.self_exit import Process
from slimemold.sessions import terminal
from slimemold.spores import attempt_origin, attempt_snapshot
from slimemold.spores.attempt_exit import verify_exit
from slimemold.spores.attempt_snapshot import Snapshot, read_snapshot
from slimemold.spores.dispatch import NAME, Request, begin_attempt, record_request


def setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str = "codex"
) -> tuple[Path, Worker, Answers]:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE, agents=(ALDER,))
    worker = Worker(
        tmp_path / "state/slimemold/clock", harness, monkeypatch, first_process=(500, BEGAN)
    )
    run = Answers(envelope(worker.report), main="%1 90 $4 alder\n")
    monkeypatch.setattr(terminal, "command", run)
    monkeypatch.setattr(terminal, "processes", lambda: RUNNING | worker.table)
    return config, worker, run


def ready(worker: Worker) -> None:
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"


ORIGIN_PID = 500


def origin_fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE, agents=(ALDER,))
    return config, tmp_path / "state/slimemold/clock"


def origin_dispatch(directory: Path, task: str = "work") -> str:
    receipt = record_request(directory, Request("project", task, "lead", "profile", "Fixture"))
    return begin_attempt(directory, receipt).id


def add_origin(
    directory: Path,
    attempt: str,
    sid: str,
    *,
    pid: int | None = ORIGIN_PID,
    broken: str | None = None,
) -> None:
    began = int(BEGAN.timestamp())
    live = broken != "pending"
    session = sid if live and broken != "failure" else None
    failure = "no verified original native session by deadline" if broken == "failure" else None
    with closing(sqlite3.connect(directory / NAME)) as db, db:
        db.execute(attempt_origin.SCHEMA)
        db.execute(
            "INSERT INTO attempt_origin_starts VALUES (?,?,?,?,?,?,?,?,?)",
            (
                attempt,
                "left-worker" if broken == "identity" else f"spore-{attempt}",
                "antigravity",
                attempt,
                began + 60,
                pid if live else None,
                began if live else None,
                session,
                failure,
            ),
        )


def origin_report(sid: str, *, began: datetime = BEGAN) -> dict[str, object]:
    return {
        "protocol": 1,
        "agent": "antigravity",
        "remoteHost": None,
        "running": True,
        "session": {"id": sid},
        "process": {"pid": ORIGIN_PID, "host": "fixture-host", "startedAt": began.isoformat()},
    }


def origin_run(
    monkeypatch: pytest.MonkeyPatch, report: dict[str, object]
) -> tuple[Answers, dict[int, Process]]:
    table = RUNNING | {ORIGIN_PID: Process(1, BEGAN, "agy")}
    run = Answers(envelope(report), main="%1 90 $4 alder\n")
    monkeypatch.setattr(terminal, "command", run)
    monkeypatch.setattr(terminal, "processes", lambda: dict(table))
    return run, table


def listing(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> tuple[list[dict[str, object]], list[str]]:
    assert main(["sessions", "--config", str(config), "--json"]) == 0
    printed = capsys.readouterr()
    document = json.loads(printed.out)
    assert printed.err == "" and document["schema_version"] == 1
    rows: list[dict[str, object]] = document["sessions"]
    problems: list[str] = document["problems"]
    assert (rows[0]["name"], rows[0]["managed"]) == ("alder", True)
    return rows[1:], problems


@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
def test_only_a_verified_spore_is_listed_by_task_in_json_and_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    harness: str,
) -> None:
    config, worker, _ = setup(tmp_path, monkeypatch, harness)
    assert worker.check().state == "waiting"
    ([pending], []) = listing(config, capsys)
    assert (pending["name"], pending.get("task")) == (worker.sid, None)
    assert worker.answer().state == "ready"
    before = {p.name: p.read_bytes() for p in worker.directory.iterdir() if p.is_file()}

    ([shown], []) = listing(config, capsys)
    assert (shown["name"], shown.get("task"), shown["session_id"], shown["managed"]) == (
        "project/work",
        "project/work",
        worker.sid,
        False,
    )
    assert main(["sessions", "--config", str(config)]) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines()[-1].split() == ["project/work", harness, "unknown", "spore"]
    assert printed.err == ""
    assert {p.name: p.read_bytes() for p in worker.directory.iterdir() if p.is_file()} == before


def test_a_finished_spore_keeps_its_label_while_its_reported_process_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, worker, _ = setup(tmp_path, monkeypatch)
    receipt = finish_worker(worker, monkeypatch)
    del worker.table[worker.native + 10]
    ([shown], []) = listing(config, capsys)
    assert (shown["name"], shown["session_id"]) == ("project/work", worker.sid)

    worker.table = {pid: worker.table[pid] for pid in (1, os.getpid())}
    assert verify_exit(worker.directory, receipt).exited
    assert listing(config, capsys) == ([], [])


@pytest.mark.parametrize("case", ["reuse", "sid", "harness", "terminal", "two-ids", "two-owners"])
def test_a_native_report_stays_separate_without_a_unique_exact_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    config, worker, run = setup(tmp_path, monkeypatch)
    ready(worker)
    report = worker.report
    reported = [report]
    seen_ids = [worker.sid]
    if case == "reuse":
        start = BEGAN + timedelta(seconds=1)
        worker.table[worker.native] = Process(worker.native - 1, start, "replacement")
        reported = [report | {"process": {"pid": worker.native, "startedAt": start.isoformat()}}]
    elif case == "sid":
        reported = [report | {"session": {"id": "another-session"}}]
        seen_ids = ["another-session"]
    elif case == "harness":
        reported = [report | {"agent": "pi"}]
    elif case == "terminal":
        reported = [
            report | {"process": {"pid": worker.native + 10, "startedAt": BEGAN.isoformat()}}
        ]
    elif case == "two-ids":
        reported.append(report | {"session": {"id": "another-session"}})
        seen_ids.append("another-session")
    else:
        reported.append(report | {"process": {"pid": 200, "startedAt": BEGAN.isoformat()}})
        seen_ids.append(worker.sid)
    run.states = envelope(*reported)
    samples = 0

    def sample() -> dict[int, Process]:
        nonlocal samples
        samples += 1
        return RUNNING | worker.table

    monkeypatch.setattr(terminal, "processes", sample)
    (rows, []) = listing(config, capsys)
    assert [(row["name"], row["session_id"], row.get("task")) for row in rows] == [
        (sid, sid, None) for sid in sorted(seen_ids)
    ]
    assert samples == 1


def test_two_attempts_claiming_the_same_native_session_do_not_relabel_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, worker, _ = setup(tmp_path, monkeypatch)
    ready(worker)
    other = Worker(worker.directory, "codex", monkeypatch, task="other", first_process=(600, BEGAN))
    other.move_handle_to(worker.sid)
    ready(other)

    ([shown], []) = listing(config, capsys)
    assert (shown["name"], shown.get("task")) == (worker.sid, None)


@pytest.mark.parametrize("event", ["exit", "reuse", "unreadable"])
def test_a_spore_pin_is_rechecked_after_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], event: str
) -> None:
    config, worker, run = setup(tmp_path, monkeypatch)
    ready(worker)
    seen_report = False

    def report_then_change(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        nonlocal seen_report
        result = run(argv)
        if argv[0] == "hooklinesinker":
            seen_report = True
            if event == "exit":
                del worker.table[worker.native]
            elif event == "reuse":
                worker.table[worker.native] = Process(
                    1, BEGAN + timedelta(seconds=1), "new process"
                )
        return result

    def sample() -> dict[int, Process]:
        if seen_report and event == "unreadable":
            raise OSError("process table unavailable")
        return RUNNING | worker.table

    monkeypatch.setattr(terminal, "command", report_then_change)
    monkeypatch.setattr(terminal, "processes", sample)
    ([shown], problems) = listing(config, capsys)
    assert (shown["name"], shown["session_id"], shown.get("task")) == (worker.sid, worker.sid, None)
    if event == "unreadable":
        assert problems == ["dispatch process verification unavailable: process table unavailable"]
    else:
        assert problems == []


def test_a_spore_that_exits_during_snapshot_copy_keeps_its_native_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, worker, _ = setup(tmp_path, monkeypatch)
    ready(worker)

    def read_then_exit(directory: Path, *, include_jobs: bool = False) -> Snapshot | None:
        assert include_jobs is True
        snapshot = read_snapshot(directory, include_jobs=include_jobs)
        del worker.table[worker.native]
        return snapshot

    monkeypatch.setattr(terminal, "read_snapshot", read_then_exit)
    ([shown], []) = listing(config, capsys)
    assert (shown["name"], shown["session_id"], shown.get("task")) == (worker.sid, worker.sid, None)


def test_a_managed_only_listing_does_not_copy_the_dispatch_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, worker, run = setup(tmp_path, monkeypatch)
    ready(worker)
    run.states = envelope()

    def unexpected(_: Path, *, include_jobs: bool = False) -> None:
        pytest.fail("a dispatch snapshot cannot identify any row in a managed-only listing")

    monkeypatch.setattr(terminal, "read_snapshot", unexpected)
    assert listing(config, capsys) == ([], [])


@pytest.mark.parametrize("phase", ["report", "copy", "recheck"])
@pytest.mark.parametrize("changes", [1, 2])
def test_listing_retries_a_changed_dispatch_snapshot_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    phase: str,
    changes: int,
) -> None:
    config, worker, run = setup(tmp_path, monkeypatch)
    ready(worker)
    seen_report = False
    reports = 0

    def write_request() -> None:
        if reports <= changes:
            record_request(
                worker.directory, Request("project", f"next-{reports}", "lead", "profile", "Brief")
            )

    def changed(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        nonlocal seen_report, reports
        if argv[0] == "hooklinesinker":
            reports += 1
            seen_report = True
            if phase == "report":
                write_request()
        return run(argv)

    def changed_copy(source: Path, target: Path, version: FileVersion) -> None:
        copy_snapshot_file(source, target, version)
        if phase == "copy":
            write_request()

    def changed_sample() -> dict[int, Process]:
        nonlocal seen_report
        if seen_report and phase == "recheck":
            seen_report = False
            write_request()
        return RUNNING | worker.table

    with monkeypatch.context() as during:
        during.setattr(attempt_snapshot, "copy_snapshot_file", changed_copy)
        during.setattr(terminal, "command", changed)
        during.setattr(terminal, "processes", changed_sample)
        ([shown], problems) = listing(config, capsys)
    assert reports == 2
    if changes == 1:
        assert (shown["name"], shown.get("task"), problems) == ("project/work", "project/work", [])
    else:
        assert (shown["name"], shown.get("task")) == (worker.sid, None)
        assert problems == ["dispatch session identities unavailable"]


def test_corrupt_dispatch_store_does_not_hide_the_native_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, worker, _ = setup(tmp_path, monkeypatch)
    (worker.directory / NAME).write_bytes(b"not a database")

    ([shown], [problem]) = listing(config, capsys)
    assert (shown["name"], shown.get("task"), problem) == (
        worker.sid,
        None,
        "dispatch session identities unavailable",
    )


def test_cycle_observation_does_not_turn_a_spore_into_a_bound_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, worker, _ = setup(tmp_path, monkeypatch)
    ready(worker)

    sessions, problems = cycle.observed_sessions([ALDER], os.environ, worker.native)
    assert (sessions, problems) == (
        [
            cycle.Session("alder", "claude", "s1"),
            cycle.Session(worker.sid, "codex", worker.sid, managed=False),
        ],
        [],
    )


def test_an_origin_worker_is_listed_by_task_in_json_and_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, directory = origin_fleet(tmp_path, monkeypatch)
    attempt = origin_dispatch(directory)
    sid = str(UUID(attempt))
    add_origin(directory, attempt, sid)
    origin_run(monkeypatch, origin_report(sid))

    ([shown], []) = listing(config, capsys)
    assert (shown["name"], shown.get("task"), shown["session_id"], shown["managed"]) == (
        "project/work",
        "project/work",
        sid,
        False,
    )
    assert main(["sessions", "--config", str(config)]) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines()[-1].split() == [
        "project/work",
        "antigravity",
        "unknown",
        "spore",
    ]
    assert printed.err == ""


def test_an_origin_worker_that_exits_during_listing_keeps_its_native_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, directory = origin_fleet(tmp_path, monkeypatch)
    attempt = origin_dispatch(directory)
    sid = str(UUID(attempt))
    add_origin(directory, attempt, sid)
    run, table = origin_run(monkeypatch, origin_report(sid))
    gone = False

    def report_then_exit(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        nonlocal gone
        result = run(argv)
        if argv[0] == "hooklinesinker" and not gone:
            gone = True
            del table[ORIGIN_PID]
        return result

    monkeypatch.setattr(terminal, "command", report_then_exit)
    ([shown], []) = listing(config, capsys)
    assert (shown["name"], shown["session_id"], shown.get("task")) == (sid, sid, None)
    assert listing(config, capsys) == ([], [])


def test_a_reused_origin_process_number_gets_no_label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, directory = origin_fleet(tmp_path, monkeypatch)
    attempt = origin_dispatch(directory)
    sid = str(UUID(attempt))
    add_origin(directory, attempt, sid)
    run, table = origin_run(monkeypatch, origin_report(sid))
    later = BEGAN + timedelta(seconds=1)
    table[ORIGIN_PID] = Process(2, later, "replacement")
    run.states = envelope(origin_report(sid, began=later))

    ([shown], []) = listing(config, capsys)
    assert (shown["name"], shown["session_id"], shown.get("task")) == (sid, sid, None)


def test_two_origin_records_for_one_native_session_relabel_neither(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, directory = origin_fleet(tmp_path, monkeypatch)
    attempt = origin_dispatch(directory)
    sid = str(UUID(attempt))
    add_origin(directory, attempt, sid)
    other = origin_dispatch(directory, task="other")
    add_origin(directory, other, sid, pid=ORIGIN_PID + 100)
    origin_run(monkeypatch, origin_report(sid))

    ([shown], []) = listing(config, capsys)
    assert (shown["name"], shown.get("task")) == (sid, None)


@pytest.mark.parametrize("broken", ["identity", "pending", "failure", "non-uuid", "non-canonical"])
def test_an_origin_record_that_cannot_be_read_withholds_the_label_without_a_problem(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    broken: str,
) -> None:
    config, directory = origin_fleet(tmp_path, monkeypatch)
    attempt = origin_dispatch(directory)
    sid = str(UUID(attempt))
    if broken == "non-uuid":
        sid = "not-a-uuid"
    elif broken == "non-canonical":
        sid = sid.upper()
    add_origin(
        directory,
        attempt,
        sid,
        broken=broken,
    )
    origin_run(monkeypatch, origin_report(sid))

    ([shown], []) = listing(config, capsys)
    assert (shown["name"], shown.get("task")) == (sid, None)


def attachable_spore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config, worker, run = setup(tmp_path, monkeypatch)
    ready(worker)
    worker.report["tmux"] = {"socket": OTHER, "pane": "%7", "sessionName": "project-work"}
    run.states = envelope(worker.report)
    run.panes[OTHER] = ["%7 500 $8 project-work\n"]
    return config


def test_the_numbered_menu_offers_an_attachable_spore_but_the_picker_leaves_it_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    driven: list[Driver],
) -> None:
    config = attachable_spore(tmp_path, monkeypatch)
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "0")
    assert main(["attach", "--config", str(config)]) == 1
    menu = capsys.readouterr().out.splitlines()
    assert [line.split()[1] for line in menu[1:]] == ["alder", "project-work"]

    monkeypatch.setenv("TERM", "xterm-256color")

    def work(fd: int) -> object:
        with terminal_on(monkeypatch, fd, (100, 10)):
            return main(["attach", "--config", str(config)])

    driver = Driver(work, 100, 10)
    driven.append(driver)
    driver.seen("1 of 1")
    assert "alder" in driver.screen.text()
    assert "project-work" not in driver.screen.text()
    driver.send(b"\x1b")
    assert driver.finish() == 1
