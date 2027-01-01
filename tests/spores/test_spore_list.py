import json
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.commands import spores as _cmd_spores
from slimemold.reviews import work
from slimemold.runtime.bindings import BINDINGS_FILE
from slimemold.runtime.leftover_sessions import FileVersion, copy_snapshot_file, retry_store_read
from slimemold.sessions import terminal
from slimemold.spores import (
    attempt_accept,
    attempt_drop,
    attempt_members,
    attempt_origin,
    attempt_origin_acceptance,
    attempt_origin_shutdown,
    attempt_pulls,
    attempt_readiness,
    attempt_receipt,
    attempt_snapshot,
    attempt_start,
    attempt_start_notice,
    retirement_record,
    spore_list,
)
from slimemold.spores.dispatch import (
    NAME,
    SCHEMA,
    CallerEngine,
    Request,
    begin_attempt,
    record_request,
)


@pytest.mark.parametrize("view", ["spore", "work"])
def test_list_retries_database_changed_during_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, view: str
) -> None:
    record_request(tmp_path, Request("project", "first", "lead", "profile", "Brief"))
    copies = 0

    def raced(source: Path, target: Path, version: FileVersion) -> None:
        nonlocal copies
        copy_snapshot_file(source, target, version)
        copies += 1
        if copies == 1:
            record_request(tmp_path, Request("project", "second", "lead", "profile", "Brief"))

    monkeypatch.setattr(attempt_snapshot, "copy_snapshot_file", raced)
    monkeypatch.setattr(work, "processes", dict)
    if view == "spore":
        rows = spore_list.list_dispatches(tmp_path)["dispatches"]
        assert len(rows) == 2
    else:
        assert work.read_workers(tmp_path, 0).status == "ok"
    assert copies == 2


def test_worker_list_reports_continuously_changing_database_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_request(tmp_path, Request("project", "first", "lead", "profile", "Brief"))
    copies = 0
    elapsed = 0.0

    def raced(source: Path, target: Path, version: FileVersion) -> None:
        nonlocal copies, elapsed
        copy_snapshot_file(source, target, version)
        copies += 1
        elapsed += 0.4
        record_request(tmp_path, Request("project", f"task-{copies}", "lead", "profile", "Brief"))

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    def retry[T](read: Callable[[], T]) -> T:
        return retry_store_read(read, clock=lambda: elapsed, sleep=sleep)

    monkeypatch.setattr(attempt_snapshot, "copy_snapshot_file", raced)
    monkeypatch.setattr(work, "retry_store_read", retry)
    assert work.read_workers(tmp_path, 0).status == "unreadable"
    assert copies == 3
    assert elapsed >= 1.0


STARTED = "2026-12-26T10:00:00+00:00"
MAIN = "/var/run/fleet-tmux-main"


