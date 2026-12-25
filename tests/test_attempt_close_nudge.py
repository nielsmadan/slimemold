import socket
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from dispatch_fixture import Worker, finish_worker, ready_worker, request_shutdown
from slimemold import (
    attempt_close_nudge,
    attempt_exit,
    attempt_retire,
    attempt_shutdown,
    claude_host,
    cli,
    service_policy,
)
from slimemold.attempt_members import recover_launch
from slimemold.attempt_snapshot import read_snapshot
from slimemold.claude_host import DispatchClose
from slimemold.clock_io import JSON, ServiceError
from slimemold.dispatch import transaction
from slimemold.dispatch_observation import store_identity
from slimemold.launch_records import Launch
from slimemold.leftover_sessions import Generation


def idle_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, harness: str = "claude"
) -> tuple[Worker, str]:
    worker = Worker(tmp_path, harness, monkeypatch)
    receipt = finish_worker(worker, monkeypatch)
    worker.report["phase"] = "idle"
    worker.report["activity"] = {"subagents": 0}
    assert request_shutdown(tmp_path, receipt) == "requested"
    return worker, receipt


def test_nudge_sent_once_after_wait_and_not_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, receipt = idle_worker(tmp_path, monkeypatch)
    sent: list[tuple[str, ...]] = []

    def call(args: tuple[str, ...]) -> JSON:
        if args[:2] == ("bellhop", "send"):
            sent.append(args)
        return worker.call(args)

    attempt_close_nudge.nudge_pending_closes(tmp_path, call, now=1000)
    assert sent == []

    attempt_close_nudge.nudge_pending_closes(
        tmp_path, call, now=1000 + attempt_close_nudge.WAIT_SECONDS - 1
    )
    assert sent == []

    attempt_close_nudge.nudge_pending_closes(
        tmp_path, call, now=1000 + attempt_close_nudge.WAIT_SECONDS
    )
    assert len(sent) == 1
    assert sent[0][:6] == (
        "bellhop",
        "send",
        "--key",
        f"close-{receipt}",
        "--from",
        "slimemold-clock",
    )
    assert sent[0][6] == worker.sid
    assert sent[0][7] == attempt_close_nudge.NUDGE_BODY
    assert sent[0][8:] == ("--session-only", "--json")

    attempt_close_nudge.nudge_pending_closes(
        tmp_path, call, now=1000 + attempt_close_nudge.WAIT_SECONDS + 120
    )
    assert len(sent) == 1


@pytest.mark.parametrize(
    ("phase", "activity"),
    [("working", {"subagents": 0}), ("idle", {"subagents": 1}), ("idle", None)],
)
def test_nudge_skips_busy_worker_and_retries_when_idle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    activity: object,
) -> None:
    worker, _ = idle_worker(tmp_path, monkeypatch)
    worker.report["phase"] = phase
    worker.report["activity"] = activity
    sent: list[tuple[str, ...]] = []

    def call(args: tuple[str, ...]) -> JSON:
        if args[:2] == ("bellhop", "send"):
            sent.append(args)
        return worker.call(args)

    attempt_close_nudge.nudge_pending_closes(tmp_path, call, now=1000)
    attempt_close_nudge.nudge_pending_closes(
        tmp_path, call, now=1000 + attempt_close_nudge.WAIT_SECONDS
    )
    assert sent == []

    worker.report["phase"] = "idle"
    worker.report["activity"] = {"subagents": 0}
    attempt_close_nudge.nudge_pending_closes(
        tmp_path, call, now=1000 + attempt_close_nudge.WAIT_SECONDS + 60
    )
    assert len(sent) == 1


