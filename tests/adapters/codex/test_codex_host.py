import ctypes
import io
import json
import os
import select
import signal
import socket
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager, nullcontext, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from slimemold.adapters.codex import codex_host as host
from slimemold.adapters.codex import codex_tool, codex_transport
from slimemold.adapters.codex.codex_dispatch import DispatchHost
from slimemold.adapters.codex.codex_exit import (
    CodexGeneration,
    UncertainGeneration,
    capture,
    teardown_complete,
)
from slimemold.adapters.codex.codex_pane import pane_root
from slimemold.adapters.codex.codex_tool import respond
from slimemold.adapters.codex.codex_transport import control_path, native_tool, paired_pipes
from slimemold.cli import main
from slimemold.runtime import darwin_proc
from slimemold.runtime.self_exit import Process
from slimemold.sessions import terminal
from slimemold.spores.attempt_start import ROOTS, STARTS
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction

STAMP = datetime(2026, 1, 1, tzinfo=UTC)
REMOTE = Path("/fixture/codex-a-42.sock")
TARGET = "-S /fixture/tmux a:%3"


def family() -> dict[int, Process]:
    return {
        p: Process(parent, STAMP, exe)
        for p, parent, exe in [
            (1, 0, "init"),
            (10, 1, "pane"),
            (os.getpid(), 10, "server host"),
            (42, os.getpid(), "codex"),
            (50, 42, "tool"),
            (20, 10, "terminal host"),
            (21, 20, "codex"),
            (60, 1, "unrelated"),
        ]
    }


@pytest.fixture
def launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> host.Launch:
    db = tmp_path / "bellhop/bellhop.sqlite"
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript(
            "CREATE TABLE meta(key,value);INSERT INTO meta VALUES('schema_version','3');"
            "CREATE TABLE bindings(agent,harness,state,session_id,pid,app_server_pid,app_server_socket,process_started_at,tmux_target,detail);"
        )
        conn.execute(
            "INSERT INTO bindings VALUES('a','codex','live','root',NULL,42,?,?,?,NULL)",
            (str(REMOTE), STAMP.isoformat(), TARGET),
        )
    table = family()
    child = Mock(spec=subprocess.Popen, pid=42, returncode=None)
    child.poll.return_value = None
    monkeypatch.setattr(host, "processes", lambda: table)
    monkeypatch.setattr("slimemold.adapters.codex.codex_exit.processes", lambda: table)
    monkeypatch.setattr(host, "pane_root", lambda *_: 10)
    monkeypatch.setattr(host, "connected_terminal", lambda p, s: p == 21 and s == 42)
    monkeypatch.setattr(host, "readable", lambda child, *streams, **_: list(streams))
    monkeypatch.setattr(host, "accept_pinned_shutdown", pytest.fail)
    monkeypatch.setattr("slimemold.adapters.codex.codex_exit.paired_terminal", lambda *_: 21)
    monkeypatch.setattr(host, "native_tool", lambda p, s: p == 50 and s == 42)
    return host.Launch(child, REMOTE, db, {"XDG_STATE_HOME": str(tmp_path)}, permanent_origin=True)


@contextmanager
def registered(launch: host.Launch, patch: pytest.MonkeyPatch) -> Iterator[socket.socket]:
    ui, peer = socket.socketpair()
    with ui, peer:
        ui.settimeout(2)
        patch.setattr(host, "peer_pid", lambda _: 20)
        launch.register(peer, 21)
        assert ui.recv(128) == b"paired\n"
        patch.setattr(host, "peer_pid", lambda _: 50)
        yield ui


@pytest.mark.parametrize("store_exists", [False, True])
def test_owned_root_can_drain_once(
    launch: host.Launch, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, store_exists: bool
) -> None:
    directory = tmp_path / "slimemold/clock"
    launch.dispatch = DispatchHost(directory, ("a", "codex", "00000042"))
    if store_exists:
        record_request(directory, Request("project", "task", "lead", "profile", "fixture"))
    tool, peer = socket.socketpair()
    with tool, peer, registered(launch, monkeypatch):
        tool.settimeout(2)
        assert launch.verified_session() is None
        for _ in range(2):
            launch.request(peer, "root")
            assert json.loads(tool.recv(128)) == {"status": "requested"}
            assert launch.verified_session() == "root"
        assert isinstance(launch.child, Mock)
        launch.child.send_signal.assert_called_once_with(signal.SIGHUP)


