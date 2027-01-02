import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

from slimemold.adapters.claude.claude_hook import event_message
from slimemold.adapters.claude.claude_host import Gate, handle, hook_handler, native_http
from slimemold.cli import main
from slimemold.runtime import darwin_proc
from slimemold.runtime.self_exit import Owner, Process, caller, processes

NOW = datetime(2026, 1, 1, tzinfo=UTC)
TABLE = {
    1: Process(0, NOW, "init"),
    2: Process(1, NOW, "pi"),
    3: Process(2, NOW, "/bin/bash"),
    4: Process(3, NOW, "slimemold"),
}
Row = tuple[str, str, str, int | None, int | None, str | None, str]


def binding(pid: int = 2, harness: str = "pi", sid: str = "test", stamp: datetime = NOW) -> Row:
    return (
        f"agent-{pid}",
        harness,
        sid,
        None if harness == "codex" else pid,
        pid,
        stamp.isoformat(),
        "live",
    )


def store(path: Path, *rows: Row, schema: str = "3") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE meta (key,value)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (schema,))
        conn.execute(
            "CREATE TABLE bindings (agent,harness,session_id,pid,app_server_pid,process_started_at,state)"
        )
        conn.executemany("INSERT INTO bindings VALUES (?,?,?,?,?,?,?)", rows)
    return path


@pytest.mark.parametrize("schema", ["3", "4"])
def test_exactly_one_live_ancestor_with_matching_start(tmp_path: Path, schema: str) -> None:
    db = store(tmp_path / "db", binding(), binding(7, sid="other"), schema=schema)
    assert caller(db, 4, TABLE) == Owner("agent-2", "pi", "test", 2, NOW)


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        ([], "exactly one"),
        ([binding(7)], "exactly one"),
        ([binding(), binding(1)], "exactly one"),
        ([binding(), binding(7)], "bound more than once"),
        ([binding(stamp=NOW.replace(year=2025))], "start does not match"),
    ],
)
def test_unsafe_binding_is_refused(tmp_path: Path, rows: list[Row], reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        caller(store(tmp_path / "db", *rows), 4, TABLE)


@pytest.mark.parametrize("schema", ["2", "5"])
def test_caller_is_refused_on_an_unsupported_binding_schema(tmp_path: Path, schema: str) -> None:
    with pytest.raises(ValueError, match="unsupported Bellhop binding schema"):
        caller(store(tmp_path / "db", binding(), schema=schema), 4, TABLE)


def test_unbound_nested_harness_is_not_a_tool_shell(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a direct harness tool"):
        caller(store(tmp_path / "db", binding()), 4, {**TABLE, 3: Process(2, NOW, "claude")})


def test_missing_or_unknown_store_is_not_initialized(tmp_path: Path) -> None:
    path = tmp_path / "db"
    with pytest.raises(sqlite3.OperationalError):
        caller(path, 4, TABLE)
    with pytest.raises(ValueError, match="schema"):
        caller(store(path, schema="future"), 4, TABLE)


def test_explicit_target_is_a_usage_error() -> None:
    with pytest.raises(SystemExit) as error:
        main(["exit", "other"])
    assert error.value.code == 2


@pytest.mark.parametrize(
    ("session", "call", "when", "allow"),
    [
        ("old", "call", 3, True),
        ("other", "call", 3, False),
        ("old", "other", 3, False),
        ("old", "call", 122, False),
    ],
)
def test_stop_requires_current_session_call_and_unexpired_receipt(
    session: str, call: str, when: int, allow: bool
) -> None:
    gate = Gate()
    owner = Owner("agent", "claude", "old", 2, NOW)
    gate.observe({"event": "PreToolUse", "session": "old", "call": "call"}, owner, 1)
    assert not gate.observe({"event": "Stop", "session": "old"}, owner, 2)
    gate.observe(
        {
            "event": "PostToolUse",
            "session": session,
            "call": call,
            "output": f"slimemold exit: requested {gate.receipt}",
        },
        owner,
        2,
    )
    assert gate.observe({"event": "Stop", "session": "old"}, owner, when) == allow
    gate.clear()
    assert not gate.observe({"event": "Stop", "session": "old"}, owner, when)


def test_a_process_without_a_command_stays_in_the_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    listing = (
        "    1     0 Thu Jan  1 00:00:00 2026     /sbin/launchd\n"
        "    2     1 Thu Jan  1 00:00:00 2026     \n"
        "    3     2 Thu Jan  1 00:00:00 2026     /Applications/A B.app/a b\n"
    )
    child = Mock(returncode=0)
    child.communicate.return_value = (listing, "")
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=child))
    assert processes() == {
        1: Process(0, NOW, "/sbin/launchd"),
        2: Process(1, NOW, ""),
        3: Process(2, NOW, "/Applications/A B.app/a b"),
    }