def _write_bindings(state_home: Path, rows: Sequence[tuple[object, ...]]) -> Path:
    path = state_home / BINDINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('schema_version', '3')")
        db.execute(
            "CREATE TABLE bindings (agent TEXT, harness TEXT, session_id TEXT, state TEXT, "
            "tmux_target TEXT, pid INTEGER, app_server_pid INTEGER, process_started_at TEXT)"
        )
        db.executemany("INSERT INTO bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    path.chmod(0o600)
    return path


def _hls_envelope(sessions: Sequence[dict[str, object]]) -> str:
    return json.dumps({"protocol": 1, "sessions": list(sessions), "problems": []})


def _hls_session(
    harness: str,
    session_id: str,
    *,
    model: str | None,
    effort: str | None,
    tmux: dict[str, object] | None = None,
) -> dict[str, object]:
    record: dict[str, object] = {
        "protocol": 1,
        "agent": harness,
        "phase": "working",
        "session": {"id": session_id, "model": model, "effort": effort},
    }
    if tmux is not None:
        record["tmux"] = tmux
    return record


@pytest.mark.parametrize(
    "caller",
    [
        ("claude", "claude-opus-5-6", "high"),
        ("pi", "openai/gpt-6-luna", "medium"),
        ("codex", "gpt-6-codex", None),
        ("antigravity", "gemini-4-neon-medium", None),
    ],
)
def test_dispatch_records_caller_on_each_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caller: tuple[str, str, str | None],
) -> None:
    harness, model, effort = caller
    state_home = tmp_path / "xdg-state"
    clock_dir = tmp_path / "clock"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setattr(_cmd_common, "calling_agent", lambda: "lead-a")
    _write_bindings(
        state_home,
        [("lead-a", harness, "sess-1", "live", f"-S {MAIN} lead-a:%1", 101, 202, STARTED)],
    )
    payload = _hls_envelope(
        [
            _hls_session(
                harness,
                "sess-1",
                model=model,
                effort=effort,
                tmux={"socket": MAIN, "pane": "%1", "sessionName": "lead-a"},
            )
        ]
    )

    def fake_command(
        argv: Sequence[str], timeout: float = terminal.STATE_TIMEOUT
    ) -> subprocess.CompletedProcess[str]:
        assert list(argv) == ["hooklinesinker", "sessions", "--json"]
        assert timeout == _cmd_spores.CALLER_PROBE_TIMEOUT
        return subprocess.CompletedProcess(list(argv), 0, payload, "")

    monkeypatch.setattr(terminal, "command", fake_command)
    brief = tmp_path / "brief.md"
    brief.write_text("Fix the widget.\n")
    assert (
        cli.main(
            [
                "dispatch",
                "--state-dir",
                str(clock_dir),
                "--project",
                "widgets",
                "--task",
                f"task-{harness}",
                "--profile",
                "routine",
                "--brief",
                str(brief),
            ]
        )
        == 0
    )
    receipt = json.loads(capsys.readouterr().out)["receipt"]

    assert cli.main(["spore", "list", "--json", "--state-dir", str(clock_dir)]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema_version"] == 1
    assert len(doc["dispatches"]) == 1
    entry = doc["dispatches"][0]
    assert entry["receipt"] == receipt
    assert entry["caller"] == {
        "agent": "lead-a",
        "harness": harness,
        "model": model,
        "effort": effort,
    }
    assert isinstance(entry["dispatched_at"], int) and entry["dispatched_at"] > 0


@pytest.mark.parametrize(
    "failure_mode",
    ["missing", "slow", "without_session", "nonzero", "nul_socket", "unexpected_error"],
)
def test_dispatch_never_fails_when_hooklinesinker_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure_mode: str,
) -> None:
    state_home = tmp_path / "xdg-state"
    clock_dir = tmp_path / "clock"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setattr(_cmd_common, "calling_agent", lambda: "lead-a")
    _write_bindings(
        state_home,
        [("lead-a", "claude", "sess-1", "live", f"-S {MAIN} lead-a:%1", 101, None, STARTED)],
    )

    def fake_command(
        argv: Sequence[str], timeout: float = terminal.STATE_TIMEOUT
    ) -> subprocess.CompletedProcess[str]:
        assert timeout == _cmd_spores.CALLER_PROBE_TIMEOUT
        if failure_mode == "missing":
            raise FileNotFoundError("hooklinesinker")
        if failure_mode == "slow":
            raise subprocess.TimeoutExpired(list(argv), timeout)
        if failure_mode == "nonzero":
            return subprocess.CompletedProcess(list(argv), 1, "", "boom")
        if failure_mode == "unexpected_error":
            raise RuntimeError("unexpected probe crash")
        if failure_mode == "nul_socket":
            return subprocess.CompletedProcess(
                list(argv),
                0,
                _hls_envelope(
                    [
                        _hls_session(
                            "claude",
                            "sess-1",
                            model="claude-opus-5-6",
                            effort="high",
                            tmux={"socket": "/var/run/bad\0sock", "pane": "%1"},
                        )
                    ]
                ),
                "",
            )
        return subprocess.CompletedProcess(
            list(argv),
            0,
            _hls_envelope([_hls_session("claude", "other-sess", model="other", effort="high")]),
            "",
        )

    monkeypatch.setattr(terminal, "command", fake_command)
    brief = tmp_path / "brief.md"
    brief.write_text("Fix the widget.\n")
    assert (
        cli.main(
            [
                "dispatch",
                "--state-dir",
                str(clock_dir),
                "--project",
                "widgets",
                "--task",
                "task-1",
                "--profile",
                "routine",
                "--brief",
                str(brief),
            ]
        )
        == 0
    )
    capsys.readouterr()

    doc = spore_list.list_dispatches(clock_dir)
    assert len(doc["dispatches"]) == 1
    assert doc["dispatches"][0]["caller"] == {
        "agent": "lead-a",
        "harness": "claude",
        "model": None,
        "effort": None,
    }