def test_nudge_skips_unfinished_accepted_other_harness_and_start_time_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[str, ...]] = []

    def record_calls(worker: Worker) -> list[tuple[str, ...]]:
        def call(args: tuple[str, ...]) -> JSON:
            if args[:2] == ("bellhop", "send"):
                sent.append(args)
            return worker.call(args)

        attempt_close_nudge.nudge_pending_closes(worker.directory, call, now=1000)
        attempt_close_nudge.nudge_pending_closes(
            worker.directory, call, now=1000 + attempt_close_nudge.WAIT_SECONDS
        )
        return sent

    unfinished = Worker(tmp_path / "unfinished", "claude", monkeypatch)
    ready_worker(unfinished, monkeypatch)
    unfinished.report["phase"] = "idle"
    unfinished.report["activity"] = {"subagents": 0}
    attempt_close_nudge.nudge_pending_closes(unfinished.directory, unfinished.call, now=1000)
    attempt_close_nudge.nudge_pending_closes(
        unfinished.directory,
        unfinished.call,
        now=1000 + attempt_close_nudge.WAIT_SECONDS,
    )

    codex_dir = tmp_path / "codex"
    codex_worker, _ = idle_worker(codex_dir, monkeypatch, harness="codex")
    attempt_close_nudge.nudge_pending_closes(codex_dir, codex_worker.call, now=1000)
    attempt_close_nudge.nudge_pending_closes(
        codex_dir, codex_worker.call, now=1000 + attempt_close_nudge.WAIT_SECONDS
    )

    accepted_dir = tmp_path / "accepted"
    accepted_worker, accepted_receipt = idle_worker(accepted_dir, monkeypatch)
    with transaction(accepted_dir, initialize=False) as db:
        attempt_shutdown.mark_accepted(db, accepted_receipt)
    attempt_close_nudge.nudge_pending_closes(accepted_dir, accepted_worker.call, now=1000)
    attempt_close_nudge.nudge_pending_closes(
        accepted_dir, accepted_worker.call, now=1000 + attempt_close_nudge.WAIT_SECONDS
    )

    mismatch_dir = tmp_path / "mismatch"
    mismatch_worker, _ = idle_worker(mismatch_dir, monkeypatch)
    later = datetime(2026, 1, 2, tzinfo=UTC)
    old = mismatch_worker.table[mismatch_worker.native]
    mismatch_worker.table[mismatch_worker.native] = replace(old, start=later)
    mismatch_worker.report["process"]["startedAt"] = later.isoformat()
    record_calls(mismatch_worker)
    assert sent == []


def test_failed_send_retries_without_failing_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worker, _ = idle_worker(tmp_path, monkeypatch)
    attempts = 0
    fail = True

    def call(args: tuple[str, ...]) -> JSON:
        nonlocal attempts
        if args[:2] == ("bellhop", "send"):
            attempts += 1
            if fail:
                raise ServiceError("bellhop unavailable")
        return worker.call(args)

    logs: list[str] = []
    attempt_close_nudge.nudge_pending_closes(tmp_path, call, now=1000, log=logs.append)
    attempt_close_nudge.nudge_pending_closes(
        tmp_path, call, now=1000 + attempt_close_nudge.WAIT_SECONDS, log=logs.append
    )
    assert attempts == 1
    assert any("failed" in entry for entry in logs)

    fail = False
    attempt_close_nudge.nudge_pending_closes(
        tmp_path, call, now=1000 + attempt_close_nudge.WAIT_SECONDS + 60, log=logs.append
    )
    assert attempts == 2

    attempt_close_nudge.nudge_pending_closes(
        tmp_path, call, now=1000 + attempt_close_nudge.WAIT_SECONDS + 120, log=logs.append
    )
    assert attempts == 2

    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        type("Decision", (), {"decision": "paused"}),
    )
    called = False

    def fail_if_called(*_: object, **__: object) -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(attempt_close_nudge, "nudge_pending_closes", fail_if_called)
    paths = cli.ClockPaths(tmp_path, tmp_path, tmp_path, {})
    cli.deliver_close_nudges(paths)
    assert not called

    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        type("Decision", (), {"decision": "allowed"}),
    )
    monkeypatch.setattr(
        attempt_close_nudge,
        "nudge_pending_closes",
        lambda *_, **__: (_ for _ in ()).throw(RuntimeError("store locked")),
    )
    cli.deliver_close_nudges(paths)
    assert "close-nudge" in capsys.readouterr().err