@pytest.mark.parametrize(
    "changed", ["thread", "receiver", "binding", "worker", "terminal", "disconnected"]
)
def test_uncertain_generation_does_not_signal(
    launch: host.Launch, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    client, peer = socket.socketpair()
    with client, peer, registered(launch, monkeypatch) as ui:
        thread = "different" if changed == "thread" else "root"
        if changed == "binding":
            with closing(sqlite3.connect(launch.db)) as db, db:
                db.execute("UPDATE bindings SET app_server_socket='/another.sock'")
        if changed == "receiver":
            monkeypatch.setattr(host, "native_tool", lambda *_: False)
        if changed == "worker":
            monkeypatch.setattr(host, "peer_pid", lambda _: 60)
        if changed == "terminal":
            monkeypatch.setattr(host, "pane_root", lambda *_: 60)
        if changed == "disconnected":
            ui.close()
        with pytest.raises(ValueError):
            launch.request(peer, thread)
        assert isinstance(launch.child, Mock)
        launch.child.send_signal.assert_not_called()


def test_server_child_cannot_pose_as_terminal(
    launch: host.Launch, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = socket.socketpair()
    with a, b:
        monkeypatch.setattr(host, "peer_pid", lambda _: 42)
        with pytest.raises(ValueError, match="does not belong"):
            launch.register(a, 50)
        assert launch.terminal is None


def nameless(*pids: int) -> dict[int, Process]:
    table = family()
    return table | {pid: Process(table[pid].parent, STAMP, "") for pid in pids}


def test_a_terminal_and_server_without_a_command_are_not_a_pair(
    launch: host.Launch, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = nameless(21, 42)
    monkeypatch.setattr(host, "processes", lambda: table)
    monkeypatch.setattr(host, "peer_pid", lambda _: 20)
    a, b = socket.socketpair()
    with a, b:
        with pytest.raises(ValueError, match="does not belong"):
            launch.register(a, 21)
        assert launch.terminal is None


@pytest.mark.parametrize("terminal", [21, None], ids=["registered", "fallback"])
def test_a_generation_needs_the_command_of_its_server(
    launch: host.Launch, monkeypatch: pytest.MonkeyPatch, terminal: int | None
) -> None:
    exits = "slimemold.adapters.codex.codex_exit"
    monkeypatch.setattr(f"{exits}.pane_root", lambda *_: 10)
    monkeypatch.setattr(f"{exits}.paired_terminal", lambda *_: terminal)
    unrelated = nameless(60)
    monkeypatch.setattr(f"{exits}.processes", lambda: unrelated)
    assert capture(launch.env, "a", "root").terminal == 21
    table = nameless(21, 42)
    monkeypatch.setattr(f"{exits}.processes", lambda: table)
    with pytest.raises(UncertainGeneration):
        capture(launch.env, "a", "root")


@pytest.mark.parametrize(
    ("code", "requested", "expected"), [(0, True, b"drained\n"), (1, True, b""), (0, False, b"")]
)
def test_terminal_notification_requires_requested_clean_exit(
    launch: host.Launch,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    requested: bool,
    expected: bytes,
) -> None:
    assert isinstance(launch.child, Mock)
    with socket.socket(socket.AF_UNIX) as listener, registered(launch, monkeypatch) as ui:
        if requested:
            a, b = socket.socketpair()
            with a, b:
                launch.request(a, "root")
        launch.child.poll.return_value = code
        launch.child.returncode = code
        assert launch.serve(listener) == code
        assert ui.recv(128) == expected


@pytest.mark.parametrize("thread", ["root", "foreign"])
def test_owner_protocol_acks_only_the_bound_native_request(
    launch: host.Launch, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, thread: str
) -> None:
    monkeypatch.chdir(tmp_path)
    channel = Path("control")
    assert isinstance(launch.child, Mock)
    results = iter([None, None, 0] if thread == "root" else [None, 0])

    def poll() -> int | None:
        launch.child.returncode = next(results)
        return launch.child.returncode

    launch.child.poll.side_effect = poll
    with (
        host.control_listener(channel) as listener,
        registered(launch, monkeypatch) as ui,
        socket.socket(socket.AF_UNIX) as client,
    ):
        client.settimeout(2)
        client.connect(str(channel))
        client.sendall(json.dumps({"op": "exit", "thread": thread}).encode() + b"\n")
        assert launch.serve(listener) == 0
        if thread == "root":
            assert json.loads(client.recv(128)) == {"status": "requested"}
            assert ui.recv(128) == b"drained\n"
        else:
            launch.child.send_signal.assert_not_called()
            assert json.loads(client.recv(128)) == {"status": "refused"}
            assert ui.recv(128) == b""
    assert not channel.exists()


def test_control_frame_has_one_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0.0

    def trickle(_size: int) -> bytes:
        nonlocal now
        now += 1.1
        return b"{"

    conn = Mock(spec=socket.socket)
    conn.recv.side_effect = trickle
    monkeypatch.setattr(host, "time", SimpleNamespace(monotonic=lambda: now))
    with pytest.raises(TimeoutError):
        host.control_message(conn)
    assert conn.recv.call_count == 2


def test_channel_cleanup_preserves_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    channel = Path("control")
    with host.control_listener(channel):
        channel.rename("first")
        channel.write_text("replacement")
    assert channel.read_text() == "replacement"


@pytest.mark.parametrize("same_owner", [False, True])
def test_pair_checks_owner_and_preserves_coalesced_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_owner: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(host, "parent_pid", lambda _: os.getpid() if same_owner else 17)
    monkeypatch.setattr(host, "peer_pid", lambda _: os.getpid())
    monkeypatch.setattr(host, "peer_addresses", lambda *_, **__: ["0xaa", "0xbb"])
    received: list[bytes] = []
    with socket.socket(socket.AF_UNIX) as probe, socket.socket(socket.AF_UNIX) as control:
        probe.bind("server")
        probe.listen()
        control.bind("control")
        control.listen()
        control.settimeout(3)

        def answer() -> None:
            conn, _ = control.accept()
            with conn, conn.makefile("rb") as reader:
                conn.settimeout(2)
                received.append(reader.readline(256))
                if received[-1]:
                    conn.sendall(b"paired\ndrained\n")

        worker = Thread(target=answer, daemon=True)
        worker.start()
        try:
            if same_owner:
                with (
                    host.pair(Mock(pid=42), Path("server"), Path("control")) as stream,
                    stream.makefile("rb") as reader,
                ):
                    assert reader.readline(128) == b"drained\n"
            else:
                with pytest.raises(ValueError, match="different launch owners"):
                    host.pair(Mock(pid=42), Path("server"), Path("control"))
        finally:
            worker.join(4)
    if same_owner:
        assert json.loads(received[0]) == {"op": "terminal", "child": 42, "peers": ["0xaa", "0xbb"]}
    else:
        assert received == [b""]


def test_transport_requires_both_distinct_pipe_peers() -> None:
    worker = [{"t": "PIPE", "f": "0", "n": "->0xaa"}, {"t": "PIPE", "f": "1", "n": "->0xbb"}]
    server = [{"t": "PIPE", "d": "0xaa"}, {"t": "PIPE", "d": "0xbb"}]
    assert paired_pipes(worker, server)
    assert not paired_pipes(worker, server[:1])
    assert not paired_pipes([worker[0], {**worker[1], "n": "->0xaa"}], server)
    assert not paired_pipes([{**worker[0], "t": "REG"}, worker[1]], server)


@pytest.mark.parametrize(
    ("command", "images", "pipes", "expected"),
    [
        ("/venv/python -I -m slimemold.codex_tool", (None, None), True, True),
        (
            "/framework/Python -I -m slimemold.codex_tool",
            ("/framework/Python", "/framework/Python"),
            True,
            True,
        ),
        ("/framework/Python -I -m slimemold.codex_tool", (None, "/framework/Python"), True, False),
        ("/framework/Python -I -m slimemold.codex_tool", ("/framework/Python", None), True, False),
        (
            "/framework/Python -I -m slimemold.codex_tool",
            ("/framework/Python", "/other/Python"),
            True,
            False,
        ),
        (
            "/framework/Python -I -m slimemold.codex_tool extra",
            ("/framework/Python", "/framework/Python"),
            True,
            False,
        ),
        (
            "/framework/Python -I -m slimemold.codex_tool",
            ("/framework/Python", "/framework/Python"),
            False,
            False,
        ),
    ],
)
def test_native_tool_requires_exact_command_and_image(
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    images: tuple[str | None, str | None],
    pipes: bool,
    expected: bool,
) -> None:
    monkeypatch.setattr(
        codex_transport,
        "tool_command",
        lambda: ["/venv/python", "-I", "-m", "slimemold.codex_tool"],
    )
    monkeypatch.setattr(darwin_proc, "process_argv", lambda _pid: tuple(command.split()))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=command))
    monkeypatch.setattr(
        codex_transport,
        "executable_image",
        lambda pid: images[0] if pid == os.getpid() else images[1],
    )
    monkeypatch.setattr(codex_transport, "files", lambda *a, **k: [])
    monkeypatch.setattr(codex_transport, "paired_pipes", lambda *_: pipes)
    assert native_tool(123456, 123457) is expected


def test_native_tool_refuses_invalid_darwin_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        darwin_proc,
        "process_argv",
        Mock(side_effect=ValueError("truncated argument vector")),
    )
    assert native_tool(123456, 123457) is False