def test_repeated_dispatch_preserves_original_caller_and_timestamp(tmp_path: Path) -> None:
    req = Request("widgets", "task-1", "lead-a", "routine", "Fix it.\n")
    first = record_request(
        tmp_path,
        req,
        caller=CallerEngine("claude", "claude-opus-5-6", "high"),
        now=1_700_000_100,
    )
    second = record_request(
        tmp_path,
        req,
        caller=CallerEngine("pi", "openai/gpt-6-luna", "low"),
        now=1_700_000_999,
    )
    assert second == first
    doc = spore_list.list_dispatches(tmp_path)
    assert len(doc["dispatches"]) == 1
    entry = doc["dispatches"][0]
    assert entry["dispatched_at"] == 1_700_000_100
    assert entry["caller"] == {
        "agent": "lead-a",
        "harness": "claude",
        "model": "claude-opus-5-6",
        "effort": "high",
    }


def test_repeated_old_dispatch_does_not_create_caller_record(tmp_path: Path) -> None:
    db_path = tmp_path / NAME
    old_receipt = uuid4().hex
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(SCHEMA)
        db.execute("PRAGMA user_version = 1")
        db.execute(
            "INSERT INTO requests VALUES (?,?,?,?,?,?)",
            ("widgets", "old-repeat", "lead-a", "routine", "Fix it.\n", old_receipt),
        )
    db_path.chmod(0o600)
    again = record_request(
        tmp_path,
        Request("widgets", "old-repeat", "lead-a", "routine", "Fix it.\n"),
        caller=CallerEngine("claude", "claude-opus-5-6", "high"),
        now=1_700_000_999,
    )
    assert again == old_receipt
    doc = spore_list.list_dispatches(tmp_path)
    assert doc["dispatches"][0]["dispatched_at"] is None
    assert doc["dispatches"][0]["caller"] == {
        "agent": "lead-a",
        "harness": None,
        "model": None,
        "effort": None,
    }


def test_list_missing_store_returns_empty_without_creating_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "does-not-exist"
    assert cli.main(["spore", "list", "--json", "--state-dir", str(missing)]) == 0
    assert json.loads(capsys.readouterr().out) == {"schema_version": 1, "dispatches": []}
    assert not missing.exists()


def _seed_old_store(db_path: Path) -> tuple[str, str, str]:
    old_receipt, old_attempt, old_session = uuid4().hex, uuid4().hex, str(uuid4())
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute(SCHEMA)
        db.execute("PRAGMA user_version = 1")
        db.execute(
            "INSERT INTO requests VALUES (?,?,?,?,?,?)",
            ("widgets", "old-task", "lead-old", "routine", "SECRET_OLD_BRIEF", old_receipt),
        )
        db.execute(
            "CREATE TABLE attempts ("
            "receipt TEXT PRIMARY KEY REFERENCES requests(receipt), "
            "attempt_id TEXT NOT NULL UNIQUE) STRICT"
        )
        db.execute("INSERT INTO attempts VALUES (?,?)", (old_receipt, old_attempt))
        for sql in (
            attempt_start.STARTS,
            attempt_start.ROOTS,
            attempt_members.LAUNCHES,
            attempt_members.PROCESSES,
            attempt_readiness.SCHEMA,
            attempt_pulls.SCHEMA,
            attempt_accept.SCHEMA,
            attempt_drop.SCHEMA,
            attempt_origin.SCHEMA,
            attempt_receipt.SCHEMA,
            attempt_origin_shutdown.SCHEMA,
            attempt_origin_acceptance.SCHEMA.format(table="attempt_origin_merges"),
            attempt_origin_acceptance.SCHEMA.format(table="attempt_origin_diagnoses"),
            retirement_record.SCHEMA.format(table="attempt_claude_retirements"),
        ):
            db.execute(sql)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,?,?,?)",
            (old_attempt, "spore-old", "claude", f"SECRET_TOKEN_{old_attempt}"),
        )
        db.execute(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            (old_attempt, "claude", 91234, 1_700_000_010),
        )
        db.execute(
            "INSERT INTO attempt_launches VALUES (?,?,?,?)",
            (old_attempt, "spore-old", "claude", "launch-old"),
        )
        db.execute(
            "INSERT INTO attempt_processes VALUES (?,?,?,?,?,?)",
            (old_attempt, "claude", "owner", "nonce-1", 91235, 1_700_000_012),
        )
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?,?,?,?,?,?,?)",
            (old_attempt, 1_700_000_300, "SECRET_CHALLENGE_OLD", old_session, 1, 1, None),
        )
    db_path.chmod(0o600)
    return old_receipt, old_attempt, old_session


