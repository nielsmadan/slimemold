import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread
from unittest.mock import Mock

import pytest

from slimemold import codex_tool, self_exit
from slimemold.child_io import forward_stop, readable, watch_exits
from slimemold.codex_exit import CodexGeneration
from slimemold.journal import Intent, Journal


def test_pi_event_contract() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Pi adapter tests require Node 22.18+")
    version = subprocess.check_output([node, "--version"], text=True, timeout=3).strip().lstrip("v")
    if tuple(map(int, version.split(".")[:2])) < (22, 18):
        pytest.skip("Pi adapter tests require Node 22.18+")
    subprocess.run(
        [node, "--test", str(Path(__file__).with_name("pi-adapter.test.mjs"))],
        check=True,
        timeout=12,
    )


def test_rollback_converts_only_after_all_generations_are_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending = tmp_path / "pending"
    pending.mkdir()
    a = pending / "a.json"
    b = pending / "b.json"
    journal = Journal(tmp_path)
    ordinary = Intent("restart", "old", True, "cb_0123456789ab")
    assert "generation" not in json.loads(ordinary.encode())
    g1 = CodexGeneration(9, "-S /t a:%2", 8, 10)
    g2 = CodexGeneration(12, "-S /t b:%3", 11, 13)
    for path, g in [(a, g1), (b, g2)]:
        path.write_text(Intent("restart", "old", True, "cb_0123456789ab", generation=g).encode())
    monkeypatch.setattr("slimemold.journal.teardown_complete", lambda env, g: g == g1)
    with pytest.raises(ValueError, match="rollback not prepared"):
        journal.prepare_rollback({})
    assert [Intent.load(path).generation for path in (a, b)] == [g1, g2]
    monkeypatch.setattr("slimemold.journal.teardown_complete", lambda *_: True)
    assert journal.prepare_rollback({}) == 2
    for path in (a, b):
        assert path.read_text() == ordinary.encode()


def test_wrong_cli_peer_receives_no_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    pid = os.getpid()
    start = datetime.now(UTC)
    monkeypatch.setattr(self_exit, "processes", dict)
    monkeypatch.setattr(
        self_exit, "caller", lambda *_: self_exit.Owner("a", "pi", "session", pid, start)
    )
    monkeypatch.setattr(self_exit, "peer_pid", lambda _: pid + 1)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind("endpoint")
        listener.listen()
        listener.settimeout(2)
        with pytest.raises(ValueError, match="does not belong"):
            self_exit.request_exit({"HOME": str(tmp_path), "SLIMEMOLD_EXIT_ADAPTER": "endpoint"})
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(2)
            assert conn.recv(128) == b""


def test_lost_codex_ack_is_unknown_not_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SLIMEMOLD_CODEX_CHANNEL", "channel")
    monkeypatch.setattr(codex_tool, "parent_pid", lambda _: 1)
    monkeypatch.setattr(codex_tool, "peer_pid", lambda _: 1)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind("channel")
        listener.listen()
        listener.settimeout(2)
        received = []

        def drop() -> None:
            conn, _ = listener.accept()
            with conn, conn.makefile("rb") as stream:
                conn.settimeout(2)
                received.append(json.loads(stream.readline(256)))

        worker = Thread(target=drop, daemon=True)
        worker.start()
        try:
            reply = codex_tool.respond(
                {
                    "method": "tools/call",
                    "id": 1,
                    "params": {"name": "exit", "_meta": {"threadId": "test"}},
                },
                codex_tool.request,
            )
        finally:
            worker.join(3)
    assert received == [{"op": "exit", "thread": "test"}]
    assert (
        reply
        and reply["result"]["isError"]
        and "outcome unknown" in reply["result"]["content"][0]["text"]
    )


def test_malformed_mcp_input_does_not_consume_next_valid_request() -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-m", "slimemold.codex_tool"],
        input='bad\n[]\n{"jsonrpc":"2.0","id":1,"method":"ping"}\n',
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    parse, invalid, ping = map(json.loads, result.stdout.splitlines())
    assert [parse["error"]["code"], invalid["error"]["code"]] == [-32700, -32600]
    assert ping["result"] == {}


def test_wrapper_only_stop_requests_owned_child_shutdown_once() -> None:
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"]) as child:
        stop = Mock(side_effect=child.terminate)
        with forward_stop(stop):
            signal.raise_signal(signal.SIGTERM)
            signal.raise_signal(signal.SIGHUP)
            assert child.wait(timeout=3) == -signal.SIGTERM
        stop.assert_called_once_with()


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin process event queue")
def test_idle_owner_wakes_on_child_exit_without_socket_traffic() -> None:
    with subprocess.Popen(["/bin/sleep", ".05"]) as child, closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        assert readable(child, sock) == []
        assert child.wait(timeout=2) == 0


def test_exit_watch_refuses_without_darwin_process_events(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    with (
        pytest.raises(ValueError, match="unsupported platform for process exit watch"),
        watch_exits((os.getpid(),)),
    ):
        pass


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin process event queue")
def test_exit_watch_notices_a_fixture_child_before_it_is_reaped() -> None:
    with subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as child:
        assert child.stdin is not None
        with watch_exits((child.pid,)) as exited:
            assert not exited()
            child.stdin.close()
            deadline = time.monotonic() + 2
            while not exited() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert exited()
        assert child.wait(timeout=2) == 0