def test_native_tool_uses_ps_off_darwin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        codex_transport,
        "tool_command",
        lambda: ["/venv/python", "-I", "-m", "slimemold.codex_tool"],
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout="/venv/python -I -m slimemold.codex_tool"),
    )
    monkeypatch.setattr(codex_transport, "files", lambda *a, **k: [])
    monkeypatch.setattr(codex_transport, "paired_pipes", lambda *_: True)
    assert native_tool(123456, 123457) is True


@pytest.mark.parametrize(
    ("raw", "length", "expected"),
    [
        (b"/framework/Python", 17, "/framework/Python"),
        (b"/framework/Python", 0, None),
        (b"/framework/Python", 16, None),
        (b"/" + b"x" * 4094, 4095, None),
        (b"relative", 8, None),
        (b"/invalid\xff", 9, None),
    ],
)
def test_executable_image_rejects_invalid_os_results(
    monkeypatch: pytest.MonkeyPatch, raw: bytes, length: int, expected: str | None
) -> None:
    def pidpath(pid: int, buffer: ctypes.Array[ctypes.c_char], size: int) -> int:
        assert pid == 123 and size == 4096
        ctypes.memmove(buffer, raw, len(raw))
        return length

    monkeypatch.setattr(
        ctypes, "CDLL", lambda _: SimpleNamespace(proc_pidpath=Mock(side_effect=pidpath))
    )
    assert codex_transport.executable_image(123) == expected