def _seed_new_dispatches(tmp_path: Path) -> tuple[str, dict[str, str]]:
    r_waiting = record_request(
        tmp_path,
        Request("widgets", "never-started", "lead-a", "fast", "SECRET_BRIEF_WAITING"),
        caller=CallerEngine("pi", "openai/gpt-6-luna", "low"),
        now=1_700_001_000,
    )
    specs = [
        ("running-task", "lead-a", "mid", CallerEngine("claude", "claude-opus-5-6", "high"), 2000),
        ("merged-task", "lead-b", "strong", CallerEngine("codex", "gpt-6-codex", None), 3000),
        (
            "dropped-task",
            "lead-b",
            "mid",
            CallerEngine("antigravity", "gemini-4-neon-medium", None),
            4000,
        ),
        (
            "origin-diagnosed",
            "lead-c",
            "ag-mid",
            CallerEngine("claude", "claude-sonnet-5-6", "medium"),
            5000,
        ),
        (
            "failed-start",
            "lead-c",
            "mid",
            CallerEngine("claude", "claude-sonnet-5-6", "medium"),
            6000,
        ),
        (
            "retired-task",
            "lead-c",
            "mid",
            CallerEngine("claude", "claude-sonnet-5-6", "medium"),
            7000,
        ),
        (
            "starting-task",
            "lead-c",
            "mid",
            CallerEngine("claude", "claude-sonnet-5-6", "medium"),
            8000,
        ),
    ]
    attempts: dict[str, str] = {}
    for task, lead, profile, caller, offset in specs:
        receipt = record_request(
            tmp_path,
            Request("widgets", task, lead, profile, f"SECRET_BRIEF_{task}"),
            caller=caller,
            now=1_700_000_000 + offset,
        )
        attempts[task] = begin_attempt(tmp_path, receipt).id
    return r_waiting, attempts


