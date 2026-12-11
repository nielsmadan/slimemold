import sqlite3
import stat
import time
from contextlib import AbstractContextManager, closing
from pathlib import Path

import pytest

from slimemold.store import (
    NAME,
    Clock,
    Entry,
    Page,
    Problem,
    Record,
    Run,
    append,
    between,
    connect,
    contended,
    prune,
    read,
    recording,
)

START = {"job": "clock-tick", "version": "1.2.3", "service": True, "pid": 7}


class Case:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.failed: list[Run] = []

    def run(
        self, *times: float, elapsed: tuple[float, float] = (0, 0)
    ) -> AbstractContextManager[Run]:
        wall, monotonic = iter(times), iter(elapsed)
        clock = Clock(lambda: next(wall), lambda: next(monotonic))
        return recording(self.path, START, "run_a", clock, self.failed.append)


@pytest.fixture
def case(tmp_path: Path) -> Case:
    return Case(tmp_path / "state #1" / NAME)


def test_a_run_is_stored_before_its_work_and_closed_after(case: Case) -> None:
    with case.run(100.9, 160.2, elapsed=(5.0, 6.2504)) as run:
        started = read(case.path)
        assert [r.entry.kind for r in started.records] == ["run-start"]
        run.record({"event": "slot", "status": "fired", "at": 130}, "slot:test__20260101-1030")
        run.exit = 1
    page = read(case.path)
    assert (page.problems, page.last) == ([], 3)
    assert [r.entry for r in page.records] == [
        Entry(100, "run_a", None, "run-start", START),
        Entry(
            130,
            "run_a",
            "slot:test__20260101-1030",
            "event",
            {"event": "slot", "status": "fired", "at": 130},
        ),
        Entry(160, "run_a", None, "run-finish", {"exit": 1, "duration_ms": 1250}),
    ]
    assert stat.S_IMODE(case.path.stat().st_mode) == 0o600
    assert case.failed == []


def test_a_run_that_raises_is_finished_as_failed(case: Case) -> None:
    with pytest.raises(RuntimeError, match="deadline"), case.run(1, 2, elapsed=(7, 10)):
        raise RuntimeError("deadline passed")
    assert read(case.path).records[-1].entry == Entry(
        2, "run_a", None, "run-finish", {"exit": 1, "error": "deadline passed", "duration_ms": 3000}
    )


def test_an_interrupted_run_has_a_start_and_no_finish(case: Case) -> None:
    with pytest.raises(KeyboardInterrupt), case.run(1, 2):
        raise KeyboardInterrupt
    assert [r.entry.kind for r in read(case.path).records] == ["run-start"]


def test_read_reports_bad_records_beside_good_ones(case: Case) -> None:
    with case.run(1, 2):
        pass
    insert = "INSERT INTO events (at, run_id, trigger_id, kind, body) VALUES (?, ?, ?, ?, ?)"
    bad = [
        ("event", "{not json", "body is not JSON"),
        ("event", "[]", "body is not an object"),
        ("mystery", "{}", "invalid columns"),
        ("event", '{"event": "tick", "at": 99}', "invalid event body"),
        ("run-start", '{"job": "clock-tick"}', "invalid run-start body"),
        ("run-finish", '{"exit": "0"}', "invalid run-finish body"),
    ]
    with closing(sqlite3.connect(case.path)) as connection, connection:
        for kind, body, _ in bad:
            connection.execute(insert, (3, "run_b", None, kind, body))
        connection.execute(insert, (9, "run_b", None, "event", '{"event": "tick", "at": 9}'))
    problems = [Problem(seq, message) for seq, (_, _, message) in enumerate(bad, start=3)]
    page = read(case.path)
    assert [r.seq for r in page.records] == [1, 2, 9]
    assert (page.problems, page.last) == (problems, 9)
    assert read(case.path, after=2, limit=2) == Page([], problems[:2], 4)
    good = Record(9, Entry(9, "run_b", None, "event", {"event": "tick", "at": 9}))
    assert read(case.path, after=4) == Page([good], problems[2:], 9)
    assert read(case.path, after=9) == Page([], [], 9)


def test_a_finish_with_a_duration_that_is_not_an_integer_is_a_bad_record(case: Case) -> None:
    connect(case.path).close()
    insert = "INSERT INTO events (at, run_id, trigger_id, kind, body) VALUES (?, ?, ?, ?, ?)"
    with closing(sqlite3.connect(case.path)) as connection, connection:
        connection.execute(insert, (1, "run_b", None, "run-finish", '{"exit": 0}'))
        connection.execute(
            insert, (2, "run_b", None, "run-finish", '{"exit": 0, "duration_ms": 1.5}')
        )
    page = read(case.path)
    assert [r.entry.body for r in page.records] == [{"exit": 0}]
    assert page.problems == [Problem(2, "invalid run-finish body")]