def test_executable_image_refuses_unavailable_api(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(_: str) -> object:
        raise OSError("unavailable")

    monkeypatch.setattr(ctypes, "CDLL", unavailable)
    assert codex_transport.executable_image(123) is None


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin pipe endpoints")
def test_native_tool_requires_real_pipes_to_expected_parent(tmp_path: Path) -> None:
    cmd = [sys.executable, "-I", "-m", "slimemold.codex_tool"]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as tool:
        assert tool.stdin and tool.stdout
        try:
            tool.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
            tool.stdin.flush()
            ready, _, _ = select.select([tool.stdout], [], [], 5)
            assert ready, "Codex tool did not answer ping"
            reply = os.read(tool.stdout.fileno(), 1024)
            assert reply, "Codex tool closed stdout before answering ping"
            assert json.loads(reply) == {"jsonrpc": "2.0", "id": 1, "result": {}}
            if sysconfig.get_config_var("PYTHONFRAMEWORK"):
                image = codex_transport.executable_image(os.getpid())
                assert image and codex_transport.executable_image(tool.pid) == image
                observed = subprocess.run(
                    ["/bin/ps", "-ww", "-p", str(tool.pid), "-o", "command="],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=2,
                ).stdout.strip()
                assert observed == " ".join([image, *cmd[1:]])
            assert native_tool(tool.pid, os.getpid())
            assert not native_tool(tool.pid, tool.pid)
        finally:
            tool.kill()
    with (
        (tmp_path / "file").open("w") as file,
        subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=file) as tool,
    ):
        assert tool.stdin
        try:
            assert not native_tool(tool.pid, os.getpid())
        finally:
            tool.stdin.close()


def test_tool_negotiates_and_only_accepts_native_thread_metadata() -> None:
    deliver = Mock(return_value="requested")
    hello = respond(
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}, deliver
    )
    assert hello and hello["result"]["protocolVersion"] == "2025-03-26"
    listed = respond({"id": 2, "method": "tools/list"}, deliver)
    assert listed and [t["name"] for t in listed["result"]["tools"]] == ["exit"]
    assert respond({"method": "notifications/initialized"}, deliver) is None
    for args, meta, failed in [
        ({}, {}, True),
        ({"target": "root"}, {"threadId": "root"}, True),
        ({}, {"threadId": "root"}, False),
    ]:
        reply = respond(
            {
                "id": 3,
                "method": "tools/call",
                "params": {"name": "exit", "arguments": args, "_meta": meta},
            },
            deliver,
        )
        assert reply and reply["result"]["isError"] == failed
    deliver.assert_called_once_with("root")


@pytest.mark.parametrize("same_owner", [True, False])
def test_native_tool_checks_owner_before_sending_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_owner: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SLIMEMOLD_CODEX_CHANNEL", "request.sock")
    monkeypatch.setattr(codex_tool, "parent_pid", lambda _: 17)
    received: list[bytes] = []
    monkeypatch.setattr(codex_tool, "peer_pid", lambda _: 17 if same_owner else 19)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind("request.sock")
        listener.listen(1)
        listener.settimeout(3)

        def answer() -> None:
            conn, _ = listener.accept()
            with conn, conn.makefile("rb") as stream:
                request = stream.readline(1024)
                received.append(request)
                if request and json.loads(request) == {"op": "exit", "thread": "root"}:
                    conn.sendall(b'{"status":"requested"}\n')

        worker = Thread(target=answer, daemon=True)
        worker.start()
        try:
            if same_owner:
                assert codex_tool.request("root") == "slimemold exit: requested"
            else:
                with pytest.raises(ValueError, match="launcher"):
                    codex_tool.request("root")
        finally:
            worker.join(4)
    if not same_owner:
        assert received == [b""]