def _seed_attempt_states(db_path: Path, attempts: dict[str, str]) -> None:
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        a_run = attempts["running-task"]
        db.execute("INSERT INTO attempt_launches VALUES (?,?,?,?)", (a_run, "w1", "pi", "l1"))
        db.execute(
            "INSERT INTO attempt_processes VALUES (?,?,?,?,?,?)",
            (a_run, "pi", "owner", "n-run", 92345, 1_700_002_005),
        )
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?,?,?,?,?,?,?)",
            (a_run, 1_700_002_300, "SECRET_CHALLENGE_RUN", str(uuid4()), 1, 1, None),
        )
        attempt_start_notice.record_engine(db, a_run, "openai/gpt-6-luna", "medium")
        db.execute("INSERT INTO attempt_pulls VALUES (?,?,?)", ("acme/widgets", 12, a_run))
        db.execute("INSERT INTO attempt_pulls VALUES (?,?,?)", ("acme/widgets", 3, a_run))

        a_mrg = attempts["merged-task"]
        db.execute("INSERT INTO attempt_launches VALUES (?,?,?,?)", (a_mrg, "w2", "claude", "l2"))
        db.execute(
            "INSERT INTO attempt_processes VALUES (?,?,?,?,?,?)",
            (a_mrg, "claude", "owner", "n-mrg", 93456, 1_700_003_005),
        )
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?,?,?,?,?,?,?)",
            (a_mrg, 1_700_003_300, "SECRET_CHALLENGE_MRG", str(uuid4()), 1, 1, None),
        )
        attempt_start_notice.record_engine(db, a_mrg, "claude-opus-5-6", "high")
        db.execute("INSERT INTO attempt_pulls VALUES (?,?,?)", ("acme/widgets", 42, a_mrg))
        db.execute(
            "INSERT INTO attempt_acceptances VALUES (?,?,?,?,?)",
            (
                a_mrg,
                "lead-b",
                1_700_003_500,
                "merged",
                '["https://github.com/acme/widgets/pull/42"]',
            ),
        )

        a_drp = attempts["dropped-task"]
        db.execute("INSERT INTO attempt_launches VALUES (?,?,?,?)", (a_drp, "w3", "codex", "l3"))
        db.execute(
            "INSERT INTO attempt_processes VALUES (?,?,?,?,?,?)",
            (a_drp, "codex", "owner", "n-drp", 94567, 1_700_004_005),
        )
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?,?,?,?,?,?,?)",
            (a_drp, 1_700_004_300, "SECRET_CHALLENGE_DRP", str(uuid4()), 1, 1, None),
        )
        db.execute(
            "INSERT INTO attempt_drops VALUES (?,?,?)",
            (a_drp, uuid4().hex, "no longer needed"),
        )

        a_ag = attempts["origin-diagnosed"]
        db.execute(
            "INSERT INTO attempt_origin_starts VALUES (?,?,?,?,?,?,?,?,?)",
            (a_ag, "w4", "antigravity", "l4", 1_700_005_300, 95678, 1_700_005_008, "ag-s1", None),
        )
        db.execute(
            "INSERT INTO attempt_receipt_exchanges VALUES (?,?,?,?,?,?,?)",
            (a_ag, "SECRET_CHALLENGE_AG", "bh_1234567890ab", "present", 1, 1, None),
        )
        attempt_start_notice.record_engine(db, a_ag, "gemini-4-neon-medium", "medium")
        db.execute(
            "INSERT INTO attempt_origin_diagnoses VALUES (?,?,?,?)",
            (a_ag, "lead-c", '{"k":["v","src"]}', 1_700_005_400),
        )
        db.execute(
            "INSERT INTO attempt_origin_shutdowns VALUES (?,?,?,?,?)",
            (a_ag, uuid4().hex, "close", "submitted", 1_700_005_450),
        )

        a_fail = attempts["failed-start"]
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,?,?,?)", (a_fail, "w5", "pi", "SECRET_TOKEN_FAIL")
        )
        db.execute(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)", (a_fail, "pi", 96789, 1_700_006_005)
        )
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?,?,?,?,?,?,?)",
            (a_fail, 1_700_006_300, "SECRET_CHALLENGE_FAIL", None, 0, 0, "timed out"),
        )

        a_ret = attempts["retired-task"]
        db.execute("INSERT INTO attempt_launches VALUES (?,?,?,?)", (a_ret, "w6", "claude", "l6"))
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?,?,?,?,?,?,?)",
            (a_ret, 1_700_007_300, "SECRET_CHALLENGE_RET", str(uuid4()), 1, 1, None),
        )
        db.execute(
            "INSERT INTO attempt_claude_retirements VALUES (?,?,?,?,?,?)",
            (a_ret, uuid4().hex, "sess-ret", 1_700_007_100, 1_700_007_110, 1_700_007_120),
        )

        a_start = attempts["starting-task"]
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,?,?,?)",
            (a_start, "w7", "pi", "SECRET_TOKEN_START"),
        )
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?,?,?,?,?,?,?)",
            (a_start, 1_700_008_300, "SECRET_CHALLENGE_START", None, 0, 0, None),
        )