def test_a_newer_store_schema_is_refused_unchanged(case: Case) -> None:
    connect(case.path).close()
    with closing(sqlite3.connect(case.path)) as connection:
        connection.execute("PRAGMA user_version = 2")
    worked = []
    with case.run(1, 2) as run:
        run.record({"event": "tick", "at": 1}, None)
        worked.append(True)
    unsupported = f"{case.path}: store schema 2 is not supported"
    assert worked == [True]
    assert [r.failure for r in case.failed] == [f"ValueError: {unsupported}"]
    with pytest.raises(ValueError, match="store schema 2 is not supported"):
        read(case.path)
    with closing(sqlite3.connect(case.path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)
        assert connection.execute("SELECT count(*) FROM events").fetchone() == (0,)


def test_a_store_failure_is_reported_when_the_work_raises(case: Case) -> None:
    case.path.parent.mkdir()
    case.path.write_text("not a database")
    with pytest.raises(RuntimeError, match="unreadable schedule"), case.run(1, 2):
        raise RuntimeError("unreadable schedule")
    assert [r.run_id for r in case.failed] == ["run_a"]
    assert "DatabaseError" in str(case.failed[0].failure)
    assert case.path.read_text() == "not a database"


def test_a_locked_store_does_not_delay_the_work(case: Case) -> None:
    connect(case.path).close()
    lock = sqlite3.connect(case.path, isolation_level=None)
    lock.execute("BEGIN EXCLUSIVE")
    began = time.monotonic()
    with case.run(1, 3) as run:
        run.record({"event": "slot", "at": 2}, "slot:test__20260101-1030")
        assert time.monotonic() - began < 1
        assert (run.failure, len(run.pending)) == (None, 2)
        lock.execute("ROLLBACK")
        lock.close()
    assert case.failed == []
    assert [(r.seq, r.entry.kind, r.entry.at) for r in read(case.path).records] == [
        (1, "run-start", 1),
        (2, "event", 2),
        (3, "run-finish", 3),
    ]


def test_a_store_still_locked_at_the_end_is_reported(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("slimemold.store.FINISH_WAIT", 0.05)
    connect(case.path).close()
    worked = []
    with closing(sqlite3.connect(case.path, isolation_level=None)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        with case.run(1, 2):
            worked.append(True)
        lock.execute("ROLLBACK")
    assert worked == [True]
    assert [r.failure for r in case.failed] == ["OperationalError: database is locked"]
    assert read(case.path) == Page([], [], 0)


def test_a_symlinked_store_is_not_opened(case: Case) -> None:
    target = case.path.parent / "elsewhere"
    case.path.parent.mkdir()
    case.path.symlink_to(target)
    with case.run(1, 2):
        pass
    assert "symlink" in str(case.failed[0].failure)
    assert not target.exists()


JOBS = ("clock-tick", "clock-nudge")


def service_run(name: str, job: str, begin: int, end: int, exit: int = 0) -> list[Entry]:
    start = {"job": job, "version": "1.2.3", "service": True, "pid": 1}
    return [
        Entry(begin, name, None, "run-start", start),
        Entry(end, name, None, "run-finish", {"exit": exit}),
    ]


def pruned(path: Path, entries: list[Entry], before: int, runs: int = 100) -> tuple[int, list[str]]:
    with closing(connect(path)) as connection:
        for entry in entries:
            append(connection, entry)
        deleted = prune(connection, before, JOBS, runs)
    return deleted, [r.entry.run_id for r in read(path).records]


def test_prune_deletes_whole_runs_that_ended_before_the_cutoff(case: Case) -> None:
    entries = [
        *service_run("old", "clock-tick", 10, 20),
        Entry(30, "hold", None, "event", {"event": "tick", "status": "paused", "at": 30}),
        *service_run("crossing", "clock-tick", 90, 110),
        *service_run("recent", "clock-tick", 120, 130),
        *service_run("old_nudge", "clock-nudge", 15, 16),
        *service_run("nudge", "clock-nudge", 140, 150),
    ]
    assert pruned(case.path, entries, 100) == (
        5,
        ["crossing", "crossing", "recent", "recent", "nudge", "nudge"],
    )


def test_prune_keeps_the_latest_start_success_and_failure_of_each_job(case: Case) -> None:
    entries = [
        *service_run("older_ok", "clock-tick", 10, 11),
        *service_run("ok", "clock-tick", 20, 21),
        *service_run("older_failed", "clock-tick", 30, 31, 1),
        *service_run("failed", "clock-tick", 40, 41, 1),
        Entry(50, "unfinished", None, "run-start", service_run("", "clock-tick", 0, 0)[0].body),
        *service_run("nudge_ok", "clock-nudge", 60, 61),
    ]
    assert pruned(case.path, entries, 1000) == (
        4,
        ["ok", "ok", "failed", "failed", "unfinished", "nudge_ok", "nudge_ok"],
    )


@pytest.mark.parametrize(
    "damaged",
    [
        Entry(31, "damaged", None, "run-finish", {"exit": 0, "duration_ms": "unknown"}),
        Entry(31, "damaged", None, "run-finish", {"exit": 1, "error": 5}),
    ],
)
def test_prune_deletes_nothing_when_a_run_it_would_keep_is_unreadable(
    damaged: Entry, case: Case
) -> None:
    entries = [
        *service_run("readable", "clock-tick", 10, 11),
        *service_run("readable_failed", "clock-tick", 20, 21, 1),
        service_run("damaged", "clock-tick", 30, 31)[0],
        damaged,
    ]
    with closing(connect(case.path)) as connection:
        for entry in entries:
            append(connection, entry)
        with pytest.raises(ValueError, match="history row 6: invalid run-finish body; nothing"):
            prune(connection, 1000, JOBS, 100)
        assert not connection.in_transaction
    page = read(case.path)
    assert ([r.seq for r in page.records], [p.seq for p in page.problems]) == ([1, 2, 3, 4, 5], [6])


def test_prune_deletes_nothing_when_a_latest_start_is_unreadable(case: Case) -> None:
    damaged_start = {"job": "clock-tick", "version": 5, "service": True, "pid": 1}
    entries = [
        *service_run("readable", "clock-tick", 10, 11),
        Entry(30, "damaged", None, "run-start", damaged_start),
        Entry(31, "damaged", None, "run-finish", {"exit": 0}),
    ]
    with closing(connect(case.path)) as connection:
        for entry in entries:
            append(connection, entry)
        with pytest.raises(ValueError, match="history row 3: invalid run-start body"):
            prune(connection, 1000, JOBS, 100)
    assert len(read(case.path).records) + len(read(case.path).problems) == 4


@pytest.mark.parametrize("held", ["BEGIN EXCLUSIVE", "BEGIN IMMEDIATE"])
def test_prune_on_a_store_another_writer_holds_is_a_contention_error(held: str, case: Case) -> None:
    connect(case.path).close()
    with closing(sqlite3.connect(case.path, isolation_level=None)) as other:
        other.execute(held)
        with (
            pytest.raises(sqlite3.OperationalError) as caught,
            closing(connect(case.path)) as connection,
        ):
            prune(connection, 1000, JOBS, 100)
        assert contended(caught.value)
        other.execute("ROLLBACK")


def test_prune_deletes_at_most_the_given_number_of_runs(case: Case) -> None:
    entries = [
        entry for n in range(5) for entry in service_run(f"old_{n}", "clock-tick", n, n)
    ] + service_run("latest", "clock-tick", 50, 51)
    deleted, left = pruned(case.path, entries, 100, runs=2)
    assert (deleted, len(left)) == (4, 8)
    assert left[-2:] == ["latest", "latest"]


def test_a_row_written_after_pruning_does_not_reuse_a_deleted_seq(case: Case) -> None:
    manual = {"job": "clock-tick", "version": "1.2.3", "service": False, "pid": 1}
    entries = [
        *service_run("latest", "clock-tick", 50, 51),
        Entry(1, "manual", None, "run-start", manual),
        Entry(2, "manual", None, "run-finish", {"exit": 0}),
    ]
    assert pruned(case.path, entries, 100) == (2, ["latest", "latest"])
    with closing(connect(case.path)) as connection:
        append(connection, Entry(200, "next", None, "run-start", manual))
    assert [(r.seq, r.entry.run_id) for r in read(case.path).records][-1] == (5, "next")


def test_between_reads_rows_inside_both_ends_of_a_period(case: Case) -> None:
    with closing(connect(case.path)) as connection:
        for at in (9, 10, 15, 20, 21):
            append(connection, Entry(at, f"run_{at}", None, "event", {"event": "tick", "at": at}))
    assert [r.entry.at for r in between(case.path, 10, 20).records] == [10, 15, 20]
