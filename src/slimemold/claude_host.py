import hmac
import json
import os
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import pairwise
from pathlib import Path
from socketserver import TCPServer

from slimemold.bindings import binding_store
from slimemold.child_io import forward_stop, readable
from slimemold.claude_hook import event_message
from slimemold.launch_records import Kind, harness_env, watch_child
from slimemold.self_exit import Owner, ancestors, bound_ancestor, caller, peer_pid, processes

IO_ERRORS = (
    ValueError,
    KeyError,
    OSError,
    RecursionError,
    sqlite3.Error,
    subprocess.SubprocessError,
)
MAX_HOOK = 1 << 20


@dataclass
class Gate:
    owner: Owner | None = None
    call: str | None = None
    receipt: str | None = None
    deadline: float = 0
    confirmed: bool = False
    stopping: bool = False

    def clear(self) -> None:
        self.owner = None
        self.call = self.receipt = None
        self.confirmed = False

    def active(self, now: float) -> bool:
        return self.receipt is not None and not self.stopping and now < self.deadline

    def observe(self, event: Mapping[str, object], owner: Owner, now: float) -> bool:
        if self.stopping or owner.harness != "claude" or event.get("session") != owner.session:
            return False
        kind, call = event.get("event"), event.get("call")
        if kind == "PreToolUse" and isinstance(call, str) and call:
            self.clear()
            self.owner, self.call = owner, call
            self.receipt = secrets.token_hex(16)
            self.deadline = now + 120
        elif owner != self.owner or not self.active(now):
            self.clear()
        elif kind == "PostToolUse" and call == self.call:
            self.confirmed = event.get("output") == f"slimemold exit: requested {self.receipt}"
        elif kind == "Stop" and self.confirmed:
            return True
        return False


def native_http(conn: socket.socket, pid: int) -> bool:
    host, port = conn.getsockname()
    remote, peer_port = conn.getpeername()
    rows = subprocess.run(
        [
            "/usr/sbin/lsof",
            "-nP",
            "-a",
            "-p",
            str(pid),
            f"-iTCP@{host}:{port}",
            "-sTCP:ESTABLISHED",
            "-Fn",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=2,
    )
    return (
        rows.returncode == 0 and f"n{remote}:{peer_port}->{host}:{port}" in rows.stdout.splitlines()
    )


def hook_handler(
    child: subprocess.Popen[bytes], db: Path, gate: Gate, route: str
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            try:
                self.event()
            except IO_ERRORS:
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def event(self) -> None:
            if not hmac.compare_digest(self.path, route) or child.poll() is not None:
                raise ValueError("unknown hook endpoint")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_HOOK:
                raise ValueError("invalid hook body length")
            raw = json.loads(self.rfile.read(length))
            if not isinstance(raw, dict):
                raise ValueError("invalid hook body")  # noqa: TRY004
            msg = event_message(raw)
            if msg is None or (not gate.receipt and msg["event"] != "PreToolUse"):
                return
            if not native_http(self.connection, child.pid):
                raise ValueError("not the owned Claude process")
            if msg["event"] in ("SessionStart", "SessionEnd", "UserPromptSubmit"):
                gate.clear()
                return
            table = processes()
            owner = bound_ancestor(db, ancestors(child.pid, table), table)
            if owner.pid == child.pid and gate.observe(msg, owner, time.monotonic()):
                child.send_signal(signal.SIGTERM)
                gate.stopping = True

    return Handler


def handle(conn: socket.socket, child: subprocess.Popen[bytes], db: Path, gate: Gate) -> None:
    conn.settimeout(2)
    with conn.makefile("rb") as stream:
        if stream.readline(128) != b'{"event":"request"}\n' or not gate.active(time.monotonic()):
            return
    owner = caller(db, peer_pid(conn), processes())
    if gate.owner == owner and owner.pid == child.pid and child.poll() is None:
        conn.sendall(
            json.dumps(
                {"session": owner.session, "receipt": gate.receipt, "store": str(db)}
            ).encode()
            + b"\n"
        )


def hooks(url: str) -> str:
    action = {"type": "http", "url": url, "timeout": 5}
    return json.dumps(
        {
            "hooks": {
                kind: [
                    {
                        **({"matcher": "Bash"} if kind in ("PreToolUse", "PostToolUse") else {}),
                        "hooks": [action],
                    }
                ]
                for kind in (
                    "SessionStart",
                    "SessionEnd",
                    "UserPromptSubmit",
                    "PreToolUse",
                    "PostToolUse",
                    "Stop",
                )
            }
        }
    )


class HookServer(HTTPServer):
    def server_bind(self) -> None:
        # HTTPServer resolves its own host name here, which can stall for seconds.
        TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name, self.server_port = str(host), port


def launch(args: list[str]) -> int:
    if any(arg.split("=", 1)[0] == "--settings" for arg in args):
        raise ValueError("a second --settings argument is not supported by the self-exit adapter")
    with (
        tempfile.TemporaryDirectory(prefix="slimemold-exit-", dir="/tmp") as directory,
        socket.socket(socket.AF_UNIX) as server,
        HookServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as http,
    ):
        endpoint = str(Path(directory) / "request")
        server.bind(endpoint)
        server.listen(8)
        env = {**harness_env(os.environ), "SLIMEMOLD_EXIT_ADAPTER": endpoint}
        db = binding_store(env)
        gate = Gate()
        route = "/" + secrets.token_hex(16)
        url = f"http://127.0.0.1:{http.server_port}{route}"
        options = args[: args.index("--")] if "--" in args else args
        ids = [value for flag, value in pairwise(options) if flag == "--session-id"]
        session = ids[0] if len(ids) == 1 else None
        with (
            subprocess.Popen(["claude", "--settings", hooks(url), *args], env=env) as child,
            forward_stop(child.terminate),
            watch_child(Kind.CLAUDE, child, os.environ, session),
        ):
            http.RequestHandlerClass = hook_handler(child, db, gate, route)
            previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
            try:
                while child.poll() is None:
                    for stream in readable(child, server, http.socket):
                        if stream is http.socket:
                            http.handle_request()
                        else:
                            conn, _ = server.accept()
                            with conn, suppress(*IO_ERRORS):
                                handle(conn, child, db, gate)
            finally:
                signal.signal(signal.SIGINT, previous)
            return child.returncode if child.returncode >= 0 else 128 - child.returncode


if __name__ == "__main__":
    try:
        sys.exit(launch(sys.argv[1:]))
    except IO_ERRORS as error:
        sys.exit(f"slimemold Claude adapter: {error}")
