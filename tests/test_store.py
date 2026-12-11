import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import pytest

from slimemold.store import NAME, Entry, Record, connect, read, recording


def clock(*times: float) -> "Ticker":
    return Ticker(list(times))


class Ticker:
    def __init__(self, times: list[float]) -> None:
        self.times = times

    def __call__(self) -> float:
        return self.times.pop(0)


def test_a_run_is_stored_before_its_work_and_closed_after(tmp_path: Path) -> None:
    path = tmp_path / "state" / NAME
    with recording(path, "clock-tick", "1.2.3", "run_a", clock(100.9, 160.2)) as run:
        started, problems = read(path)
        assert [r.entry.kind for r in started] == ["run-start"] and problems == []
        run.record({"event": "slot", "status": "fired", "at": 130}, "slot:test__20260101-1030")
        run.exit = 1
    records, problems = read(path)
    assert problems == []
    assert [r.entry for r in records] == [
        Entry(
            100,
            "run_a",
            None,
            "run-start",
            {"job": "clock-tick", "version": "1.2.3", "pid": started[0].entry.body["pid"]},
        ),
        Entry(
            130,
            "run_a",
            "slot:test__20260101-1030",
            "event",
            {"event": "slot", "status": "fired", "at": 130},
        ),
        Entry(160, "run_a", None, "run-finish", {"exit": 1}),
    ]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert run.failure is None


def test_a_run_that_raises_is_finished_as_failed(tmp_path: Path) -> None:
    path = tmp_path / NAME
    with (
        pytest.raises(RuntimeError, match="deadline"),
        recording(path, "clock-tick", "1.2.3", "run_a", clock(1, 2)),
    ):
        raise RuntimeError("deadline passed")
    assert read(path)[0][-1].entry == Entry(
        2, "run_a", None, "run-finish", {"exit": 1, "error": "deadline passed"}
    )


def test_an_interrupted_run_has_a_start_and_no_finish(tmp_path: Path) -> None:
    path = tmp_path / NAME
    with (
        pytest.raises(KeyboardInterrupt),
        recording(path, "clock-tick", "1.2.3", "run_a", clock(1, 2)),
    ):
        raise KeyboardInterrupt
    assert [r.entry.kind for r in read(path)[0]] == ["run-start"]


def test_read_reports_bad_records_beside_good_ones(tmp_path: Path) -> None:
    path = tmp_path / NAME
    with recording(path, "clock-tick", "1.2.3", "run_a", clock(1, 2)):
        pass
    insert = "INSERT INTO events (at, run_id, trigger_id, kind, body) VALUES (?, ?, ?, ?, ?)"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(insert, (3, "run_b", None, "event", "{not json"))
        connection.execute(insert, (4, "run_b", None, "event", "[]"))
        connection.execute(insert, (5, "run_b", None, "mystery", "{}"))
        connection.execute(insert, (6, "run_b", None, "event", "{}"))
    records, problems = read(path)
    assert [r.seq for r in records] == [1, 2, 6]
    assert problems == [
        "record 3: body is not JSON",
        "record 4: body is not an object",
        "record 5: invalid columns",
    ]
    assert read(path, after=2, limit=2) == ([], problems[:2])
    assert read(path, after=5) == ([Record(6, Entry(6, "run_b", None, "event", {}))], [])


def test_a_newer_store_schema_is_refused_unchanged(tmp_path: Path) -> None:
    path = tmp_path / NAME
    connect(path).close()
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA user_version = 2")
    worked = []
    with recording(path, "clock-tick", "1.2.3", "run_a", clock(1, 2)) as run:
        run.record({"event": "tick", "at": 1}, None)
        worked.append(True)
    assert worked == [True]
    assert run.failure == f"ValueError: {path}: store schema 2 is not supported"
    assert read(path) == ([], [])
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)


def test_a_symlinked_store_is_not_opened(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    (tmp_path / NAME).symlink_to(target)
    with recording(tmp_path / NAME, "clock-tick", "1.2.3", "run_a", clock(1, 2)) as run:
        pass
    assert run.failure is not None and "symlink" in run.failure
    assert not target.exists()
