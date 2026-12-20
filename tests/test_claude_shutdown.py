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

from dispatch_fixture import Worker, finish_worker
from slimemold import attempt_shutdown, claude_host, launch_records
from slimemold.attempt_members import recover_launch
from slimemold.attempt_shutdown import request_shutdown
from slimemold.claude_host import DispatchClose
from slimemold.dispatch_observation import store_identity
from slimemold.leftover_sessions import Generation
from slimemold.self_exit import Process


@pytest.fixture
def close_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Worker, DispatchClose, Mock, str]:
    worker = Worker(tmp_path, "claude", monkeypatch)
    receipt = finish_worker(worker, monkeypatch)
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
            "sessions": [{**worker.report, "phase": "idle"}],
        },
    )
    child = Mock(spec=subprocess.Popen, pid=worker.native)
    child.poll.return_value = None
    assert request_shutdown(tmp_path, receipt) == "requested"
    return worker, adapter, child, receipt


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
        adapter.observe({"hook_event_name": "StopFailure", "session_id": worker.sid})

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
        adapter.observe({"hook_event_name": "Stop", "session_id": worker.sid})
        adapter.poll(child, a)
        assert calls == 2
        assert a.recv(4) == b"hook"
        child.terminate.assert_not_called()
        assert request_shutdown(worker.directory, receipt) == "requested"
        # HooklineSinker still reports the old session, but authenticated activity disagrees.
        adapter.observe({"hook_event_name": "SessionStart", "session_id": str(uuid4())})
        adapter.poll(child, a)
        child.terminate.assert_not_called()
        adapter.observe({"hook_event_name": "Stop", "session_id": worker.sid})
        adapter.observe({"hook_event_name": "PreToolUse", "session_id": worker.sid})
        adapter.poll(child, a)
        child.terminate.assert_not_called()
        assert request_shutdown(worker.directory, receipt) == "requested"


def test_claude_close_requires_idle_native_report(
    close_fixture: tuple[Worker, DispatchClose, Mock, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, adapter, child, receipt = close_fixture
    a, b = socket.socketpair()
    with a, b:
        adapter.observe({"hook_event_name": "Stop", "session_id": worker.sid})
        monkeypatch.setattr(
            claude_host,
            "read_report",
            lambda *_: {
                "protocol": 1,
                "problems": [],
                "sessions": [{**worker.report, "phase": "working"}],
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
    adapter.observe({"hook_event_name": "Stop", "session_id": worker.sid})

    def ownership(*_: object) -> bool:
        if timeout:
            raise subprocess.TimeoutExpired("fixture", 1)
        return False

    monkeypatch.setattr(claude_host, "native_http", ownership)
    handler = claude_host.hook_handler(
        child, worker.directory / "unused", claude_host.Gate(), "/fixture", adapter
    )
    with HTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as http:
            http.request(
                "POST",
                "/fixture",
                json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": worker.sid}),
            )
            response = http.getresponse()
            response.read()
        thread.join(4)
        assert response.status == 403
        adapter.poll(child, server.socket)
        child.terminate.assert_not_called()
        assert request_shutdown(worker.directory, receipt) == "requested"
        adapter.observe({"hook_event_name": "Stop", "session_id": worker.sid})
        adapter.poll(child, server.socket)
        child.terminate.assert_called_once_with()
        assert request_shutdown(worker.directory, receipt) == "accepted"
