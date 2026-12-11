import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from slimemold.cli import main
from slimemold.store import NAME, Entry, append, connect


def query(
    directory: Path, capture: pytest.CaptureFixture[str], *args: str, exit_code: int = 0
) -> Any:
    assert main([args[0], "--state-dir", str(directory), "--json", *args[1:]]) == exit_code
    return json.loads(capture.readouterr().out)


def event(
    db: sqlite3.Connection, at: int, body: Mapping[str, object], trigger: str | None = None
) -> None:
    append(db, Entry(at, "run_one", trigger, "event", {"at": at, **body}))


def test_pages_past_damaged_rows_and_concurrent_insert(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(connect(tmp_path / NAME)) as db:
        event(
            db,
            100,
            {"event": "slot", "action": "restart", "status": "awaiting_exit"},
            "slot:sample_agent__20260101-0001",
        )
        event(
            db,
            70,
            {
                "event": "nudge",
                "status": "paused",
                "decision": "unavailable",
                "reason": "unavailable",
            },
        )
        event(db, 100, {"event": "phase", "phase": "old-gone"})
        db.executemany(
            "INSERT INTO events VALUES (NULL, 99, 'run', NULL, 'event', ?)", [("bad",)] * 65
        )
        first = query(tmp_path, capsys, "log", "--limit", "2")
        assert [e["id"] for e in first["entries"]] == ["event:3", "event:1"]
        assert first["next_before"] == "event:1"
        assert first["warnings"][0].startswith("history row 68:")
        assert first["entries"][1]["target"] == "sample_agent"
        assert first["entries"][1]["outcome_class"] == "pending"
        event(db, 101, {"event": "tick", "errors": 0})
    last = query(tmp_path, capsys, "log", "--limit", "1", "--before", first["next_before"])
    assert last["next_before"] is None
    assert [
        (e["id"], e["outcome"], e["decision"], e["outcome_class"]) for e in last["entries"]
    ] == [("event:2", "paused", "unavailable", "skipped")]
    assert [e["id"] for e in query(tmp_path, capsys, "log", "--since", "100")["entries"]] == [
        "event:69",
        "event:3",
        "event:1",
    ]


def test_log_preserves_partial_runs_and_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(connect(tmp_path / NAME)) as db:
        start = {"job": "clock-tick", "service": False, "version": "fixture", "pid": 1}
        append(db, Entry(10, "run_one", None, "run-start", start))
        append(db, Entry(11, "run_two", None, "run-start", start))
        event(db, 12, {"event": "tick", "status": "overdue", "reason": "tick lock overdue"})
        append(db, Entry(13, "run_one", None, "run-finish", {"exit": 1}))
    entries = query(tmp_path, capsys, "log")["entries"]
    assert [(e["run_id"], e["outcome"], e["outcome_class"]) for e in entries] == [
        ("run_one", "failed", "error"),
        ("run_one", "overdue", "error"),
        ("run_two", "started", "pending"),
        ("run_one", "started", "pending"),
    ]
    assert entries[0]["exit"] == 1
    assert entries[2]["job"] == "clock-tick"


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (["--limit", "201"], "invalid_limit"),
        (["--before", "event:1"], "invalid_cursor"),
        (["--before", "event:9223372036854775808"], "invalid_cursor"),
        (["--since", "9999999999999999999999"], "invalid_since"),
    ],
)
def test_bad_argument(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], args: list[str], code: str
) -> None:
    with closing(connect(tmp_path / NAME)):
        pass
    assert query(tmp_path, capsys, "log", *args, exit_code=2)["error"]["code"] == code


def test_unreadable_history_does_not_create_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "absent"
    assert query(missing, capsys, "log", exit_code=2)["error"]["code"] == "store_unreadable"
    assert not missing.exists()
    with closing(connect(tmp_path / NAME)) as db:
        db.execute("PRAGMA user_version=9")
    assert "schema 9" in query(tmp_path, capsys, "log", exit_code=2)["error"]["message"]


def test_invalid_text_and_nonstandard_json_leave_valid_history_visible(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(connect(tmp_path / NAME)) as db:
        event(db, 100, {"event": "tick", "errors": 0})
        db.execute(
            "INSERT INTO events VALUES (NULL, 101, 'run', NULL, 'event', CAST(x'80' AS TEXT))"
        )
        db.execute(
            """INSERT INTO events VALUES (NULL, 102, 'run', NULL, 'event', '{"event":"tick","at":102,"decision":NaN}')"""
        )
    page = query(tmp_path, capsys, "log")
    assert [entry["id"] for entry in page["entries"]] == ["event:1"]
    assert page["warnings"] == ["history row 3: body is not JSON", "history row 2: invalid columns"]