def test_refused_timeout_kill_does_not_wait_for_ps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    release = threading.Event()
    reaped = threading.Event()

    def wait() -> None:
        if release.wait(5):
            reaped.set()

    child = MagicMock()
    child.__enter__.return_value = child
    child.communicate.side_effect = subprocess.TimeoutExpired("/bin/ps", 3)
    child.kill.side_effect = PermissionError(1, "Operation not permitted")
    child.wait.side_effect = wait
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=child))
    try:
        with pytest.raises(subprocess.TimeoutExpired, match=r"/bin/ps.*3 seconds"):
            processes()
        child.stdout.close.assert_called_once()
        child.stderr.close.assert_called_once()
    finally:
        release.set()
    assert reaped.wait(2)


def test_refused_ps_start_is_a_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    refused = PermissionError(1, "Operation not permitted", "/bin/ps")
    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=refused))
    with pytest.raises(PermissionError, match="/bin/ps"):
        processes()


def test_darwin_processes_raises_timeout_before_reading_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(time, "monotonic", lambda: 10.0)
    read_table = Mock(side_effect=AssertionError("process_table should not run"))
    monkeypatch.setattr(darwin_proc, "process_table", read_table)
    with pytest.raises(subprocess.TimeoutExpired):
        processes(timeout=0.0)
    read_table.assert_not_called()


def test_darwin_processes_raises_timeout_after_reading_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    clock = [10.0]

    def read_table() -> list[darwin_proc.ProcessInfo]:
        clock[0] = 12.0
        return [darwin_proc.ProcessInfo(1, 0, 1, 1, "launchd")]

    read_name = Mock(side_effect=AssertionError("executable_name should not run"))
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(darwin_proc, "process_table", read_table)
    monkeypatch.setattr(darwin_proc, "executable_name", read_name)
    with pytest.raises(subprocess.TimeoutExpired):
        processes(timeout=1.0)
    read_name.assert_not_called()


