import json
import socket
import sqlite3
import subprocess
import threading
from contextlib import closing
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from fixtures.dispatch_fixture import STAMP, Worker, finish_worker, ready_worker, request_shutdown
from slimemold.adapters.claude import claude_host
from slimemold.adapters.claude.claude_host import DispatchClose
from slimemold.runtime import launch_records
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.spores import attempt_finish, attempt_retire, attempt_shutdown, retirement_record
from slimemold.spores.attempt_members import recover_launch
from slimemold.spores.attempt_snapshot import read_snapshot
from slimemold.spores.dispatch import transaction
from slimemold.spores.dispatch_observation import store_identity


def adapter_for(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> tuple[DispatchClose, Mock]:
    tmp_path = worker.directory
    launch = recover_launch(tmp_path, worker.attempt)
    assert launch is not None
    owner = next(pin for pin in launch.processes if pin.part == "owner")
    generation = Generation(owner.pid, owner.started_at)
    store = store_identity(tmp_path)
    assert store is not None
    adapter = DispatchClose(
        launch_records.Launch(launch.key[0], launch.key[2], tmp_path / "launches"),
        worker.sid,
        generation,
        store,
        {},
    )
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: owner.pid)
    monkeypatch.setattr(claude_host, "processes", lambda **_: worker.table)
    monkeypatch.setattr(
        claude_host,
        "read_report",
        lambda *_: {
            "protocol": 1,
            "problems": [],
            "sessions": [{**worker.report, "phase": "idle", "activity": {"subagents": 0}}],
        },
    )
    child = Mock(spec=subprocess.Popen, pid=worker.native)
    child.poll.return_value = None
    return adapter, child


@pytest.fixture
def close_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Worker, DispatchClose, Mock, str]:
    worker = Worker(tmp_path, "claude", monkeypatch)
    receipt = finish_worker(worker, monkeypatch)
    adapter, child = adapter_for(worker, monkeypatch)
    assert request_shutdown(tmp_path, receipt) == "requested"
    return worker, adapter, child, receipt


def stop(adapter: DispatchClose, session: str) -> None:
    adapter.observe(
        {
            "hook_event_name": "Stop",
            "session_id": session,
            "background_tasks": [],
            "session_crons": [],
        }
    )


def idle(adapter: DispatchClose, session: str) -> None:
    adapter.observe(
        {
            "hook_event_name": "Notification",
            "session_id": session,
            "notification_type": "idle_prompt",
        }
    )


def settle(adapter: DispatchClose, session: str) -> None:
    stop(adapter, session)
    idle(adapter, session)