def test_list_covers_old_rows_all_outcomes_and_omits_sensitive_fields(tmp_path: Path) -> None:
    db_path = tmp_path / NAME
    old_receipt, old_attempt, old_session = _seed_old_store(db_path)
    r_waiting, attempts = _seed_new_dispatches(tmp_path)
    _seed_attempt_states(db_path, attempts)

    before_bytes = db_path.read_bytes()
    doc = spore_list.list_dispatches(tmp_path)
    assert db_path.read_bytes() == before_bytes

    with closing(sqlite3.connect(db_path)) as db:
        request_count = db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    assert len(doc["dispatches"]) == request_count == 9

    serialized = json.dumps(doc)
    for forbidden in (
        "SECRET_OLD_BRIEF",
        "SECRET_BRIEF_",
        "SECRET_CHALLENGE_",
        "SECRET_TOKEN_",
    ):
        assert forbidden not in serialized
    # Random ids can contain a pid's digits by chance, so they are left out of this search.
    without_ids = json.dumps(
        [
            {
                key: value
                for key, value in row.items()
                if key not in ("receipt", "attempt", "session")
            }
            for row in doc["dispatches"]
        ]
    )
    for pid in (91234, 91235, 92345, 93456, 94567, 95678, 96789):
        assert str(pid) not in without_ids

    by_task = {row["task"]: row for row in doc["dispatches"]}
    assert by_task["old-task"] == {
        "project": "widgets",
        "task": "old-task",
        "receipt": old_receipt,
        "attempt": old_attempt,
        "session": old_session,
        "caller": {"agent": "lead-old", "harness": None, "model": None, "effort": None},
        "profile": "routine",
        "worker": {"harness": "claude", "model": None, "effort": None},
        "dispatched_at": None,
        "started_at": 1_700_000_012,
        "accepted_at": None,
        "exited_at": None,
        "outcome": "ready",
        "pulls": [],
    }
    assert by_task["never-started"] == {
        "project": "widgets",
        "task": "never-started",
        "receipt": r_waiting,
        "attempt": None,
        "session": None,
        "caller": {
            "agent": "lead-a",
            "harness": "pi",
            "model": "openai/gpt-6-luna",
            "effort": "low",
        },
        "profile": "fast",
        "worker": {"harness": None, "model": None, "effort": None},
        "dispatched_at": 1_700_001_000,
        "started_at": None,
        "accepted_at": None,
        "exited_at": None,
        "outcome": "waiting",
        "pulls": [],
    }
    assert by_task["running-task"]["outcome"] == "ready"
    assert by_task["running-task"]["worker"] == {
        "harness": "pi",
        "model": "openai/gpt-6-luna",
        "effort": "medium",
    }
    assert by_task["running-task"]["pulls"] == [
        {"repo": "acme/widgets", "number": 3},
        {"repo": "acme/widgets", "number": 12},
    ]
    assert by_task["merged-task"]["outcome"] == "merged"
    assert by_task["merged-task"]["accepted_at"] == 1_700_003_500
    assert by_task["merged-task"]["pulls"] == [{"repo": "acme/widgets", "number": 42}]
    assert by_task["dropped-task"]["outcome"] == "dropped"
    assert by_task["origin-diagnosed"]["outcome"] == "diagnosed"
    assert (
        isinstance(by_task["origin-diagnosed"]["session"], str)
        and by_task["origin-diagnosed"]["session"]
    )
    assert by_task["origin-diagnosed"]["worker"] == {
        "harness": "antigravity",
        "model": "gemini-4-neon-medium",
        "effort": "medium",
    }
    assert by_task["origin-diagnosed"]["started_at"] == 1_700_005_008
    assert by_task["origin-diagnosed"]["accepted_at"] == 1_700_005_400
    assert by_task["origin-diagnosed"]["exited_at"] == 1_700_005_450
    assert by_task["failed-start"]["outcome"] == "failed"
    assert by_task["failed-start"]["started_at"] == 1_700_006_005
    assert by_task["retired-task"]["outcome"] == "retired"
    assert by_task["retired-task"]["exited_at"] == 1_700_007_120
    assert by_task["starting-task"]["outcome"] == "starting"


def test_store_keeps_user_version_and_requests_schema_for_rollback(tmp_path: Path) -> None:
    receipt = record_request(
        tmp_path,
        Request("widgets", "task-1", "lead-a", "routine", "Fix it.\n"),
        caller=CallerEngine("claude", "claude-opus-5-6", "high"),
        now=1_700_000_000,
    )
    with closing(sqlite3.connect(tmp_path / NAME)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        cols = [row[1] for row in db.execute("PRAGMA table_info(requests)")]
        assert cols == ["project", "task", "lead", "profile", "brief", "receipt"]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    snap = attempt_snapshot.read_snapshot(tmp_path)
    assert snap is not None and snap["attempts"] == []
    attempt = begin_attempt(tmp_path, receipt)
    assert attempt.created
    snap_after = attempt_snapshot.read_snapshot(tmp_path)
    assert snap_after is not None and len(snap_after["attempts"]) == 1
