import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from slimemold.cli import main
from slimemold.diagnostics.queries import outcome_class
from slimemold.runtime.store import NAME, Entry, append, connect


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
        append(db, Entry(13, "run_one", None, "run-finish", {"exit": 1, "duration_ms": 1250}))
    entries = query(tmp_path, capsys, "log")["entries"]
    assert [(e["run_id"], e["outcome"], e["outcome_class"]) for e in entries] == [
        ("run_one", "failed", "error"),
        ("run_one", "overdue", "error"),
        ("run_two", "started", "pending"),
        ("run_one", "started", "pending"),
    ]
    assert (entries[0]["exit"], entries[0]["duration_ms"]) == (1, 1250)
    assert entries[2]["job"] == "clock-tick"


def test_a_poll_row_says_which_repository_and_pull_request_it_is_about(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    with closing(connect(tmp_path / NAME)) as db:
        event(db, 9, {"event": "poll", "status": "disabled"})
        event(db, 10, {"event": "poll", "status": "baseline", "repo": "o/n"})
        noted = {
            "event": "poll",
            "status": "noted",
            "repo": "o/n",
            "kind": "unclaimed",
            "number": 7,
            "trigger": "poll:o/n#7:unclaimed:h1",
        }
        event(db, 11, noted)
        sent = {
            "event": "poll",
            "status": "sent",
            "repo": "o/n",
            "kind": "red-main",
            "number": None,
        }
        told = {**sent, "target": "alder", "message": "cb_123456789abc"}
        event(db, 12, told, "poll:o/n:red-main:m1")
        event(
            db, 13, {"event": "nudge", "status": "waiting", "repo": "x", "kind": "y", "number": 3}
        )
    entries = list(reversed(query(tmp_path, capsys, "log")["entries"]))
    subject = [
        {k: e[k] for k in ("repo", "number", "finding", "target") if k in e} for e in entries
    ]
    assert subject == [
        {"target": None},
        {"repo": "o/n", "target": None},
        {"repo": "o/n", "number": 7, "finding": "unclaimed", "target": None},
        {"repo": "o/n", "finding": "red-main", "target": "alder"},
        {"target": None},
    ]
    (traced,) = query(tmp_path, capsys, "trace", "poll:o/n:red-main:m1")["actions"]
    fields = ("repo", "number", "finding", "target")
    assert {k: traced[k] for k in fields if k in traced} == subject[3]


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
    assert query(tmp_path, capsys, "log", *args, exit_code=2)["error"]["code"] == code
    with closing(connect(tmp_path / NAME)):
        pass
    assert query(tmp_path, capsys, "log", *args, exit_code=2)["error"]["code"] == code


def test_log_before_the_first_run_warns_without_creating_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "absent"
    assert query(missing, capsys, "log") == {
        "schema_version": 1,
        "status": "ok",
        "warnings": ["no run history yet"],
        "entries": [],
        "next_before": None,
    }
    assert not missing.exists()


def test_status_before_the_first_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert query(tmp_path / "absent", capsys, "status") == {
        "schema_version": 1,
        "status": "ok",
        "warnings": ["no run history yet"],
        "agents": [],
        "triggers": [],
    }
    assert (
        query(tmp_path, capsys, "status", "--limit", "0", exit_code=2)["error"]["code"]
        == "invalid_limit"
    )


def test_trace_before_the_first_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert query(tmp_path / "absent", capsys, "trace", "example", exit_code=2) == {
        "schema_version": 1,
        "status": "error",
        "warnings": [],
        "error": {"code": "trigger_not_found", "message": "no run history yet"},
    }


@pytest.mark.parametrize("command", ["status", "trace"])
@pytest.mark.parametrize("kind", ["damaged", "dangling"])
def test_queries_reject_unreadable_history(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str, kind: str
) -> None:
    path = tmp_path / NAME
    if kind == "damaged":
        path.write_bytes(b"damaged")
    else:
        path.symlink_to(tmp_path / "missing")
    args = ["example"] if command == "trace" else []
    assert (
        query(tmp_path, capsys, command, *args, exit_code=2)["error"]["code"] == "store_unreadable"
    )


@pytest.mark.parametrize("command", ["log", "status", "trace"])
def test_queries_reject_dangling_parent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    path = tmp_path / "link"
    path.symlink_to(tmp_path / "missing")
    args = ["example"] if command == "trace" else []
    assert query(path, capsys, command, *args, exit_code=2)["error"]["code"] == "store_unreadable"


def test_log_rejects_an_unreadable_history(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / NAME).write_bytes(b"damaged")
    assert query(tmp_path, capsys, "log", exit_code=2)["error"]["code"] == "store_unreadable"


def test_log_rejects_an_unknown_schema(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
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


def trigger_rows(directory: Path) -> str:
    trigger = "slot:sample__20260101-0001"
    key = trigger.removeprefix("slot:")
    with closing(connect(directory / NAME)) as db:
        event(db, 101, {"event": "slot", "action": "restart", "status": "awaiting_exit"}, trigger)
        event(
            db,
            100,
            {"event": "phase", "phase": "notice-stored", "message": "cb_123456789abc"},
            trigger,
        )
        event(
            db,
            100,
            {
                "event": "phase",
                "phase": "ring-accepted",
                "key": key,
                "attempt": 0,
                "message": "cb_123456789abc",
            },
            trigger,
        )
        append(
            db,
            Entry(
                120,
                "run_later",
                trigger,
                "event",
                {
                    "at": 120,
                    "event": "slot",
                    "action": "restart",
                    "status": "fired",
                    "session_id": "new",
                },
            ),
        )
        event(db, 130, {"event": "nudge", "target": "sample", "status": "sent"})
    return trigger


def test_trace_joins_exact_records_and_matches_status_and_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    trigger = trigger_rows(tmp_path)
    state, data = tmp_path / "state", tmp_path / "data"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    (data / "callboard").mkdir(parents=True)
    (state / "bellhop").mkdir(parents=True)
    (data / "callboard/trace.jsonl").write_text(
        json.dumps({"event": "sent", "message": "cb_123456789abc"})
    )
    key = trigger.removeprefix("slot:") + ":notice:0"
    (state / "bellhop/trace.jsonl").write_text(
        json.dumps({"event": "command", "argv": [key]}) + "\n" + '{"argv":[' + json.dumps(key)
    )
    (state / "bellhop/trace.jsonl.1").write_text(
        json.dumps(
            {
                "event": "message",
                "key": key,
                "id": "bh_0123456789ab",
                "target": {"session_id": "old"},
            }
        )
    )
    trace = query(tmp_path, capsys, "trace", trigger)
    assert trace["links"] == {
        "bellhop_session_ids": ["new", "old"],
        "bellhop_message_ids": ["bh_0123456789ab"],
        "callboard_message_ids": ["cb_123456789abc"],
    }
    assert trace["warnings"] == []
    ids = ["event:2", "event:3", "event:1", "event:4"]
    assert trace["trigger"] == {
        "id": trigger,
        "kind": "schedule",
        "source": "clock",
        "at": 100,
        "target": "sample",
        "actions": ids,
    }
    assert [a["id"] for a in trace["actions"]] == ids
    log = query(tmp_path, capsys, "log")
    assert [a["id"] for a in reversed(log["entries"]) if a["trigger_id"]] == ids
    assert trace["actions"][1]["bellhop_message_id"] == "bh_0123456789ab"
    status = query(tmp_path, capsys, "status", "--limit", "1")
    assert status["triggers"] == [trace["trigger"]]
    assert status["agents"] == [
        {
            "agent": "sample",
            "phase": None,
            "session_id": None,
            "last_trigger_id": trigger,
            "last_action_at": 130,
        }
    ]
    assert status["warnings"] == [
        "Live session state is not part of this report; use `slimemold sessions`"
    ]


def test_trace_distinguishes_unavailable_and_empty_links(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "missing-state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "missing-data"))
    trigger = trigger_rows(tmp_path)
    report = query(tmp_path, capsys, "trace", trigger)
    assert report["links"] == {
        "bellhop_session_ids": ["new"],
        "bellhop_message_ids": None,
        "callboard_message_ids": None,
    }
    assert len(report["warnings"]) == 2
    with closing(connect(tmp_path / NAME)) as db:
        event(db, 5, {"event": "slot", "status": "deferred"}, "other")
        db.execute("INSERT INTO events VALUES (NULL, 5, 'run', 'damaged', 'event', 'bad')")
    other = query(tmp_path, capsys, "trace", "other")
    assert other["links"] == {
        "bellhop_session_ids": [],
        "bellhop_message_ids": [],
        "callboard_message_ids": [],
    }
    assert other["trigger"]["source"] is None
    status = query(tmp_path, capsys, "status", "--limit", "1")
    assert [group["id"] for group in status["triggers"]] == [trigger]
    assert any("row 7" in warning for warning in status["warnings"])
    for key, code in [("missing", "trigger_not_found"), ("damaged", "trigger_unreadable")]:
        assert query(tmp_path, capsys, "trace", key, exit_code=2)["error"]["code"] == code


def test_wal_store_and_deep_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with closing(connect(tmp_path / NAME)) as db:
        event(db, 1, {"event": "tick", "errors": 0})
        db.execute(
            "INSERT INTO events VALUES (NULL, 2, 'run', NULL, 'event', ?)",
            ("[" * 50000 + "]" * 50000,),
        )
    report = query(tmp_path, capsys, "log")
    assert [entry["id"] for entry in report["entries"]] == ["event:1"]
    (warning,) = report["warnings"]
    assert warning in {"history row 2: body is not JSON", "history row 2: body is not an object"}
    with closing(connect(tmp_path / NAME)) as db:
        db.execute("PRAGMA journal_mode = WAL")
    assert query(tmp_path, capsys, "log", exit_code=2)["error"]["code"] == "store_unreadable"
    assert [p.name for p in tmp_path.iterdir()] == [NAME]


def test_unresolved_launch_keys_and_exact_match(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    trigger = "slot:sample__20260101-0001"
    cause = "schedule sample__20260101-0001:1"
    with closing(connect(tmp_path / NAME)) as db:
        event(db, 100, {"event": "phase", "phase": "launch-requested", "cause": cause}, trigger)
    directory = tmp_path / "bellhop"
    directory.mkdir()
    path = directory / "trace.jsonl"
    row = {
        "event": "message",
        "key": cause + "0",
        "id": "bh_0123456789ab",
        "target": {"session_id": "new"},
    }
    path.write_text(json.dumps(row))
    report = query(tmp_path, capsys, "trace", trigger)
    assert report["links"]["bellhop_message_ids"] is None
    assert report["actions"][0]["cause"] == cause
    assert report["warnings"] == [
        "Bellhop lookup unavailable: some keyed messages are absent from the retained trace"
    ]
    ring_key = "sample__20260101-0001:notice:0"
    with closing(connect(tmp_path / NAME)) as db:
        event(
            db,
            101,
            {
                "event": "phase",
                "phase": "ring-accepted",
                "key": "sample__20260101-0001",
                "attempt": 0,
            },
            trigger,
        )
        event(db, 102, {"event": "slot", "status": "fired", "session_id": "new"}, trigger)
    ring = {**row, "key": ring_key, "target": {"session_id": "old"}}
    launch = {"event": "command", "argv": ["launch", "sample", "--cause", cause, "--key", cause]}
    path.write_text(json.dumps(ring) + "\n" + json.dumps(launch))
    report = query(tmp_path, capsys, "trace", trigger)
    assert report["links"] == {
        "bellhop_session_ids": ["new", "old"],
        "bellhop_message_ids": None,
        "callboard_message_ids": [],
    }
    assert report["actions"][1]["bellhop_message_id"] == row["id"]
    assert report["warnings"] == [
        "Bellhop lookup unavailable: some keyed messages are absent from the retained trace"
    ]


def test_trace_can_resolve_a_rotated_only_notice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    trigger = trigger_rows(tmp_path)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    (tmp_path / "callboard").mkdir()
    rotated = tmp_path / "callboard/trace.jsonl.1"
    rotated.write_text(json.dumps({"event": "sent", "message": "cb_123456789abc"}))
    assert query(tmp_path, capsys, "trace", trigger)["links"]["callboard_message_ids"] == [
        "cb_123456789abc"
    ]


def test_status_warns_when_a_newer_unkeyed_event_is_unreadable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(connect(tmp_path / NAME)) as db:
        event(db, 100, {"event": "nudge", "status": "sent", "target": "sample"})
        db.execute(
            """INSERT INTO events VALUES (NULL, 200, 'run', NULL, 'event', '{"event":"nudge"')"""
        )
    report = query(tmp_path, capsys, "status")
    assert report["agents"][0]["last_action_at"] == 100
    assert "history row 2: body is not JSON" in report["warnings"]


@pytest.mark.parametrize("receipt", [None, "cb_123456789abc"])
def test_sent_nudge_trigger_and_receipt(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    receipt: str | None,
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    trigger = "nudge:sample__100-12abcd34"
    with closing(connect(tmp_path / NAME)) as db:
        event(
            db,
            100,
            {"event": "nudge", "status": "sent", "target": "sample", "message": receipt},
            trigger,
        )
    if receipt:
        directory = tmp_path / "callboard"
        directory.mkdir()
        (directory / "trace.jsonl").write_text(json.dumps({"event": "sent", "message": receipt}))
    status = query(tmp_path, capsys, "status")
    report = query(tmp_path, capsys, "trace", trigger)
    assert status["triggers"] == [report["trigger"]]
    assert report["trigger"] == {
        "id": trigger,
        "kind": "idle",
        "source": "clock",
        "target": "sample",
        "at": 100,
        "actions": ["event:1"],
    }
    assert report["links"]["callboard_message_ids"] == ([receipt] if receipt else None)
    if receipt:
        assert report["warnings"] == []
    else:
        assert report["warnings"] == [
            "Callboard lookup unavailable: the sent nudge has no recorded Callboard message ID"
        ]


def test_a_finding_told_to_a_worker_is_traced_to_its_bellhop_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, data = tmp_path / "state", tmp_path / "data"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    (state / "bellhop").mkdir(parents=True)
    key, trigger = "slimemold-poll-" + "ef" * 16, "poll:o/n#7:red:h1"
    (state / "bellhop/trace.jsonl").write_text(
        json.dumps(
            {
                "event": "message",
                "key": key,
                "id": "bh_0123456789ab",
                "target": {"session_id": "s1"},
            }
        )
    )
    finding = {"event": "poll", "kind": "red", "repo": "o/n", "number": 7}
    with closing(connect(tmp_path / NAME)) as db:
        waited = {**finding, "status": "worker-deferred", "worker": "spore-a", "runs": 1}
        event(db, 10, {**waited, "reason": "its session is not reported by its harness"}, trigger)
        event(db, 11, {**finding, "status": "sent", "worker": "spore-a", "key": key}, trigger)
        event(db, 12, {**finding, "status": "worker-to-lead", "target": "lead"}, "poll:o/n#8:red:h")
        event(db, 13, {"event": "poll", "status": "worker-ledger-unread", "error": "bad"})
    trace = query(tmp_path, capsys, "trace", trigger)
    assert trace["warnings"] == []
    assert trace["links"] == {
        "bellhop_session_ids": ["s1"],
        "bellhop_message_ids": ["bh_0123456789ab"],
        "callboard_message_ids": [],
    }
    names = ("outcome", "outcome_class", "worker", "runs", "target", "bellhop_message_id")
    assert [tuple(a.get(n) for n in names) for a in trace["actions"]] == [
        ("worker-deferred", "pending", "spore-a", 1, None, None),
        ("sent", "ok", "spore-a", None, None, "bh_0123456789ab"),
    ]
    entries = query(tmp_path, capsys, "log")["entries"]
    assert [(e["outcome"], e["outcome_class"]) for e in entries[:2]] == [
        ("worker-ledger-unread", "error"),
        ("worker-to-lead", "ok"),
    ]
    status = query(tmp_path, capsys, "status")
    assert [agent["agent"] for agent in status["agents"]] == ["lead"]
    assert outcome_class("worker-ledger-unwritten") == "error"
    assert outcome_class("stale-nudge-error") == "error"
    with closing(connect(tmp_path / NAME)) as db:
        event(db, 20, {**finding, "status": "sent", "worker": "spore-a", "key": "other"}, "t2")
        event(db, 21, {**waited, "key": key}, "t3")
    for other in ("t2", "t3"):
        assert query(tmp_path, capsys, "trace", other)["links"]["bellhop_message_ids"] == []


def test_the_log_names_an_attach_start_and_a_held_nudge_by_their_outcome(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    start = {"event": "attach-start", "target": "lead-a", "cause": "attach 0a1b2c3d"}
    with closing(connect(tmp_path / NAME)) as db:
        event(db, 10, {**start, "status": "requested"})
        event(db, 11, {**start, "status": "running"})
        event(db, 12, {**start, "status": "timed-out", "reason": "not attachable"})
        event(db, 13, {**start, "status": "interrupted"})
        event(db, 14, {**start, "status": "found-running", "found_cause": "launch"})
        event(db, 15, {"event": "nudge", "status": "attached", "target": None, "apply": True})
    entries = query(tmp_path, capsys, "log")["entries"]
    assert (entries[1]["cause"], entries[1]["found_cause"]) == ("attach 0a1b2c3d", "launch")
    assert [(e["action"], e["target"], e["outcome"], e["outcome_class"]) for e in entries] == [
        ("nudge", None, "attached", "skipped"),
        ("attach-start", "lead-a", "found-running", "ok"),
        ("attach-start", "lead-a", "interrupted", "skipped"),
        ("attach-start", "lead-a", "timed-out", "error"),
        ("attach-start", "lead-a", "running", "ok"),
        ("attach-start", "lead-a", "requested", "pending"),
    ]


def test_the_log_reports_skipped_only_idle_restart_with_reason_and_class(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trigger = "slot:lead-a__20261227-0510"
    with closing(connect(tmp_path / NAME)) as db:
        event(
            db,
            100,
            {
                "event": "slot",
                "key": "lead-a__20261227-0510",
                "action": "restart",
                "status": "skipped",
                "reason": "session is working",
            },
            trigger,
        )
    [entry] = query(tmp_path, capsys, "log")["entries"]
    assert (
        entry["action"],
        entry["target"],
        entry["outcome"],
        entry["outcome_class"],
        entry["detail"],
    ) == ("restart", "lead-a", "skipped", "skipped", "session is working")