def test_generation_requires_both_processes_and_original_pane_gone(
    launch: host.Launch, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("slimemold.adapters.codex.codex_exit.pane_root", lambda *_: 10)
    generation = capture(launch.env, "a", "root")
    stamp = STAMP.isoformat()
    monkeypatch.setattr("slimemold.adapters.codex.codex_exit.pid_gone", lambda _: True)
    assert generation == CodexGeneration(42, TARGET, 10, 21, stamp, stamp, stamp)
    monkeypatch.setattr("slimemold.adapters.codex.codex_exit.inventory", lambda *_: {"%3": 10})
    monkeypatch.setattr(
        "slimemold.adapters.codex.codex_exit.processes", lambda: {21: Process(1, STAMP, "codex")}
    )
    assert not teardown_complete(launch.env, generation)
    monkeypatch.setattr("slimemold.adapters.codex.codex_exit.processes", dict)
    assert not teardown_complete(launch.env, generation)
    monkeypatch.setattr("slimemold.adapters.codex.codex_exit.inventory", lambda *_: {})
    assert teardown_complete(launch.env, generation)
    monkeypatch.setattr("slimemold.adapters.codex.codex_exit.inventory", lambda *_: {"%3": 10})
    monkeypatch.setattr(
        "slimemold.adapters.codex.codex_exit.processes",
        lambda: {p: Process(1, STAMP.replace(year=2027), "new") for p in (10, 21, 42)},
    )
    assert teardown_complete(launch.env, generation)


@pytest.mark.parametrize(
    ("stdout", "err", "code", "answer"),
    [
        ("%3 91\n%8 200\n", "", 0, 91),
        ("%2 12\n", "", 0, None),
        ("", "no server running on /fixture/tmux\n", 1, None),
    ],
)
def test_exact_tmux_server_and_pane(
    monkeypatch: pytest.MonkeyPatch, stdout: str, err: str, code: int, answer: int | None
) -> None:
    mock = Mock(return_value=subprocess.CompletedProcess([], code, stdout, err))
    monkeypatch.setattr(subprocess, "run", mock)
    assert pane_root(TARGET, {}) == answer
    assert mock.call_args.args[0][:3] == ["tmux", "-S", "/fixture/tmux"]


@pytest.mark.parametrize(
    "target", ["-S /fixture/tmux test:1", "-S relative a:%3", "test:%3", "-S /t a:%2 extra"]
)
def test_uncertain_pane_target_is_not_absence(target: str) -> None:
    with pytest.raises(ValueError):
        pane_root(target, {})


def test_a_drained_server_hands_its_verified_thread_to_the_launch_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = MagicMock(spec=subprocess.Popen, pid=42, returncode=None)
    child.__enter__.return_value = child
    noted: list[tuple[str, str | None]] = []

    def serve(launch: host.Launch, _: object) -> int:
        launch.draining = Mock(session="root")
        child.returncode = 0
        return 0

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("SLIMEMOLD_LAUNCH_AGENT", "alder")
    monkeypatch.setenv("SLIMEMOLD_LAUNCH_ID", "1" * 8)
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(host, "control_listener", lambda _: nullcontext())
    monkeypatch.setattr(host.Launch, "serve", serve)
    monkeypatch.setattr(
        "slimemold.runtime.launch_records.notify",
        lambda action, member, _: noted.append((action, member.session)),
    )
    args = ["app-server", "--listen", f"unix://{REMOTE}"]
    assert host.run_server("codex", args, REMOTE, tmp_path / "channel") == 0
    assert noted == [("start", None), ("end", "root")]


def test_server_launch_keeps_original_codex_args_and_scopes_tool_to_channel(tmp_path: Path) -> None:
    args = ["-c", "model=example", "app-server", "--listen", f"unix://{tmp_path}/fixture.sock"]
    role, path = host.endpoint(args)
    assert role == "server" and path == tmp_path / "fixture.sock"
    channel = control_path(tmp_path / "codex-a.sock")
    assert channel != control_path(tmp_path / "codex-b.sock")
    built = host.server_args(args, channel)
    assert built[:3] == ["codex", "-c", "model=example"] and built[-3:] == args[-3:]
    assert "mcp_servers.slimemold.env.SLIMEMOLD_CODEX_CHANNEL=" + json.dumps(str(channel)) in built
    assert host.endpoint(["--remote", args[-1], "hello"]) == ("terminal", path)
    assert host.endpoint(["--remote", args[-1], "--", "hello"]) == ("terminal", path)
    assert host.endpoint(["-c", "model=example", "--remote", args[-1], "hello"]) == (
        "terminal",
        path,
    )
    with pytest.raises(ValueError):
        host.endpoint(["--remote", "tcp://localhost:80"])


@pytest.mark.parametrize(
    "options",
    [
        [host.HOOK_TRUST],
        ["-c", "model=example", host.HOOK_TRUST],
        [host.HOOK_TRUST, "--config", "model=example"],
    ],
)
def test_terminal_launch_accepts_the_hook_trust_bypass(options: list[str]) -> None:
    args = [*options, "--remote", "unix:///run/fixture.sock", "hello"]
    assert host.endpoint(args) == ("terminal", Path("/run/fixture.sock"))


@pytest.mark.parametrize(
    "args",
    [
        [host.HOOK_TRUST, "app-server", "--listen", "unix:///run/fixture.sock"],
        ["-c", "--remote", "unix:///run/fixture.sock"],
        ["--full-auto", "--remote", "unix:///run/fixture.sock"],
    ],
)
def test_other_launch_options_are_refused(args: list[str]) -> None:
    with pytest.raises(ValueError, match="unrecognized Codex launch options"):
        host.endpoint(args)


def test_terminal_passes_the_hook_trust_bypass_to_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = tmp_path / "argv"
    codex = tmp_path / "codex"
    codex.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {seen}\n')
    codex.chmod(0o755)
    monkeypatch.setattr(host, "pair", lambda *_: (_ for _ in ()).throw(OSError("no server")))
    args = [host.HOOK_TRUST, "--remote", "unix:///run/fixture.sock", "hello"]
    assert host.run_terminal(str(codex), args, Path("/run/fixture.sock"), tmp_path / "c") == 0
    assert seen.read_text().splitlines() == args


@pytest.mark.parametrize(
    ("message", "stops"), [(b"drained\n", True), (b"", False), (b"anything else\n", False)]
)
def test_terminal_owner_acts_on_paired_clean_exit_only(
    monkeypatch: pytest.MonkeyPatch, message: bytes, stops: bool
) -> None:
    a, b = socket.socketpair()
    child = Mock()
    child.poll.return_value = None
    child.wait.return_value = 0
    popen = Mock()
    popen.__enter__ = Mock(return_value=child)
    popen.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(subprocess, "Popen", lambda *_, **__: popen)
    monkeypatch.setattr(host, "pair", lambda *_: a)
    monkeypatch.setattr(host, "readable", lambda child, *streams: list(streams))
    with b:
        b.sendall(message)
        b.shutdown(socket.SHUT_WR)
        assert host.run_terminal("codex", ["--remote", "unix:///a"], Path("/a"), Path("/b")) == 0
    if stops:
        child.terminate.assert_called_once_with()
    else:
        child.terminate.assert_not_called()


def test_poll_session_records_only_first_verified_permanent_thread(launch: host.Launch) -> None:
    seen: list[str] = []
    launch.agent = "a"
    launch.on_session = seen.append
    launch.poll_session()
    launch.poll_session()
    with closing(sqlite3.connect(launch.db)) as db, db:
        db.execute("UPDATE bindings SET session_id='second-thread' WHERE agent='a'")
    launch.poll_session()
    assert seen == ["root"]


@pytest.mark.parametrize(
    "breach",
    [
        "wrong_agent",
        "wrong_harness",
        "starting",
        "failed",
        "wrong_socket",
        "wrong_pid",
        "wrong_start",
        "wrong_parent",
        "duplicate_session_id",
        "foreign_pane",
        "missing_pane",
        "dispatched",
        "invalid_session_id",
    ],
)
def test_poll_session_refuses_unverified_or_foreign_bindings(
    launch: host.Launch, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, breach: str
) -> None:
    seen: list[str] = []
    launch.agent = "a"
    launch.on_session = seen.append
    with closing(sqlite3.connect(launch.db)) as db, db:
        if breach == "wrong_agent":
            db.execute("UPDATE bindings SET agent='other' WHERE agent='a'")
        elif breach == "wrong_harness":
            db.execute("UPDATE bindings SET harness='claude' WHERE agent='a'")
        elif breach in ("starting", "failed"):
            db.execute("UPDATE bindings SET state=? WHERE agent='a'", (breach,))
        elif breach == "wrong_socket":
            db.execute("UPDATE bindings SET app_server_socket='/other.sock' WHERE agent='a'")
        elif breach == "wrong_pid":
            db.execute("UPDATE bindings SET app_server_pid=60 WHERE agent='a'")
        elif breach == "wrong_start":
            db.execute(
                "UPDATE bindings SET process_started_at='2025-01-01T00:00:00+00:00' WHERE agent='a'"
            )
        elif breach == "duplicate_session_id":
            db.execute(
                "INSERT INTO bindings VALUES('b','codex','live','root',NULL,99,'/b.sock',?,?,NULL)",
                (STAMP.isoformat(), TARGET),
            )
        elif breach == "invalid_session_id":
            db.execute("UPDATE bindings SET session_id='../bad' WHERE agent='a'")
    if breach == "wrong_parent":
        monkeypatch.setattr(
            host,
            "processes",
            lambda: {
                1: Process(0, STAMP, "init"),
                10: Process(1, STAMP, "pane"),
                os.getpid(): Process(10, STAMP, "server host"),
                42: Process(60, STAMP, "codex"),
                60: Process(1, STAMP, "other host"),
            },
        )
    elif breach == "foreign_pane":
        monkeypatch.setattr(host, "pane_root", lambda *_: 60)
    elif breach == "missing_pane":
        monkeypatch.setattr(host, "pane_root", lambda *_: None)
    elif breach == "dispatched":
        launch.permanent_origin = False
        launch.dispatch = DispatchHost(tmp_path / "clock", ("a", "codex", "00000042"))

    launch.poll_session()
    assert seen == []


def test_poll_session_skips_ps_and_tmux_without_matching_live_binding(
    launch: host.Launch, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch.agent = "a"
    launch.on_session = pytest.fail
    with closing(sqlite3.connect(launch.db)) as db, db:
        db.execute("UPDATE bindings SET state='starting' WHERE agent='a'")
    monkeypatch.setattr(host, "processes", pytest.fail)
    monkeypatch.setattr(host, "pane_root", pytest.fail)
    launch.poll_session()


def wait_until(check: Callable[[], object], *, timeout: float = 5) -> object:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.02)
    return check()


def recorded_live_thread() -> bool:
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["sessions", "--recorded", "--json"]) == 0
    rows = json.loads(output.getvalue())["sessions"]
    return any(row["session_id"] == "thread-e2e" and row["running"] is True for row in rows)


