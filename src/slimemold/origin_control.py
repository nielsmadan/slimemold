import os
import re
import select
import shlex
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from slimemold.clock_io import child_environment
from slimemold.origin_terminal import TerminalWitness, identity, probe
from slimemold.private_terminal import binary, socket_id

MAX_REPLY = 65_536
MAX_COMMAND = 4096


class Control:
    def __init__(self, process: subprocess.Popen[bytes], deadline: float) -> None:
        if process.stdin is None or process.stdout is None:
            raise ValueError("private terminal control requires two pipes")
        self.input = process.stdin.fileno()
        self.output = process.stdout.fileno()
        os.set_blocking(self.input, False)
        self.deadline = deadline
        self.buffer = b""

    def remaining(self) -> float:
        if (left := self.deadline - time.monotonic()) <= 0:
            raise TimeoutError("private terminal control timed out")
        return left

    def line(self) -> bytes:
        self.remaining()
        while b"\n" not in self.buffer:
            if not select.select([self.output], [], [], self.remaining())[0]:
                raise TimeoutError("private terminal control timed out")
            if not (data := os.read(self.output, 8192)):
                raise OSError("private terminal control disconnected")
            self.buffer += data
            if len(self.buffer) > MAX_REPLY:
                raise OSError("private terminal control line exceeded limit")
        line, self.buffer = self.buffer.split(b"\n", 1)
        return line

    def reply(self) -> tuple[bool, bytes]:
        while not (line := self.line()).startswith(b"%begin "):
            if line.startswith(b"%exit"):
                raise OSError("private terminal control exited")
        tag = line.removeprefix(b"%begin ")
        output = bytearray()
        while (line := self.line()) not in (b"%end " + tag, b"%error " + tag):
            output.extend(line + b"\n")
            if len(output) > MAX_REPLY:
                raise OSError("private terminal control reply exceeded limit")
        return line.startswith(b"%end "), bytes(output)

    def send(self, command: str) -> None:
        raw = command.encode("ascii") + b"\n"
        if b"\n" in raw[:-1] or len(raw) > MAX_COMMAND:
            raise ValueError("invalid private terminal control command")
        if not select.select([], [self.input], [], self.remaining())[1]:
            raise TimeoutError("private terminal control write timed out")
        if os.write(self.input, raw) != len(raw):
            raise OSError("partial private terminal control write")

    def query(
        self, _socket: Path, command: tuple[str, ...], deadline: float
    ) -> subprocess.CompletedProcess[bytes]:
        if time.monotonic() >= deadline:
            raise TimeoutError("private terminal query timed out")
        self.send(shlex.join(command))
        ok, output = self.reply()
        return subprocess.CompletedProcess(command, int(not ok), output)


@contextmanager
def connect(witness: TerminalWitness, env: Mapping[str, str], deadline: float) -> Iterator[Control]:
    if (
        socket_id(witness.socket) != witness.source
        or identity(witness.server).birth_us != witness.server_birth_us
    ):
        raise OSError("private terminal identity changed")
    pane = witness.pane
    with subprocess.Popen(
        (
            binary("tmux", env),
            "-S",
            str(witness.socket),
            "-N",
            "-C",
            "if-shell",
            "-F",
            "-t",
            pane.pane.decode("ascii"),
            guard(witness, attached=0),
            f"attach-session -E -f ignore-size -t '{pane.session.decode('ascii')}'",
            "display-message -p refused",
        ),
        cwd=witness.socket.parent,
        env=child_environment(env),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            control = Control(process, deadline)
            if not control.reply()[0] or control.reply() != (True, b""):
                raise OSError("private terminal control attach refused")
            yield control
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=1)


def prompt_row(screen: bytes, cursor: bytes) -> int | None:
    if report := re.fullmatch(rb"2\|([0-9]{1,3})\n", cursor):
        row = int(report[1])
        lines = screen.decode("utf-8", errors="replace").splitlines()
        if row > 0 and re.fullmatch(
            r"─{20,}\n>\n─{20,}\n\? for shortcuts +Gemini 3\.6 Flash · medium\s*",
            "\n".join(lines[row - 1 :]),
        ):
            return row
    return None


def guard(witness: TerminalWitness, *, attached: int, row: int | None = None) -> str:
    pane = witness.pane
    checks: tuple[tuple[str, int | str], ...] = (
        ("pid", witness.server),
        ("server_sessions", 1),
        ("session_id", pane.session.decode("ascii")),
        ("session_name", pane.name),
        ("session_windows", 1),
        ("window_panes", 1),
        ("pane_id", pane.pane.decode("ascii")),
        ("pane_pid", pane.process.pid),
        ("pane_dead", 0),
        ("pane_in_mode", 0),
        ("session_attached", attached),
    )
    if row is not None:
        checks += (("cursor_x", 2), ("cursor_y", row))
    condition = "1"
    for key, value in checks:
        condition = f"#{{&&:{condition},#{{==:#{{{key}}},{value}}}}}"
    return condition


def request_quit(
    witness: TerminalWitness,
    env: Mapping[str, str],
    deadline: float,
    idle: Callable[[], bool],
    before_send: Callable[[], None],
) -> str:
    pane = witness.pane.pane.decode("ascii")
    with connect(witness, env, deadline) as control:
        if probe(witness, control.query, deadline) != "owned":
            return "terminal identity not verified"
        screen = control.query(witness.socket, ("capture-pane", "-p", "-t", pane), deadline)
        cursor = control.query(
            witness.socket,
            ("display-message", "-p", "-t", pane, "#{cursor_x}|#{cursor_y}"),
            deadline,
        )
        row = prompt_row(screen.stdout, cursor.stdout)
        if screen.returncode or cursor.returncode or row is None or not idle():
            return "native input is not verified idle and empty"
        before_send()
        if probe(witness, control.query, deadline) != "owned":
            return "terminal identity changed at action"
        control.send(
            f"if-shell -F -t {pane} '{guard(witness, attached=1, row=row)}' "
            "{ set-hook -gu session-closed ; set-option -s exit-empty on ; "
            f"send-keys -t {pane} / q u i t Enter ; "
            "display-message -p requested } { display-message -p refused }"
        )
        while True:
            ok, output = control.reply()
            if not ok:
                raise OSError("private terminal control request failed")
            if output == b"requested\n":
                return "submitted"
            if output == b"refused\n":
                return "terminal identity changed at action"