def test_queued_acknowledgment_recovery_does_not_signal_twice(
    close_fixture: tuple[Worker, DispatchClose, Mock, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, adapter, child, receipt = close_fixture
    original = attempt_shutdown.mark_accepted
    a, b = socket.socketpair()
    with a, b:
        adapter.observe(
            {
                "hook_event_name": "Stop",
                "session_id": worker.sid,
                "background_tasks": [{"status": "running"}],
            }
        )
        adapter.poll(child, a)
        assert request_shutdown(worker.directory, receipt) == "requested"
        settle(adapter, worker.sid)

        def fail_write(*_: object) -> None:
            raise sqlite3.OperationalError("fixture acknowledgment failure")

        monkeypatch.setattr(attempt_shutdown, "mark_accepted", fail_write)
        adapter.poll(child, a)
        child.terminate.assert_called_once_with()
        assert request_shutdown(worker.directory, receipt) == "requested"
        monkeypatch.setattr(attempt_shutdown, "mark_accepted", original)
        adapter.poll(child, a)
        adapter.poll(child, a)
        child.terminate.assert_called_once_with()
        assert request_shutdown(worker.directory, receipt) == "accepted"


def test_queued_hook_after_final_observation_withholds_close(
    close_fixture: tuple[Worker, DispatchClose, Mock, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, adapter, child, receipt = close_fixture
    a, b = socket.socketpair()
    with a, b:
        calls = 0

        def table(**_: float) -> dict[int, Process]:
            nonlocal calls
            calls += 1
            if calls == 2:
                b.sendall(b"hook")
            return worker.table

        monkeypatch.setattr(claude_host, "processes", table)
        settle(adapter, worker.sid)
        adapter.poll(child, a)
        assert calls == 2
        assert a.recv(4) == b"hook"
        child.terminate.assert_not_called()
        assert request_shutdown(worker.directory, receipt) == "requested"
        # HooklineSinker still reports the old session, but authenticated activity disagrees.
        adapter.observe({"hook_event_name": "SessionEnd", "session_id": worker.sid})
        settle(adapter, str(uuid4()))
        adapter.poll(child, a)
        child.terminate.assert_not_called()
        stop(adapter, worker.sid)
        adapter.observe({"hook_event_name": "PreToolUse", "session_id": worker.sid})
        idle(adapter, worker.sid)
        adapter.poll(child, a)
        child.terminate.assert_not_called()
        assert request_shutdown(worker.directory, receipt) == "requested"


@pytest.mark.parametrize(
    ("phase", "activity"),
    [("working", {"subagents": 0}), ("idle", {"subagents": 1}), ("idle", None)],
)
def test_claude_close_requires_idle_native_report(
    close_fixture: tuple[Worker, DispatchClose, Mock, str],
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    activity: object,
) -> None:
    worker, adapter, child, receipt = close_fixture
    a, b = socket.socketpair()
    with a, b:
        settle(adapter, worker.sid)
        monkeypatch.setattr(
            claude_host,
            "read_report",
            lambda *_: {
                "protocol": 1,
                "problems": [],
                "sessions": [{**worker.report, "phase": phase, "activity": activity}],
            },
        )
        adapter.poll(child, a)
        child.terminate.assert_not_called()
        assert request_shutdown(worker.directory, receipt) == "requested"


@pytest.mark.parametrize("timeout", [False, True])
def test_failed_hook_ownership_requires_fresh_stop(
    close_fixture: tuple[Worker, DispatchClose, Mock, str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    timeout: bool,
) -> None:
    worker, adapter, child, receipt = close_fixture
    settle(adapter, worker.sid)

    def ownership(*_: object) -> bool:
        if timeout:
            raise subprocess.TimeoutExpired("fixture", 1)
        return False

    monkeypatch.setattr(claude_host, "native_http", ownership)
    handler = claude_host.hook_handler(
        child, worker.directory / "unused", claude_host.Gate(), "/fixture", adapter
    )
    with HTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=15)) as http:
            http.request(
                "POST",
                "/fixture",
                json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": worker.sid}),
            )
            response = http.getresponse()
            response.read()
        thread.join(16)
        assert not thread.is_alive()
        assert response.status == 403
        adapter.poll(child, server.socket)
        child.terminate.assert_not_called()
        assert request_shutdown(worker.directory, receipt) == "requested"
        idle(adapter, worker.sid)
        adapter.poll(child, server.socket)
        child.terminate.assert_not_called()
        settle(adapter, worker.sid)
        adapter.poll(child, server.socket)
        child.terminate.assert_called_once_with()
        assert request_shutdown(worker.directory, receipt) == "accepted"


@pytest.mark.parametrize(
    "event",
    [
        {"hook_event_name": "Stop"},
        {"hook_event_name": "Stop", "background_tasks": []},
        {
            "hook_event_name": "Stop",
            "background_tasks": [{"status": "running"}],
            "session_crons": [],
        },
        {"hook_event_name": "Stop", "background_tasks": [], "session_crons": [{"id": "wake"}]},
        {"hook_event_name": "StopFailure"},
    ],
)
def test_idle_notification_requires_affirmative_settled_stop(
    close_fixture: tuple[Worker, DispatchClose, Mock, str], event: dict[str, object]
) -> None:
    worker, adapter, child, receipt = close_fixture
    a, b = socket.socketpair()
    with a, b:
        adapter.observe({**event, "session_id": worker.sid})
        idle(adapter, worker.sid)
        adapter.poll(child, a)
        child.terminate.assert_not_called()
        assert request_shutdown(worker.directory, receipt) == "requested"
        stop(adapter, worker.sid)
        adapter.poll(child, a)
        child.terminate.assert_not_called()
        assert request_shutdown(worker.directory, receipt) == "requested"
        idle(adapter, worker.sid)
        adapter.poll(child, a)
        child.terminate.assert_called_once_with()
        assert request_shutdown(worker.directory, receipt) == "accepted"


@pytest.mark.parametrize("route", ["/fixture", "/unrelated"])
def test_malformed_hook_withholds_close_only_on_owned_route(
    close_fixture: tuple[Worker, DispatchClose, Mock, str], route: str
) -> None:
    worker, adapter, child, receipt = close_fixture
    settle(adapter, worker.sid)
    handler = claude_host.hook_handler(
        child, worker.directory / "unused", claude_host.Gate(), "/fixture", adapter
    )
    with HTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as http:
            http.request("POST", route, b"{malformed")
            response = http.getresponse()
            response.read()
        thread.join(4)
        assert response.status == 403
        adapter.poll(child, server.socket)
        if route == "/fixture":
            child.terminate.assert_not_called()
            assert request_shutdown(worker.directory, receipt) == "requested"
            idle(adapter, worker.sid)
            adapter.poll(child, server.socket)
            child.terminate.assert_not_called()
            settle(adapter, worker.sid)
            adapter.poll(child, server.socket)
        child.terminate.assert_called_once_with()
        assert request_shutdown(worker.directory, receipt) == "accepted"


@pytest.fixture
def retirement_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Worker, DispatchClose, Mock, attempt_retire.Retirement]:
    worker = Worker(tmp_path, "claude", monkeypatch)
    ready_worker(worker, monkeypatch)
    adapter, child = adapter_for(worker, monkeypatch)
    first = attempt_retire.retire(tmp_path, worker.attempt, lambda: "lead")
    assert first.state == "requested"
    return worker, adapter, child, first


def test_claude_retirement_previous_reader_and_finish_guard(
    retirement_fixture: tuple[Worker, DispatchClose, Mock, attempt_retire.Retirement],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, adapter, _, first = retirement_fixture
    tmp_path = worker.directory
    with pytest.raises(ValueError, match="this attempt has a retirement request"):
        attempt_finish.finish_attempt(
            tmp_path,
            attempt_finish.FinishReport("dropped", "Fixture", {"decision": "fixture decision"}),
            worker.call,
            lambda _: pytest.fail("retirement must refuse before completion evidence"),
        )
    with transaction(tmp_path, initialize=False, read_only=True) as db:
        assert attempt_shutdown.pending(db, adapter.owner.pid) == []
        [pending] = attempt_shutdown.pending(db, adapter.owner.pid, include_retirements=True)
        assert pending.receipt == first.receipt and pending.retirement
        assert (
            db.execute("SELECT 1 FROM sqlite_schema WHERE name='attempt_retirements'").fetchone()
            is None
        )
    with monkeypatch.context() as legacy:
        legacy.setattr(
            retirement_record,
            "TABLES",
            {"codex": "attempt_retirements", "pi": "attempt_pi_retirements"},
        )
        old = read_snapshot(tmp_path)
        assert old is not None
        assert old["attempts"][0]["attempt"] == worker.attempt
        assert "retirement" not in old["attempts"][0]
        with (
            transaction(tmp_path, initialize=False) as db,
            pytest.raises(sqlite3.IntegrityError, match="this attempt has a retirement request"),
        ):
            db.execute(
                "INSERT INTO attempt_drops VALUES (?, ?, ?)",
                (worker.attempt, uuid4().hex, "fixture"),
            )


@pytest.mark.parametrize("busy", [False, True])
def test_claude_retirement_waits_for_idle_and_recovers_ack(
    retirement_fixture: tuple[Worker, DispatchClose, Mock, attempt_retire.Retirement],
    monkeypatch: pytest.MonkeyPatch,
    busy: bool,
) -> None:
    worker, adapter, child, first = retirement_fixture
    tmp_path = worker.directory
    a, b = socket.socketpair()
    with a, b:
        adapter.poll(child, a)
        child.terminate.assert_not_called()
        assert attempt_retire.retire(tmp_path, worker.attempt, lambda: "lead") == first
        stop(adapter, worker.sid)
        adapter.poll(child, a)
        child.terminate.assert_not_called()
        assert attempt_retire.retire(tmp_path, worker.attempt, lambda: "lead") == first
        idle(adapter, worker.sid)
        adapter.observe({"hook_event_name": "SessionEnd", "session_id": worker.sid})
        settle(adapter, str(uuid4()))
        adapter.poll(child, a)
        child.terminate.assert_not_called()
        settle(adapter, worker.sid)
        original = attempt_shutdown.record_queued

        def fail_write(*_: object) -> None:
            error = sqlite3.OperationalError("fixture ack failed")
            if busy:
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error

        monkeypatch.setattr(attempt_shutdown, "record_queued", fail_write)
        adapter.poll(child, a)
        child.terminate.assert_called_once_with()
        assert adapter.problem == "queued; acceptance not confirmed"
        assert attempt_retire.retire(tmp_path, worker.attempt, lambda: "lead") == first
        monkeypatch.setattr(attempt_shutdown, "record_queued", original)
        adapter.poll(child, a)
        adapter.poll(child, a)
        child.terminate.assert_called_once_with()
        accepted = attempt_retire.retire(tmp_path, worker.attempt, lambda: "lead")
        assert accepted.state == "accepted" and accepted.receipt == first.receipt
        worker.table.pop(worker.native)
        assert attempt_retire.retire(tmp_path, worker.attempt, lambda: "lead") == accepted
        worker.table.pop(adapter.owner.pid)
        exited = attempt_retire.retire(tmp_path, worker.attempt, lambda: "lead")
        assert exited.state == "exited" and exited.receipt == first.receipt
        assert exited.queued_at == accepted.queued_at


def test_previous_retirement_reader_preserves_codex_and_pi_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = {}
    for index, harness in enumerate(("codex", "pi", "claude")):
        worker = Worker(
            tmp_path, harness, monkeypatch, task=harness, first_process=(70 + 30 * index, STAMP)
        )
        ready_worker(worker, monkeypatch)
        retirement = attempt_retire.retire(tmp_path, worker.attempt, lambda: "lead")
        assert retirement.state == "requested"
        attempts[worker.attempt] = harness
    snapshot = read_snapshot(tmp_path)
    assert snapshot is not None
    assert {attempts[row["attempt"]]: row["retirement"] for row in snapshot["attempts"]} == {
        "codex": "requested",
        "pi": "requested",
        "claude": "requested",
    }
    with monkeypatch.context() as legacy:
        legacy.setattr(
            retirement_record,
            "TABLES",
            {"codex": "attempt_retirements", "pi": "attempt_pi_retirements"},
        )
        previous = read_snapshot(tmp_path)
        assert previous is not None
        assert {
            attempts[row["attempt"]]: row.get("retirement") for row in previous["attempts"]
        } == {"codex": "requested", "pi": "requested", "claude": None}


@pytest.mark.parametrize("corruption", ["receipt", "wrong-table"])
def test_claude_retirement_withholds_corrupted_receipt_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corruption: str
) -> None:
    worker = Worker(tmp_path, "claude", monkeypatch)
    ready_worker(worker, monkeypatch)
    adapter, child = adapter_for(worker, monkeypatch)
    first = attempt_retire.retire(tmp_path, worker.attempt, lambda: "lead")
    with transaction(tmp_path, initialize=False) as db:
        if corruption == "receipt":
            db.execute("UPDATE attempt_claude_retirements SET receipt='malformed'")
        else:
            db.execute(retirement_record.SCHEMA.format(table="attempt_pi_retirements"))
            db.execute(
                "INSERT INTO attempt_pi_retirements SELECT * FROM attempt_claude_retirements"
            )
            db.execute("DELETE FROM attempt_claude_retirements")
    a, b = socket.socketpair()
    with a, b:
        settle(adapter, worker.sid)
        adapter.poll(child, a)
        child.terminate.assert_not_called()
        with transaction(tmp_path, initialize=False) as db:
            if corruption == "receipt":
                db.execute("UPDATE attempt_claude_retirements SET receipt=?", (first.receipt,))
            else:
                db.execute(
                    "INSERT INTO attempt_claude_retirements SELECT * FROM attempt_pi_retirements"
                )
                db.execute("DELETE FROM attempt_pi_retirements")
        assert attempt_retire.retire(tmp_path, worker.attempt, lambda: "lead") == first
        adapter.poll(child, a)
        child.terminate.assert_called_once_with()