def test_rejected_push_rotates_key_logs_and_gives_up_after_three_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, receipt = idle_worker(tmp_path, monkeypatch)
    keys: list[str] = []
    logs: list[str] = []

    def call(args: tuple[str, ...]) -> JSON:
        if args[:2] == ("bellhop", "send"):
            keys.append(str(args[3]))
            return {
                "schema_version": 1,
                "status": "error",
                "warnings": [],
                "error": {"code": "push_rejected", "message": "rejected"},
                "message": {"state": "failed"},
            }
        return worker.call(args)

    attempt_close_nudge.nudge_pending_closes(tmp_path, call, now=1000, log=logs.append)
    for offset in (0, 60, 120, 180):
        attempt_close_nudge.nudge_pending_closes(
            tmp_path, call, now=1000 + attempt_close_nudge.WAIT_SECONDS + offset, log=logs.append
        )

    assert keys == [f"close-{receipt}", f"close-{receipt}-2", f"close-{receipt}-3"]
    assert len(logs) == 3
    assert "will retry" in logs[0]
    assert "will retry" in logs[1]
    assert "giving up" in logs[2]


def test_step_budget_stops_before_exceeding_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, _ = idle_worker(tmp_path, monkeypatch)
    sent: list[tuple[str, ...]] = []

    def call(args: tuple[str, ...]) -> JSON:
        if args[:2] == ("bellhop", "send"):
            sent.append(args)
        return worker.call(args)

    attempt_close_nudge.nudge_pending_closes(tmp_path, call, now=1000)
    attempt_close_nudge.nudge_pending_closes(
        tmp_path, call, now=1000 + attempt_close_nudge.WAIT_SECONDS, timeout=0.0
    )
    assert sent == []


def test_clock_nudge_invokes_deliver_close_nudges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[Path] = []
    monkeypatch.setattr(
        cli, "clock_paths", lambda _: cli.ClockPaths(tmp_path, tmp_path, tmp_path, {})
    )
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        type("Decision", (), {"decision": "allowed"}),
    )
    monkeypatch.setattr(cli, "run_nudge", lambda *_: 0)
    monkeypatch.setattr(cli, "prune_history", lambda *_: None)
    monkeypatch.setattr(cli, "prune_launches", lambda *_: None)
    monkeypatch.setattr(cli, "send_alerts", lambda *_: None)
    monkeypatch.setattr(cli, "send_digest", lambda *_: None)
    monkeypatch.setattr(cli, "deliver_resource_findings", lambda *_: None)
    monkeypatch.setattr(cli, "copy_faults", lambda *_, **__: None)
    monkeypatch.setattr(cli, "deliver_close_nudges", lambda paths: called.append(paths.state_dir))
    assert cli.main(["nudge", "--as-clock", "--apply"]) == 0
    assert called == [tmp_path]


def test_longest_waiting_worker_is_tried_first_on_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = Worker(
        tmp_path,
        "claude",
        monkeypatch,
        task="t1",
        first_process=(10, datetime(2026, 1, 1, tzinfo=UTC)),
    )
    receipt1 = finish_worker(first, monkeypatch)
    assert request_shutdown(tmp_path, receipt1) == "requested"
    second = Worker(
        tmp_path,
        "claude",
        monkeypatch,
        task="t2",
        first_process=(20, datetime(2026, 1, 1, tzinfo=UTC)),
    )
    receipt2 = finish_worker(second, monkeypatch)
    assert request_shutdown(tmp_path, receipt2) == "requested"

    smaller, larger = sorted((receipt1, receipt2))
    with transaction(tmp_path, initialize=False) as db:
        db.execute(attempt_close_nudge.SCHEMA)
        db.execute(
            "INSERT INTO attempt_close_nudges (finish_receipt, first_seen_at, last_tried_at) "
            "VALUES (?, 1000, 2000)",
            (smaller,),
        )
        db.execute(
            "INSERT INTO attempt_close_nudges (finish_receipt, first_seen_at, last_tried_at) "
            "VALUES (?, 1000, 1500)",
            (larger,),
        )
        ordered = [item.receipt for item in attempt_close_nudge._pending_candidates(db)]
    assert ordered == [larger, smaller]


