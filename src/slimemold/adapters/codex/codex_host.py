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
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from slimemold.adapters.child_io import forward_stop, readable, watch_exits
from slimemold.adapters.codex.codex_dispatch import (
    DispatchHost,
    DispatchPair,
    dispatch_host,
    native_matches,
)
from slimemold.adapters.codex.codex_pane import pane_root
from slimemold.adapters.codex.codex_start_failure import (
    TESTED,
    allowed,
    diagnostic,
    untested_notice,
    write_failure,
)
from slimemold.adapters.codex.codex_transport import (
    connected_terminal,
    control_path,
    native_tool,
    parent_pid,
    peer_addresses,
    socket_addresses,
    tool_command,
    valid_peers,
)
from slimemold.runtime.bindings import binding_db, binding_store
from slimemold.runtime.launch_records import (
    CODEX_PERMANENT,
    Kind,
    harness_env,
    identity,
    session_id,
    watch_child,
)
from slimemold.runtime.self_exit import (
    Owner,
    Process,
    ancestors,
    caller,
    peer_pid,
    processes,
    same_program,
)
from slimemold.spores.attempt_readiness import RouteMismatch, harness_process
from slimemold.spores.attempt_shutdown import (
    PendingClose,
    accept_pinned_shutdown,
    confirm_queued_shutdown,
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
SHUTDOWN_POLL = 1.0
SHUTDOWN_BUDGET = 1.0
CONTROL_LIMIT = 1024
LEGACY_PEERS = object()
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
        case (
            [*prefix, "--remote", uri, "--", _]
            | [*prefix, "--remote", uri, _]
            | [*prefix, "--remote", uri]
        ):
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


def time_left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Codex lifecycle observation timed out")
    return left


def control_message(conn: socket.socket) -> object:
    deadline = time.monotonic() + 2
    data = b""
    while len(data) < CONTROL_LIMIT:
        conn.settimeout(time_left(deadline))
        part = conn.recv(CONTROL_LIMIT - len(data))
        if not part:
            break
        data += part
        if b"\n" in part:
            return json.loads(data.partition(b"\n")[0])
    raise ValueError("incomplete Codex lifecycle request")


@dataclass(frozen=True)
class Terminal:
    stream: socket.socket
    host: int
    child: int
    start: Process
    dispatch: DispatchPair | None

    def connected(self) -> bool:
        return not select.select([self.stream], [], [], 0)[0]

    def live(self, table: Mapping[int, Process]) -> bool:
        return table.get(self.child) == self.start and self.connected()

    def matches(self, root: int, table: Mapping[int, Process]) -> bool:
        return self.live(table) and root in ancestors(self.host, table)


@dataclass
class Launch:
    child: subprocess.Popen[bytes]
    endpoint: Path
    db: Path
    env: Mapping[str, str]
    dispatch: DispatchHost | None = None
    terminal: Terminal | None = None
    draining: Owner | None = None
    closing: bool = False
    dispatched: bool = False
    unconfirmed: tuple[DispatchPair, PendingClose] | None = None
    shutdown_problem: str | None = None
    agent: str | None = None
    on_session: Callable[[str], None] | None = None
    recorded_session: str | None = None
    permanent_origin: bool = False

    def stop(self) -> None:
        if not self.closing:
            self.closing = True
            try:
                self.child.send_signal(signal.SIGHUP)
            except OSError:
                self.closing = False
                raise
            self.closing = self.child.returncode is None

    def _terminal_connected(self, pid: int, peers: object) -> bool:
        if peers is LEGACY_PEERS:
            return connected_terminal(pid, self.child.pid)
        claimed = valid_peers(peers)
        return claimed is not None and bool(claimed.intersection(socket_addresses(self.child.pid)))

    def register(self, conn: socket.socket, pid: object, peers: object = LEGACY_PEERS) -> None:
        peer = peer_pid(conn)
        table = processes()
        if type(pid) is not int or pid not in table:
            raise ValueError("unknown terminal child")
        chain = ancestors(peer, table)
        if (
            self.closing
            or self.child.pid in chain
            or os.getpid() in chain
            or table[pid].parent != peer
            or table[self.child.pid].parent != os.getpid()
            or not same_program(table[pid], table[self.child.pid])
        ):
            raise ValueError("terminal does not belong to this launch")
        dispatch = None
        if self.dispatch is not None:
            dispatch = self.dispatch.pair(
                {
                    Kind.CODEX_SERVER: (os.getpid(), self.child.pid),
                    Kind.CODEX_TERMINAL: (peer, pid),
                },
                table,
            )
        terminal = Terminal(conn, peer, pid, table[pid], dispatch)
        previous = self.terminal
        if dispatch is None:
            if self.dispatched:
                raise ValueError("dispatch ownership could not be confirmed")
            root = live_pane(self.db, self.endpoint, self.env, None)
            if root not in ancestors(os.getpid(), table) or not terminal.matches(root, table):
                raise ValueError("terminal does not belong to this launch")
            if previous and previous.matches(root, table):
                raise ValueError("terminal already registered")
        elif not terminal.connected():
            raise ValueError("terminal disconnected during registration")
        if previous and (previous.dispatch or dispatch) and previous.live(table):
            raise ValueError("terminal already registered")
        if not self._terminal_connected(pid, peers):
            raise ValueError("terminal does not belong to this launch")
        conn.sendall(b"paired\n")
        if previous:
            previous.stream.close()
        self.terminal = terminal
        self.dispatched = dispatch is not None

    def verified_session(self) -> str | None:
        return self.draining.session if self.draining is not None else None

    def bound_session(self) -> str | None:
        if (
            not self.permanent_origin
            or self.dispatched
            or self.agent is None
            or self.child.poll() is not None
        ):
            return None
        with binding_db(self.db) as conn:
            rows = conn.execute(
                "SELECT agent, harness, session_id, app_server_pid, "
                "process_started_at, app_server_socket, tmux_target "
                "FROM bindings WHERE state='live'"
            ).fetchall()
        matching = [row for row in rows if row[1] == "codex" and row[5] == str(self.endpoint)]
        if len(matching) != 1:
            return None
        agent, _, sid, pid, stamp, _, target = matching[0]
        if (
            agent != self.agent
            or pid != self.child.pid
            or not isinstance(stamp, str)
            or not isinstance(sid, str)
            or session_id(sid) is None
            or sum(row[2] == sid for row in rows) != 1
        ):
            return None
        table = processes()
        child_proc = table.get(self.child.pid)
        valid_child = (
            child_proc is not None
            and child_proc.parent == os.getpid()
            and datetime.fromisoformat(stamp) == child_proc.start
        )
        root = pane_root(target or "", self.env) if valid_child else None
        if (
            root is None
            or root not in ancestors(os.getpid(), table)
            or self.child.poll() is not None
        ):
            return None
        return sid

    def poll_session(self) -> None:
        if (
            not self.permanent_origin
            or self.dispatched
            or self.on_session is None
            or self.closing
            or self.recorded_session is not None
        ):
            return
        try:
            if self.dispatch is not None and not self.dispatch.untracked():
                return
            sid = self.bound_session()
        except (*IO_ERRORS, TypeError):
            return
        if sid is not None:
            self.recorded_session = sid
            self.on_session(sid)

    def log_shutdown(self, problem: str | None) -> None:
        if problem is not None and self.shutdown_problem != problem:
            print(f"slimemold: Codex spore close {problem}", file=sys.stderr, flush=True)
        self.shutdown_problem = problem

    def confirm_close(self) -> None:
        if self.unconfirmed is None:
            return
        pair, request = self.unconfirmed
        try:
            pair.check_store()
            confirm_queued_shutdown(pair.directory, request)
        except (*IO_ERRORS, TypeError):
            self.log_shutdown("queued; acceptance not confirmed")
        else:
            self.unconfirmed = None
            self.log_shutdown(None)

    def poll_shutdown(self) -> None:
        if self.unconfirmed is not None:
            self.confirm_close()
            return
        terminal = self.terminal
        if self.closing or terminal is None or (pair := terminal.dispatch) is None:
            return
        deadline = time.monotonic() + SHUTDOWN_BUDGET

        def remaining() -> float:
            return time_left(deadline)

        with ExitStack() as stack:
            terminal_exited: Callable[[], bool] | None = None

            def observes(request: PendingClose) -> bool:
                nonlocal terminal_exited
                if not pair.matches(request.launch) or not terminal.connected():
                    return False
                terminal_exited = stack.enter_context(watch_exits((terminal.host, terminal.child)))
                return not request.launch.process_mismatch(
                    processes(timeout=remaining()), phase="shutdown"
                ) and native_matches(
                    harness_process(request.launch), request.session, self.env, remaining
                )

            def request_close(request: PendingClose) -> None:
                pair.check_store()
                if (
                    self.closing
                    or self.terminal is not terminal
                    or self.child.poll() is not None
                    or not terminal.connected()
                    or terminal_exited is None
                    or terminal_exited()
                ):
                    raise ValueError("Codex launch changed before close")
                remaining()
                self.stop()
                if not self.closing:
                    raise ValueError("Codex server exited before the drain was queued")
                self.unconfirmed = pair, request

            try:
                pair.check_store()
                accepted = accept_pinned_shutdown(
                    pair.directory,
                    observes,
                    request_close,
                    owner=pair.owner,
                )
            except RouteMismatch:
                self.log_shutdown("withheld: native session does not match the pinned server")
            except (TimeoutError, subprocess.TimeoutExpired):
                self.log_shutdown("withheld: observation timed out")
            except (*IO_ERRORS, TypeError):
                self.log_shutdown(
                    "queued; acceptance not confirmed"
                    if self.unconfirmed
                    else "withheld: launch or receipt could not be verified"
                )
            else:
                if accepted is not None:
                    self.unconfirmed = None
                self.log_shutdown("queued; acceptance not confirmed" if self.unconfirmed else None)

    def request(self, conn: socket.socket, thread: object) -> None:
        if self.dispatched:
            raise ValueError(
                "dispatched Codex sessions close through a lead's stored close or retirement request"
            )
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
            if not self.closing:
                raise ValueError("Codex server exited before the drain was queued")
            self.draining = bound
        elif self.draining != bound:
            raise ValueError("another generation is draining")
        # A failed acknowledgment must not turn a delivered drain into a reported refusal.
        with suppress(OSError):
            conn.sendall(b'{"status":"requested"}\n')

    def serve_connection(self, listener: socket.socket) -> None:
        conn, _ = listener.accept()
        try:
            msg = control_message(conn)
            if isinstance(msg, dict) and msg.get("op") == "terminal":
                self.register(conn, msg.get("child"), msg.get("peers", LEGACY_PEERS))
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

    def serve(self, listener: socket.socket) -> int:
        next_poll = 0.0
        try:
            while self.child.poll() is None:
                terminal = self.terminal
                dispatch_stream = terminal.stream if terminal and terminal.dispatch else None
                if (
                    dispatch_stream is not None
                    and terminal is not None
                    and not terminal.connected()
                ):
                    dispatch_stream.close()
                    self.terminal = None
                    dispatch_stream = None
                timeout = None
                watching = (
                    self.permanent_origin
                    and not self.dispatched
                    and self.agent is not None
                    and self.on_session is not None
                    and self.recorded_session is None
                    and not self.closing
                )
                if (
                    self.unconfirmed is not None
                    or (dispatch_stream is not None and not self.closing)
                    or watching
                ):
                    if time.monotonic() >= next_poll:
                        self.poll_shutdown()
                        self.poll_session()
                        next_poll = time.monotonic() + SHUTDOWN_POLL
                    if self.unconfirmed is not None or not self.closing:
                        timeout = max(0.0, next_poll - time.monotonic())
                streams = (listener,) if dispatch_stream is None else (listener, dispatch_stream)
                ready = readable(self.child, *streams, timeout=timeout)
                if dispatch_stream is not None and dispatch_stream in ready:
                    dispatch_stream.close()
                    self.terminal = None
                if listener in ready:
                    self.serve_connection(listener)
            self.confirm_close()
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
        dispatch = dispatch_host(path, os.environ)
        launch = Launch(
            child,
            path,
            binding_store(env),
            env,
            dispatch,
            permanent_origin=dispatch is not None and os.environ.get(CODEX_PERMANENT) == "1",
        )
        launch_identity = identity(os.environ, Kind.CODEX_SERVER)
        with (
            forward_stop(launch.stop),
            watch_child(
                Kind.CODEX_SERVER, child, os.environ, session_at_end=launch.verified_session
            ) as record_session,
        ):
            launch.agent = launch_identity.agent if launch_identity is not None else None
            launch.on_session = record_session
            return launch.serve(listener)


def pair(child: subprocess.Popen[bytes], path: Path, channel: Path) -> socket.socket:
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(2)
        probe.connect(str(path))
        expected = parent_pid(peer_pid(probe))
    peers = peer_addresses(child.pid, timeout=2)
    if not peers:
        raise ValueError("terminal has no connected Unix sockets")
    payload = json.dumps({"op": "terminal", "child": child.pid, "peers": peers}).encode() + b"\n"
    if len(payload) >= CONTROL_LIMIT:
        raise ValueError("terminal socket list exceeds control limit")
    stream = socket.socket(socket.AF_UNIX)
    try:
        stream.settimeout(3)
        stream.connect(str(channel))
        if peer_pid(stream) != expected:
            raise ValueError("terminal and server have different launch owners")
        stream.sendall(payload)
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
    try:
        version = (
            subprocess.run(
                [binary, "--version"], env=env, capture_output=True, timeout=5, check=True
            )
            .stdout.decode("ascii")
            .strip()
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        version = ""
    if not allowed(version):
        if role == "server":
            with suppress(*IO_ERRORS):
                write_failure(dict(os.environ), version)
        print(diagnostic(version), file=sys.stderr)
        return 1
    if role == "server" and version not in TESTED:
        print(untested_notice(version), file=sys.stderr, flush=True)
    run = run_server if role == "server" else run_terminal
    code = run(binary, args, path, channel)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except IO_ERRORS as error:
        sys.exit(f"slimemold Codex adapter: {error}")
