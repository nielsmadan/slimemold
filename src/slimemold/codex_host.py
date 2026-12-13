import json
import os
import select
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from slimemold.bindings import binding_db, binding_store
from slimemold.child_io import forward_stop, readable
from slimemold.codex_pane import pane_root
from slimemold.codex_transport import (
    connected_terminal,
    control_path,
    native_tool,
    parent_pid,
    tool_command,
)
from slimemold.launch_records import Kind, harness_env, watch_child
from slimemold.self_exit import (
    Owner,
    Process,
    ancestors,
    caller,
    peer_pid,
    processes,
)

IO_ERRORS = (
    ValueError,
    KeyError,
    RecursionError,
    OSError,
    sqlite3.Error,
    subprocess.SubprocessError,
)
TICK = 0.1
HOOK_TRUST = "--dangerously-bypass-hook-trust"


def recognized(options: Sequence[str], *, terminal: bool) -> bool:
    rest = list(options)
    while rest:
        if rest[0] in ("-c", "--config") and len(rest) > 1:
            rest = rest[2:]
        elif terminal and rest[0] == HOOK_TRUST:
            rest = rest[1:]
        else:
            return False
    return True


def endpoint(args: Sequence[str]) -> tuple[str, Path]:
    match list(args):
        case [*prefix, "app-server", "--listen", uri]:
            role = "server"
        case [*prefix, "--remote", uri, _] | [*prefix, "--remote", uri]:
            role = "terminal"
        case _:
            raise ValueError("expected Bellhop's app-server --listen or --remote invocation")
    if not recognized(prefix, terminal=role == "terminal"):
        raise ValueError("unrecognized Codex launch options")
    if not uri.startswith("unix:///") or ".." in Path(uri[7:]).parts:
        raise ValueError("expected an absolute local Codex endpoint")
    return role, Path(uri[7:])


def server_args(args: Sequence[str], channel: Path) -> list[str]:
    settings = {
        "command": json.dumps(tool_command()[0]),
        "args": json.dumps(tool_command()[1:]),
        "env.SLIMEMOLD_CODEX_CHANNEL": json.dumps(str(channel)),
    }
    overrides = [
        part
        for key, value in settings.items()
        for part in ("-c", f"mcp_servers.slimemold.{key}={value}")
    ]
    return ["codex", *args[:-3], *overrides, *args[-3:]]


def live_pane(db: Path, endpoint: Path, env: Mapping[str, str], owner: Owner | None) -> int:
    with binding_db(db) as conn:
        rows = conn.execute(
            "SELECT agent, session_id, app_server_pid, state, tmux_target FROM bindings "
            "WHERE harness='codex' AND state IN ('starting','live') AND app_server_socket=?",
            (str(endpoint),),
        ).fetchall()
    if len(rows) != 1:
        raise ValueError("ambiguous or missing server endpoint binding")
    agent, sid, pid, state, target = rows[0]
    if owner and (agent, sid, pid, state) != (owner.agent, owner.session, owner.pid, "live"):
        raise ValueError("server binding changed")
    root = pane_root(target or "", env)
    if root is None:
        raise ValueError("the bound terminal pane is gone")
    return root


@dataclass(frozen=True)
class Terminal:
    stream: socket.socket
    host: int
    child: int
    start: Process

    def matches(self, root: int, table: Mapping[int, Process]) -> bool:
        return (
            table.get(self.child) == self.start
            and self.start.parent == self.host
            and root in ancestors(self.host, table)
            and not select.select([self.stream], [], [], 0)[0]
        )