def set_permanent_origin(monkeypatch: pytest.MonkeyPatch, permanent: bool) -> None:
    if permanent:
        monkeypatch.setenv("SLIMEMOLD_CODEX_PERMANENT", "1")
    else:
        monkeypatch.delenv("SLIMEMOLD_CODEX_PERMANENT", raising=False)


@pytest.mark.parametrize("existing_store,permanent", [(False, True), (True, True), (False, False)])
def test_run_server_records_binding_inserted_after_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_store: bool, permanent: bool
) -> None:
    db = tmp_path / "bellhop/bellhop.sqlite"
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript(
            "CREATE TABLE meta(key,value);INSERT INTO meta VALUES('schema_version','3');"
            "CREATE TABLE bindings(agent,harness,state,session_id,pid,app_server_pid,app_server_socket,process_started_at,tmux_target,detail);"
        )
    server = tmp_path / "codex"
    server.write_text('#!/bin/sh\n[ -z "${SLIMEMOLD_CODEX_PERMANENT+x}" ] || exit 9\nsleep 10\n')
    server.chmod(0o755)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("SLIMEMOLD_LAUNCH_AGENT", "cedar")
    monkeypatch.setenv("SLIMEMOLD_LAUNCH_ID", "deadbeef")
    set_permanent_origin(monkeypatch, permanent)
    monkeypatch.setattr(host, "pane_root", lambda *_: os.getpid())
    monkeypatch.setattr(host, "SHUTDOWN_POLL", 0.05)

    if existing_store:
        record_request(
            tmp_path / "slimemold/clock", Request("project", "task", "lead", "profile", "fixture")
        )
    launches = tmp_path / "slimemold/clock/launches"
    observed: list[tuple[Path, str | None]] = []
    listed: list[bool] = []
    monkeypatch.setattr(
        terminal,
        "command",
        lambda args: subprocess.CompletedProcess(
            args, 0, json.dumps({"protocol": 1, "sessions": [], "problems": []}), ""
        ),
    )

    with tempfile.TemporaryDirectory(prefix="codex-host-", dir="/tmp") as socket_dir:
        sockets = Path(socket_dir)
        endpoint, channel = sockets / "codex-cedar-deadbeef.sock", sockets / "control.sock"
        args = ["app-server", "--listen", f"unix://{endpoint}"]

        def drive() -> None:
            member_file = wait_until(
                lambda: (
                    next(launches.glob("cedar.deadbeef.codex-server.*.json"), None)
                    if launches.exists()
                    else None
                )
            )
            assert isinstance(member_file, Path)
            started = json.loads(member_file.read_text())
            child_pid = started["child"]["pid"]
            child_stamp = datetime.fromtimestamp(started["child"]["started_at"], UTC).isoformat()
            try:
                with closing(sqlite3.connect(db)) as conn, conn:
                    conn.execute(
                        "INSERT INTO bindings VALUES('cedar','codex','live','thread-e2e',NULL,?,?,?,'fixture',NULL)",
                        (child_pid, str(endpoint), child_stamp),
                    )
                wait_until(
                    lambda: json.loads(member_file.read_text()).get("session_id") == "thread-e2e",
                    timeout=5 if permanent else 1,
                )
                observed.append(
                    (member_file, json.loads(member_file.read_text()).get("session_id"))
                )
                listed.append(recorded_live_thread())
            finally:
                os.kill(child_pid, signal.SIGTERM)

        driver = Thread(target=drive)
        driver.start()
        code = host.run_server(str(server), args, endpoint, channel)
        driver.join(timeout=5)

    assert not driver.is_alive() and code == -signal.SIGTERM
    expected = "thread-e2e" if permanent else None
    assert len(observed) == 1 and observed[0][1] == expected
    assert listed == [permanent]
    member_file = observed[0][0]
    assert wait_until(lambda: json.loads(member_file.read_text()).get("ended_at") is not None)
    final = json.loads(member_file.read_text())
    assert (final["session_id"], final["ended_at"] is not None) == (expected, True)