def test_nudge_skips_retire_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = Worker(tmp_path, "claude", monkeypatch)
    ready_worker(worker, monkeypatch)
    worker.report["phase"] = "idle"
    worker.report["activity"] = {"subagents": 0}
    monkeypatch.setattr(attempt_exit, "processes", lambda: worker.table)
    attempt_retire.retire(tmp_path, worker.attempt, lambda: "lead")
    sent: list[tuple[str, ...]] = []

    def call(args: tuple[str, ...]) -> JSON:
        if args[:2] == ("bellhop", "send"):
            sent.append(args)
        return worker.call(args)

    attempt_close_nudge.nudge_pending_closes(tmp_path, call, now=1000)
    attempt_close_nudge.nudge_pending_closes(
        tmp_path, call, now=1000 + attempt_close_nudge.WAIT_SECONDS
    )
    assert sent == []


def test_older_build_still_reads_store_after_nudge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, receipt = idle_worker(tmp_path, monkeypatch)
    attempt_close_nudge.nudge_pending_closes(tmp_path, worker.call, now=1000)
    attempt_close_nudge.nudge_pending_closes(
        tmp_path, worker.call, now=1000 + attempt_close_nudge.WAIT_SECONDS
    )

    monkeypatch.setattr(cli, "calling_agent", lambda: "lead")
    monkeypatch.setattr(attempt_exit, "processes", lambda: worker.table)
    assert attempt_shutdown.close_spore(tmp_path, receipt, lambda: "lead") == "requested"
    launch = recover_launch(tmp_path, worker.attempt)
    assert launch is not None
    owner = next(p for p in launch.processes if p.part == "owner")
    with transaction(tmp_path, initialize=False, read_only=True) as db:
        cols = [row[1] for row in db.execute("PRAGMA table_info(attempt_shutdowns)").fetchall()]
        assert cols == ["finish_receipt", "accepted"]
        assert len(attempt_shutdown.pending(db, owner.pid, owner.started_at)) == 1
    snapshot = read_snapshot(tmp_path)
    assert snapshot is not None
    assert snapshot["attempts"][0]["state"] == "finish_requested"


def test_course_finish_compaction_close_requested_nudge_stop_idle_close_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = Worker(tmp_path, "claude", monkeypatch)
    receipt = finish_worker(worker, monkeypatch)
    worker.report["phase"] = "idle"
    worker.report["activity"] = {"subagents": 0}

    launch = recover_launch(tmp_path, worker.attempt)
    assert launch is not None
    owner = next(p for p in launch.processes if p.part == "owner")
    store = store_identity(tmp_path)
    assert store is not None
    adapter = DispatchClose(
        Launch(launch.key[0], launch.key[2], tmp_path / "launches"),
        worker.sid,
        Generation(owner.pid, owner.started_at),
        store,
        {},
    )
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: owner.pid)
    monkeypatch.setattr(claude_host, "processes", lambda **_: worker.table)
    monkeypatch.setattr(
        claude_host,
        "read_report",
        lambda *_: {"protocol": 1, "problems": [], "sessions": [worker.report]},
    )
    child = Mock(pid=worker.native)
    child.poll.return_value = None

    adapter.observe(
        {
            "hook_event_name": "Stop",
            "session_id": worker.sid,
            "background_tasks": [],
            "session_crons": [],
        }
    )
    adapter.observe({"hook_event_name": "SessionStart", "session_id": worker.sid})
    assert request_shutdown(tmp_path, receipt) == "requested"

    a, b = socket.socketpair()
    with a, b:
        adapter.poll(child, a)
        child.terminate.assert_not_called()

        sent: list[tuple[str, ...]] = []

        def call(args: tuple[str, ...]) -> JSON:
            if args[:2] == ("bellhop", "send"):
                sent.append(args)
            return worker.call(args)

        attempt_close_nudge.nudge_pending_closes(worker.directory, call, now=1000)
        attempt_close_nudge.nudge_pending_closes(
            worker.directory, call, now=1000 + attempt_close_nudge.WAIT_SECONDS
        )
        assert len(sent) == 1

        adapter.observe(
            {
                "hook_event_name": "Stop",
                "session_id": worker.sid,
                "background_tasks": [],
                "session_crons": [],
            }
        )
        adapter.observe(
            {
                "hook_event_name": "Notification",
                "session_id": worker.sid,
                "notification_type": "idle_prompt",
            }
        )
        adapter.poll(child, a)
        child.terminate.assert_called_once_with()
        assert request_shutdown(tmp_path, receipt) == "accepted"