@dataclass
class Launch:
    child: subprocess.Popen[bytes]
    endpoint: Path
    db: Path
    env: Mapping[str, str]
    terminal: Terminal | None = None
    draining: Owner | None = None
    closing: bool = False

    def stop(self) -> None:
        if not self.closing:
            self.child.send_signal(signal.SIGHUP)
            self.closing = True

    def register(self, conn: socket.socket, pid: object) -> None:
        peer = peer_pid(conn)
        table = processes()
        root = live_pane(self.db, self.endpoint, self.env, None)
        if type(pid) is not int or pid not in table:
            raise ValueError("unknown terminal child")
        chain = ancestors(peer, table)
        tty = Terminal(conn, peer, pid, table[pid])
        if (
            self.draining
            or self.child.pid in chain
            or os.getpid() in chain
            or root not in ancestors(os.getpid(), table)
            or not tty.matches(root, table)
            or Path(table[pid].executable).name != Path(table[self.child.pid].executable).name
            or not connected_terminal(pid, self.child.pid)
        ):
            raise ValueError("terminal does not belong to this launch")
        if self.terminal and self.terminal.matches(root, table):
            raise ValueError("terminal already registered")
        conn.sendall(b"paired\n")
        if self.terminal:
            self.terminal.stream.close()
        self.terminal = tty

    def request(self, conn: socket.socket, thread: object) -> None:
        peer = peer_pid(conn)
        table = processes()
        bound = caller(self.db, peer, table)
        if (
            (bound.harness, bound.session, bound.pid) != ("codex", thread, self.child.pid)
            or table[peer].parent != self.child.pid
            or not native_tool(peer, self.child.pid)
        ):
            raise ValueError("not a native tool call from the bound thread")
        table = processes()
        root = live_pane(self.db, self.endpoint, self.env, bound)
        if (
            self.child.poll() is not None
            or caller(self.db, peer, table) != bound
            or root not in ancestors(os.getpid(), table)
            or not self.terminal
            or not self.terminal.matches(root, table)
        ):
            raise ValueError("launch generation or terminal changed")
        if self.draining is None:
            self.stop()
            self.draining = bound
        elif self.draining != bound:
            raise ValueError("another generation is draining")
        # A failed acknowledgment must not turn a delivered drain into a reported refusal.
        with suppress(OSError):
            conn.sendall(b'{"status":"requested"}\n')

    def serve(self, listener: socket.socket) -> int:
        try:
            while self.child.poll() is None:
                if not readable(self.child, listener):
                    continue
                conn, _ = listener.accept()
                try:
                    conn.settimeout(2)
                    with conn.makefile("rb") as stream:
                        msg = json.loads(stream.readline(1024))
                    if isinstance(msg, dict) and msg.get("op") == "terminal":
                        self.register(conn, msg.get("child"))
                    elif isinstance(msg, dict) and msg.get("op") == "exit":
                        self.request(conn, msg.get("thread"))
                    elif msg == {"op": "inspect"} and self.terminal:
                        conn.sendall(json.dumps({"terminal": self.terminal.child}).encode() + b"\n")
                except IO_ERRORS as exc:
                    print(
                        f"slimemold: Codex lifecycle request refused: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                    with suppress(OSError):
                        conn.sendall(b'{"status":"refused"}\n')
                finally:
                    if not self.terminal or conn is not self.terminal.stream:
                        conn.close()
            if self.child.returncode == 0 and self.closing and self.terminal:
                with suppress(OSError):
                    self.terminal.stream.sendall(b"drained\n")
            return self.child.returncode
        finally:
            if self.terminal:
                self.terminal.stream.close()


@contextmanager
def control_listener(channel: Path) -> Iterator[socket.socket]:
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(channel))
        inode = channel.lstat().st_ino

        def unlink() -> None:
            with suppress(FileNotFoundError):
                if channel.lstat().st_ino == inode:
                    channel.unlink()

        try:
            listener.listen(8)
            yield listener
        finally:
            unlink()


def run_server(binary: str, args: Sequence[str], path: Path, channel: Path) -> int:
    env = harness_env(os.environ)
    with (
        control_listener(channel) as listener,
        subprocess.Popen(server_args(args, channel), executable=binary, env=env) as child,
    ):
        launch = Launch(child, path, binding_store(env), env)
        with forward_stop(launch.stop), watch_child(Kind.CODEX_SERVER, child, os.environ):
            return launch.serve(listener)


def pair(child: subprocess.Popen[bytes], path: Path, channel: Path) -> socket.socket:
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(2)
        probe.connect(str(path))
        expected = parent_pid(peer_pid(probe))
    stream = socket.socket(socket.AF_UNIX)
    try:
        stream.settimeout(3)
        stream.connect(str(channel))
        if peer_pid(stream) != expected:
            raise ValueError("terminal and server have different launch owners")
        stream.sendall(json.dumps({"op": "terminal", "child": child.pid}).encode() + b"\n")
        with stream.makefile("rb", buffering=0) as response:
            if response.readline(128) != b"paired\n":
                raise ValueError("terminal registration refused")
        return stream
    except BaseException:
        stream.close()
        raise


def run_terminal(binary: str, args: Sequence[str], path: Path, channel: Path) -> int:
    with (
        subprocess.Popen(["codex", *args], executable=binary, env=harness_env(os.environ)) as child,
        forward_stop(child.terminate),
        watch_child(Kind.CODEX_TERMINAL, child, os.environ),
    ):
        deadline = time.monotonic() + 20
        while child.poll() is None and time.monotonic() < deadline:
            try:
                stream = pair(child, path, channel)
                break
            except IO_ERRORS:
                time.sleep(TICK)
        else:
            print("slimemold: terminal not paired; self-exit unavailable", file=sys.stderr)
            return child.wait()
        with stream, stream.makefile("rb") as reader:
            while child.poll() is None:
                if readable(child, stream):
                    if reader.readline(128) == b"drained\n":
                        child.terminate()
                    break
        return child.wait()


def main(args: Sequence[str]) -> int:
    role, path = endpoint(args)
    channel = control_path(path)
    if sys.platform != "darwin":
        raise ValueError("Codex lifecycle adapter requires macOS")
    found = shutil.which("codex")
    if found is None:
        raise ValueError("codex is not on the launcher PATH")
    binary = str(Path(found).resolve(strict=True))
    env = harness_env(os.environ)
    version = subprocess.run(
        [binary, "--version"], env=env, capture_output=True, text=True, timeout=5, check=True
    )
    if version.stdout.strip() != "codex-cli 0.172.0":
        print("slimemold: unverified Codex version; launching without self-exit", file=sys.stderr)
        os.execve(binary, [binary, *args], env)  # noqa: S606
    run = run_server if role == "server" else run_terminal
    code = run(binary, args, path, channel)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except IO_ERRORS as error:
        sys.exit(f"slimemold Codex adapter: {error}")
