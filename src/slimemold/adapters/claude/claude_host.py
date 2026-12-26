import hmac
import json
import os
import secrets
import select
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
from uuid import UUID

from slimemold.adapters.child_io import forward_stop, readable
from slimemold.adapters.claude.claude_hook import event_message
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.launch_records import Kind, Launch, harness_env, identity, watch_child
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import (
    Owner,
    ancestors,
    bound_ancestor,
    caller,
    peer_pid,
    processes,
)
from slimemold.spores.attempt_readiness import harness_process, reports_generation
from slimemold.spores.attempt_shutdown import (
    PendingClose,
    accept_pinned_shutdown,
    confirm_queued_shutdown,
)
from slimemold.spores.dispatch_observation import read_report, report_environment, store_identity

IO_ERRORS = (
    ValueError,
    KeyError,
    OSError,
    RecursionError,
    sqlite3.Error,
    subprocess.SubprocessError,
)
MAX_HOOK = 1 << 20
SHUTDOWN_POLL = 1.0
SHUTDOWN_BUDGET = 1.0
STOP_EVENTS = ("Stop", "StopFailure")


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


@dataclass
class DispatchClose:
    launch: Launch
    session: str
    owner: Generation
    store: tuple[int, int]
    native_env: Mapping[str, str]
    settled_stop: bool = False
    idle: bool = False
    queued: PendingClose | None = None
    acknowledged: bool = False
    problem: str | None = None

    @classmethod
    def from_launch(
        cls, launch: Launch | None, session: str | None, env: Mapping[str, str]
    ) -> "DispatchClose | None":
        if launch is None or session is None:
            return None
        try:
            attempt = UUID(session)
        except ValueError:
            return None
        if session != str(attempt) or launch.agent != f"spore-{attempt.hex}":
            return None
        store = store_identity(launch.directory.parent)
        if store is None:
            raise ValueError("dispatch store unavailable for Claude launch")
        pid = os.getpid()
        owner = Generation(pid, int(processes(timeout=SHUTDOWN_BUDGET)[pid].start.timestamp()))
        return cls(launch, session, owner, store, report_environment(env))

    @property
    def needs_poll(self) -> bool:
        return not self.acknowledged and (self.idle or self.queued is not None)

    def clear_activity(self) -> None:
        self.settled_stop = self.idle = False

    def observe(self, event: Mapping[str, object]) -> None:
        if (
            event.get("session_id") != self.session
            or event.get("agent_id")
            or event.get("agent_type")
        ):
            self.clear_activity()
            return
        kind = event.get("hook_event_name")
        if kind in STOP_EVENTS:
            self.idle = False
            self.settled_stop = (
                event.get("background_tasks") == [] and event.get("session_crons") == []
            )
        elif kind == "Notification" and event.get("notification_type") == "idle_prompt":
            self.idle = self.settled_stop
        else:
            self.clear_activity()

    def check_store(self) -> None:
        if store_identity(self.launch.directory.parent) != self.store:
            raise ValueError("dispatch store changed after Claude launch")

    def log_problem(self, problem: str | None) -> None:
        if problem is not None and problem != self.problem:
            print(f"slimemold: Claude close {problem}", file=sys.stderr, flush=True)
        self.problem = problem

    def poll(self, child: subprocess.Popen[bytes], hooks_socket: socket.socket) -> None:
        if not self.needs_poll:
            return
        try:
            self.check_store()
            self.accept(child, hooks_socket)
        except (*IO_ERRORS, TypeError):
            self.log_problem(
                "queued; acceptance not confirmed"
                if self.queued is not None
                else "withheld: launch or receipt could not be verified"
            )
        else:
            if self.acknowledged:
                self.log_problem(None)
            elif self.queued is not None:
                self.log_problem("queued; acceptance not confirmed")

    def accept(self, child: subprocess.Popen[bytes], hooks_socket: socket.socket) -> None:
        directory = self.launch.directory.parent
        if self.queued is not None:
            confirm_queued_shutdown(directory, self.queued)
            self.acknowledged = True
            return
        if child.poll() is not None:
            return
        deadline = time.monotonic() + SHUTDOWN_BUDGET

        def remaining() -> float:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("Claude close observation timed out")
            return left

        def observes(request: PendingClose) -> bool:
            pin = harness_process(request.launch)
            if not (
                request.launch.key == (self.launch.agent, "claude", self.launch.id)
                and request.session == self.session
                and pin.pid == child.pid
                and not request.launch.process_mismatch(
                    processes(timeout=remaining()), phase="shutdown"
                )
                and reports_generation(
                    lambda args: read_report(args, self.native_env, remaining),
                    "claude",
                    self.session,
                    pin,
                    settled=True,
                )
            ):
                raise ValueError("Claude native session does not match the idle pinned launch")
            return True

        def close(request: PendingClose) -> None:
            if child.poll() is not None or request.launch.process_mismatch(
                processes(timeout=remaining()), phase="shutdown"
            ):
                raise ValueError("Claude launch changed before close")
            self.check_store()
            remaining()
            if select.select([hooks_socket], [], [], 0)[0]:
                self.clear_activity()
                raise ValueError("a new Claude hook is waiting before close")
            child.terminate()
            self.queued = request

        self.acknowledged = (
            accept_pinned_shutdown(directory, observes, close, owner=self.owner) is not None
        )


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
    child: subprocess.Popen[bytes],
    db: Path,
    gate: Gate,
    route: str,
    dispatch: DispatchClose | None = None,
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            try:
                self.event()
            except IO_ERRORS:
                if dispatch is not None and hmac.compare_digest(self.path, route):
                    dispatch.clear_activity()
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
            if dispatch is not None:
                if not dispatch.settled_stop and raw.get("hook_event_name") not in STOP_EVENTS:
                    return
                if not native_http(self.connection, child.pid):
                    raise ValueError("not the owned Claude process")
                dispatch.observe(raw)
                return
            msg = event_message(raw)
            if msg is None:
                return
            if not gate.receipt and msg["event"] != "PreToolUse":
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