@pytest.mark.parametrize("slow_index", [0, 1])
def test_darwin_processes_raises_timeout_during_or_after_last_name_lookup(
    monkeypatch: pytest.MonkeyPatch, slow_index: int
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    entries = [
        darwin_proc.ProcessInfo(10, 1, 10, 1, "a"),
        darwin_proc.ProcessInfo(20, 10, 10, 1, "b"),
    ]
    clock = [10.0]
    seen: list[int] = []

    def read_name(info: darwin_proc.ProcessInfo) -> str:
        seen.append(info.pid)
        if len(seen) - 1 == slow_index:
            clock[0] = 11.5
        return info.comm

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(darwin_proc, "process_table", lambda: entries)
    monkeypatch.setattr(darwin_proc, "executable_name", read_name)
    with pytest.raises(subprocess.TimeoutExpired):
        processes(timeout=1.0)
    assert seen == [entry.pid for entry in entries[: slow_index + 1]]


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin socket ownership")
def test_hook_connection_must_be_owned_by_the_harness_process() -> None:
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        with (
            socket.create_connection(server.getsockname(), timeout=2),
            closing(server.accept()[0]) as conn,
        ):
            assert native_http(conn, os.getpid())
            assert not native_http(conn, os.getppid())


def test_only_the_literal_top_level_bash_result_can_confirm() -> None:
    event = {
        "hook_event_name": "PostToolUse",
        "session_id": "s",
        "tool_name": "Bash",
        "tool_use_id": "call",
        "tool_input": {"command": "slimemold exit"},
        "tool_response": {"stdout": "receipt\n"},
    }
    assert event_message(event) == {
        "session": "s",
        "event": "PostToolUse",
        "call": "call",
        "output": "receipt",
    }
    assert event_message({**event, "agent_id": "other"}) is None
    assert event_message({**event, "tool_input": {"command": "echo something"}}) is None


@pytest.mark.parametrize(("native", "rebound"), [(True, False), (False, False), (True, True)])
def test_only_authenticated_claude_stop_for_same_binding_can_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool, rebound: bool
) -> None:
    db = store(tmp_path / "db", binding(harness="claude"))
    monkeypatch.setattr("slimemold.adapters.claude.claude_host.processes", lambda: TABLE)
    monkeypatch.setattr("slimemold.adapters.claude.claude_host.peer_pid", lambda _: 4)
    trusted = True
    monkeypatch.setattr("slimemold.adapters.claude.claude_host.native_http", lambda *_: trusted)
    child = Mock(spec=subprocess.Popen, pid=2)
    child.poll.return_value = None
    gate = Gate()
    with HTTPServer(("127.0.0.1", 0), hook_handler(child, db, gate, "/test")) as server:

        def post(kind: str, **extra: object) -> int:
            worker = threading.Thread(target=server.handle_request, daemon=True)
            worker.start()
            with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as http:
                http.request(
                    "POST",
                    "/test",
                    json.dumps(
                        {
                            "hook_event_name": kind,
                            "session_id": "test",
                            "tool_use_id": "call",
                            "tool_name": "Bash",
                            "tool_input": {"command": "slimemold exit"},
                            **extra,
                        }
                    ),
                )
                reply = http.getresponse()
                reply.read()
            worker.join(4)
            return reply.status

        assert post("PreToolUse") == 200
        a, b = socket.socketpair()
        with a, b:
            a.settimeout(2)
            a.sendall(b'{"event":"request"}\n')
            handle(b, child, db, gate)
            receipt = json.loads(a.recv(1024))["receipt"]
        assert (
            post("PostToolUse", tool_response={"stdout": "slimemold exit: requested " + receipt})
            == 200
        )
        if rebound:
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("UPDATE bindings SET agent='different'")
        trusted = native
        assert post("Stop") == (200 if native else 403)
        if native and not rebound:
            child.send_signal.assert_called_once_with(signal.SIGTERM)
        else:
            child.send_signal.assert_not_called()


@contextmanager
def listener(path: Path, response: dict[str, str]) -> Iterator[None]:
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        server.settimeout(4)
        server.listen(1)

        def respond() -> None:
            sock, _ = server.accept()
            with sock, sock.makefile("rb") as stream:
                line = stream.readline()
                if line and json.loads(line) == {"event": "request"}:
                    sock.sendall(json.dumps(response).encode() + b"\n")

        thread = threading.Thread(target=respond, daemon=True)
        thread.start()
        try:
            yield
        finally:
            thread.join(5)


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin peer credentials")
@pytest.mark.parametrize("foreign", [False, True])
def test_cli_matches_kernel_peer_and_native_session(
    tmp_path: Path, foreign: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    pid = os.getpid()
    db = store(tmp_path / "bellhop/bellhop.sqlite", binding(pid, stamp=processes()[pid].start))
    endpoint = Path("adapter")
    receipt = "a" * 32
    response = {"session": "another" if foreign else "test", "receipt": receipt, "store": str(db)}
    env = {
        "XDG_STATE_HOME": str(tmp_path),
        "PI_SESSION_ID": "another",
        "SLIMEMOLD_EXIT_ADAPTER": str(endpoint),
    }
    with listener(endpoint, response):
        result = subprocess.run(
            [sys.executable, "-I", "-m", "slimemold", "exit"],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    if foreign:
        assert (result.returncode, result.stderr.strip()) == (
            1,
            "slimemold exit: refused: adapter has not confirmed the bound session",
        )
    else:
        assert (result.returncode, result.stdout.strip()) == (
            0,
            f"slimemold exit: requested {receipt}",
        )