def test_tracked_dispatch_does_not_record_through_permanent_path(
    launch: host.Launch, tmp_path: Path
) -> None:
    directory = tmp_path / "clock"
    receipt = record_request(directory, Request("project", "task", "lead", "profile", "fixture"))
    attempt = begin_attempt(directory, receipt).id
    with transaction(directory, initialize=False) as db:
        db.execute(STARTS)
        db.execute(ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?, ?, ?, ?)", (attempt, "a", "codex", attempt[:8])
        )
    launch.dispatch = DispatchHost(directory, ("a", "codex", attempt[:8]))
    launch.agent = "a"
    seen: list[str] = []
    launch.on_session = seen.append
    launch.poll_session()
    assert seen == []


@pytest.mark.parametrize("damage", ["unknown_origin", "incomplete"])
def test_unavailable_dispatch_evidence_does_not_record(
    launch: host.Launch, tmp_path: Path, damage: str
) -> None:
    directory = tmp_path / "clock"
    if damage == "unknown_origin":
        launch.permanent_origin = False
    if damage == "incomplete":
        record_request(directory, Request("project", "task", "lead", "profile", "fixture"))
        with transaction(directory, initialize=False) as db:
            db.execute(STARTS)
    launch.dispatch = DispatchHost(directory, ("a", "codex", "00000042"))
    launch.agent = "a"
    seen: list[str] = []
    launch.on_session = seen.append
    launch.poll_session()
    assert seen == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (["0xaa"], frozenset({"0xaa"})),
        (["0xAA", "0xaa", "0x01"], frozenset({"0xAA", "0xaa", "0x01"})),
        ([], None),
        (None, None),
        ("0xaa", None),
        ({"peers": ["0xaa"]}, None),
        (["->0xaa"], None),
        (["0xzz"], None),
        ([123], None),
    ],
)
def test_valid_peers_checks_nonempty_hex_addresses(
    raw: object, expected: frozenset[str] | None
) -> None:
    assert codex_transport.valid_peers(raw) == expected


def test_peer_and_socket_addresses_parse_lsof_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    timeouts: list[float] = []

    def fake_files(
        pid: int, fields: str, *selection: str, timeout: float = 2
    ) -> list[dict[str, str]]:
        timeouts.append(timeout)
        assert selection == ("-U",)
        if pid == 21 and fields == "ftn":
            return [
                {"f": "3", "t": "unix", "n": "->0xbb"},
                {"f": "4", "t": "unix", "n": "->0xaa"},
                {"f": "5", "t": "unix", "n": "->0xaa"},
                {"f": "6", "t": "unix", "n": "/fixture/server.sock"},
                {"f": "7", "t": "unix", "n": "->bad"},
                {"f": "8", "t": "REG", "n": "->0xcc"},
            ]
        if pid == 42 and fields == "ftd":
            return [
                {"f": "3", "t": "unix", "d": "0xbb"},
                {"f": "4", "t": "unix"},
                {"f": "5", "t": "PIPE", "d": "0xdd"},
            ]
        return []

    monkeypatch.setattr(codex_transport, "files", fake_files)
    assert codex_transport.peer_addresses(21, timeout=0.5) == ["0xaa", "0xbb"]
    assert codex_transport.socket_addresses(42, timeout=0.4) == {"0xbb"}
    assert codex_transport.connected_terminal(21, 42, remaining=lambda: 0.7) is True
    assert codex_transport.connected_terminal(99, 42, remaining=lambda: 0.3) is False
    assert timeouts == [0.5, 0.4, 0.7, 0.7, 0.3]