def hooks(url: str, *, dispatched: bool = False) -> str:
    action = {"type": "http", "url": url, "timeout": 5}
    kinds = ["SessionEnd", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"]
    if dispatched:
        kinds.extend(
            (
                "PostToolUseFailure",
                "PermissionRequest",
                "SubagentStart",
                "PreCompact",
                "StopFailure",
                "Notification",
            )
        )
    else:
        kinds.insert(0, "SessionStart")
    return json.dumps(
        {
            "hooks": {
                kind: [
                    {
                        **(
                            {"matcher": "idle_prompt"}
                            if kind == "Notification"
                            else {"matcher": "Bash"}
                            if not dispatched and kind in ("PreToolUse", "PostToolUse")
                            else {}
                        ),
                        "hooks": [action],
                    }
                ]
                for kind in kinds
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
        dispatch = DispatchClose.from_launch(identity(os.environ, Kind.CLAUDE), session, os.environ)
        with (
            subprocess.Popen(
                ["claude", "--settings", hooks(url, dispatched=dispatch is not None), *args],
                env=env,
            ) as child,
            forward_stop(child.terminate),
            watch_child(Kind.CLAUDE, child, os.environ, session),
        ):
            http.RequestHandlerClass = hook_handler(child, db, gate, route, dispatch)
            previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
            try:
                next_poll = 0.0
                while child.poll() is None:
                    timeout = (
                        max(0.0, next_poll - time.monotonic())
                        if dispatch is not None and dispatch.needs_poll
                        else None
                    )
                    for stream in readable(child, server, http.socket, timeout=timeout):
                        if stream is http.socket:
                            http.handle_request()
                        else:
                            conn, _ = server.accept()
                            with conn, suppress(*IO_ERRORS):
                                handle(conn, child, db, gate)
                    if (
                        dispatch is not None
                        and dispatch.needs_poll
                        and time.monotonic() >= next_poll
                    ):
                        dispatch.poll(child, http.socket)
                        next_poll = time.monotonic() + SHUTDOWN_POLL
                if dispatch is not None and dispatch.queued is not None:
                    dispatch.poll(child, http.socket)
            finally:
                signal.signal(signal.SIGINT, previous)
            return child.returncode if child.returncode >= 0 else 128 - child.returncode


if __name__ == "__main__":
    try:
        sys.exit(launch(sys.argv[1:]))
    except IO_ERRORS as error:
        sys.exit(f"slimemold Claude adapter: {error}")
