import os
import re
import select
import shlex
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from slimemold.scheduler.clock_io import child_environment
from slimemold.sessions.private_terminal import binary, socket_id
from slimemold.spores.origin_terminal import Mismatch, Ownership, TerminalWitness, identity, probe

MAX_REPLY = 65_536
MAX_COMMAND = 4096


REFUSAL_FORMAT = (
    "refused|#{session_attached}|#{pane_in_mode}|"
    "#{server_sessions}|#{session_windows}|#{window_panes}"
)
OWNERSHIP_REASONS: Mapping[Ownership, str] = {
    "mismatch": (
        "the worker's terminal, socket or process was replaced; no input sent; retry, "
        "and if it stays this way, type /quit in the worker's own terminal"
    ),
    "native-exited": (
        "the worker's process exited but its terminal has not; retry, and if it stays open, "
        "close that terminal by hand"
    ),
    "unverified": (
        "the worker's terminal could not be verified; retry, and if it stays this way, "
        "type /quit in the worker's own terminal"
    ),
}
PROMPT_REFUSED = (
    "the worker's input line holds a draft, a dialog is open, or the prompt is not "
    "recognized; clear the draft or close the dialog and retry, or type /quit in its "
    "terminal"
)


class Refused(Exception):
    pass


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
        left = self.deadline - time.monotonic()
        if left <= 0 or not select.select([], [self.input], [], left)[1]:
            raise Refused(
                "the worker's terminal did not answer in time; no input sent; retry, "
                "and if it stays this way, type /quit in the worker's own terminal"
            )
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
    try:
        original = (
            socket_id(witness.socket) == witness.source
            and identity(witness.server).birth_us == witness.server_birth_us
        )
    except (Mismatch, ProcessLookupError):
        original = False
    if not original:
        raise Refused(OWNERSHIP_REASONS["mismatch"])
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
            f"display-message -p -t {pane.pane.decode('ascii')} '{REFUSAL_FORMAT}'",
        ),
        cwd=witness.socket.parent,
        env=child_environment(env),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            control = Control(process, deadline)
            if not control.reply()[0]:
                raise Refused(OWNERSHIP_REASONS["mismatch"])
            attached, output = control.reply()
            if reason := refusal(output, attached=0):
                raise Refused(reason)
            if not attached or output:
                raise OSError("private terminal control attach failed")
            yield control
        finally:
            if process.poll() is None:
                process.kill()


def refusal(output: bytes, *, attached: int) -> str | None:
    report = re.fullmatch(rb"refused((?:\|[0-9]+){5})\n", output)
    if report is None:
        return None
    clients, mode, *topology = (int(value) for value in report[1].split(b"|")[1:])
    if clients > attached:
        return "a client is attached to the worker's terminal; detach it and retry"
    if mode:
        return "the worker's terminal is in copy mode; leave it and retry"
    if topology != [1, 1, 1]:
        return "the worker's terminal has another pane, window or session; close it and retry"
    return "the worker's terminal or input line changed during the check; retry"


SGR = re.compile(r"\x1b\[([0-9;]*)m")
WIDE_COLOUR = re.compile(r"[345]8;(?:5;\d+|2;\d+;\d+;\d+)")


def grey_after(sgr: str, grey: bool) -> bool:
    for code in WIDE_COLOUR.sub("38", sgr).split(";"):
        if code == "90":
            grey = True
        elif code in ("", "0") or re.fullmatch(r"3\d|9[1-7]", code):
            grey = False
    return grey


def without_hint(above: str, line: str) -> str:
    """The line as plain text, without what is drawn in grey; colours carry over from above."""
    grey = False
    for sgr in SGR.findall(above):
        grey = grey_after(sgr, grey)
    kept = []
    for index, part in enumerate(SGR.split(line)):
        if index % 2:
            grey = grey_after(part, grey)
        elif not grey:
            kept.append(part)
    return "".join(kept)


def prompt_row(screen: bytes, cursor: bytes) -> int | None:
    report = re.fullmatch(rb"2\|([0-9]{1,3})\|1\n", cursor)
    if report is None or (row := int(report[1])) == 0:
        return None
    lines = screen.decode("utf-8", errors="replace").split("\n")
    if len(lines) <= row + 1:
        return None
    top, bottom = (SGR.sub("", lines[at]) for at in (row - 1, row + 1))
    typed = without_hint("\n".join(lines[:row]), lines[row])
    box = f"{top}\n{typed.rstrip(' ')}\n{bottom}"
    return row if top == bottom and re.fullmatch(r"─{20,}\n>\n─{20,}", box) else None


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
        checks += (("cursor_flag", 1), ("cursor_x", 2), ("cursor_y", row))
    condition = "1"
    for key, value in checks:
        condition = f"#{{&&:{condition},#{{==:#{{{key}}},{value}}}}}"
    return condition


def require_owned(witness: TerminalWitness, control: Control, deadline: float) -> None:
    try:
        state = probe(witness, control.query, deadline)
    except (OSError, ValueError, subprocess.SubprocessError):
        state = "unverified"
    if state != "owned":
        raise Refused(OWNERSHIP_REASONS.get(state, OWNERSHIP_REASONS["unverified"]))


def require_prompt(witness: TerminalWitness, control: Control, pane: str, deadline: float) -> int:
    try:
        screen = control.query(witness.socket, ("capture-pane", "-p", "-e", "-t", pane), deadline)
        cursor = control.query(
            witness.socket,
            ("display-message", "-p", "-t", pane, "#{cursor_x}|#{cursor_y}|#{cursor_flag}"),
            deadline,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise Refused(OWNERSHIP_REASONS["unverified"]) from exc
    if screen.returncode or cursor.returncode:
        raise Refused(OWNERSHIP_REASONS["unverified"])
    if (row := prompt_row(screen.stdout, cursor.stdout)) is None:
        raise Refused(PROMPT_REFUSED)
    return row


def send_quit(
    witness: TerminalWitness,
    control: Control,
    deadline: float,
    *,
    busy: Callable[[], str | None],
    claim: Callable[[], str | None],
) -> None:
    pane = witness.pane.pane.decode("ascii")
    require_owned(witness, control, deadline)
    require_prompt(witness, control, pane, deadline)
    for check in (busy, claim):
        if (reason := check()) is not None:
            raise Refused(reason)
    require_owned(witness, control, deadline)
    row = require_prompt(witness, control, pane, deadline)
    control.send(
        f"if-shell -F -t {pane} '{guard(witness, attached=1, row=row)}' "
        "{ set-hook -gu session-closed ; set-option -s exit-empty on ; "
        f"send-keys -t {pane} / q u i t Enter ; "
        f"display-message -p requested }} {{ display-message -p -t {pane} '{REFUSAL_FORMAT}' }}"
    )
    while True:
        ok, output = control.reply()
        if not ok:
            raise OSError("private terminal control request failed")
        if output == b"requested\n":
            return
        if reason := refusal(output, attached=1):
            raise Refused(reason)


def request_quit(
    witness: TerminalWitness,
    env: Mapping[str, str],
    deadline: float,
    *,
    busy: Callable[[], str | None],
    claim: Callable[[], str | None],
) -> str | None:
    try:
        with connect(witness, env, deadline) as control:
            send_quit(witness, control, deadline, busy=busy, claim=claim)
    except Refused as exc:
        return str(exc)
    return None