def _send_control(launch: host.Launch, payload: Mapping[str, object]) -> bytes:
    with tempfile.TemporaryDirectory(prefix="codex-ctl-", dir="/tmp") as socket_dir:
        channel = Path(socket_dir) / "control.sock"
        with host.control_listener(channel) as listener, socket.socket(socket.AF_UNIX) as client:
            client.settimeout(2)
            client.connect(str(channel))
            client.sendall(json.dumps(payload).encode() + b"\n")
            launch.serve_connection(listener)
            return client.recv(128)


def test_serve_connection_registers_matching_peer_addresses(
    launch: host.Launch, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host, "peer_pid", lambda _: 20)
    monkeypatch.setattr(
        host, "socket_addresses", lambda pid: {"0xaa", "0xbb"} if pid == 42 else set()
    )
    monkeypatch.setattr(host, "connected_terminal", pytest.fail)
    try:
        assert (
            _send_control(launch, {"op": "terminal", "child": 21, "peers": ["0xbb"]}) == b"paired\n"
        )
        assert launch.terminal is not None and launch.terminal.child == 21
    finally:
        if launch.terminal is not None:
            launch.terminal.stream.close()


@pytest.mark.parametrize("peers", [["0xff"], [], None, ["->0xaa"], ["bad"]])
def test_serve_connection_refuses_unmatched_or_invalid_peer_addresses(
    launch: host.Launch, monkeypatch: pytest.MonkeyPatch, peers: object
) -> None:
    monkeypatch.setattr(host, "peer_pid", lambda _: 20)
    monkeypatch.setattr(host, "socket_addresses", lambda pid: {"0xaa"} if pid == 42 else set())
    monkeypatch.setattr(host, "connected_terminal", pytest.fail)
    reply = _send_control(launch, {"op": "terminal", "child": 21, "peers": peers})
    assert json.loads(reply) == {"status": "refused"}
    assert launch.terminal is None


@pytest.mark.parametrize("claimed_pid", [42, 60])
def test_serve_connection_refuses_host_lying_about_child_pid(
    launch: host.Launch, monkeypatch: pytest.MonkeyPatch, claimed_pid: int
) -> None:
    monkeypatch.setattr(host, "peer_pid", lambda _: 20)
    monkeypatch.setattr(host, "socket_addresses", lambda pid: {"0xaa"} if pid == 42 else set())
    reply = _send_control(launch, {"op": "terminal", "child": claimed_pid, "peers": ["0xaa"]})
    assert json.loads(reply) == {"status": "refused"}
    assert launch.terminal is None


@pytest.mark.parametrize("legacy_match", [True, False])
def test_serve_connection_without_peers_key_uses_legacy_check(
    launch: host.Launch, monkeypatch: pytest.MonkeyPatch, legacy_match: bool
) -> None:
    monkeypatch.setattr(host, "peer_pid", lambda _: 20)
    legacy = Mock(return_value=legacy_match)
    monkeypatch.setattr(host, "connected_terminal", legacy)
    monkeypatch.setattr(host, "socket_addresses", pytest.fail)
    try:
        reply = _send_control(launch, {"op": "terminal", "child": 21})
        legacy.assert_called_once_with(21, 42)
        if legacy_match:
            assert reply == b"paired\n"
            assert launch.terminal is not None and launch.terminal.child == 21
        else:
            assert json.loads(reply) == {"status": "refused"}
            assert launch.terminal is None
    finally:
        if launch.terminal is not None:
            launch.terminal.stream.close()


@pytest.mark.parametrize("problem", ["empty", "limit"])
def test_pair_refuses_empty_or_oversized_peer_list(
    monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    with tempfile.TemporaryDirectory(prefix="codex-pair-", dir="/tmp") as socket_dir:
        server = Path(socket_dir) / "server.sock"
        control = Path(socket_dir) / "control.sock"
        monkeypatch.setattr(host, "parent_pid", lambda _: os.getpid())
        monkeypatch.setattr(host, "peer_pid", lambda _: os.getpid())
        if problem == "empty":
            peers: list[str] = []
            match = "no connected Unix sockets"
        else:
            overhead = (
                len(json.dumps({"op": "terminal", "child": 42, "peers": ["0x"]}).encode()) + 1
            )
            peers = ["0x" + "a" * (host.CONTROL_LIMIT - overhead)]
            assert (
                len(json.dumps({"op": "terminal", "child": 42, "peers": peers}).encode()) + 1
                == host.CONTROL_LIMIT
            )
            match = "exceeds control limit"
        monkeypatch.setattr(host, "peer_addresses", lambda *_, **__: peers)
        with socket.socket(socket.AF_UNIX) as probe:
            probe.bind(str(server))
            probe.listen()
            with pytest.raises(ValueError, match=match):
                host.pair(Mock(pid=42), server, control)
