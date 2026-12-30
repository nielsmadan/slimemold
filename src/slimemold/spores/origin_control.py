import errno
import os
import re
import select
import shlex
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from slimemold.scheduler.clock_io import child_environment
from slimemold.sessions.private_terminal import binary, socket_id
from slimemold.spores.origin_terminal import Mismatch, Ownership, TerminalWitness, identity, probe

MAX_REPLY = 65_536
MAX_COMMAND = 4096
DISMISS_WAIT_SECONDS = 1.0
DISMISS_POLL_SECONDS = 0.05
DISMISS_DEADLINE_MARGIN = 0.1
CTRL_D_PAUSE_SECONDS = 0.1
QUOTA_HEADER = "Antigravity CLI  quota limit reached"
QUOTA_SELECTED = "> Add AI credits"
QUOTA_NOT_NOW = "  Not now"
QUOTA_KEYBOARD = "Keyboard: ↑/↓ Navigate  enter Select  esc Close"
KEYBOARD_PREFIX = "Keyboard:"
QUOTA_MAX_BODY_LINES = 14
DIALOG_CLOSED_PREFIX = "closed the quota dialog"
DIALOG_STAYED_OPEN = (
    "sent Escape to close the quota dialog, but the dialog stayed open; "
    "close the dialog and retry, or press Ctrl-D twice in its terminal"
)


REFUSAL_FORMAT = (
    "refused|#{session_attached}|#{pane_in_mode}|"
    "#{server_sessions}|#{session_windows}|#{window_panes}"
)
OWNERSHIP_REASONS: Mapping[Ownership, str] = {
    "mismatch": (
        "the worker's terminal, socket or process was replaced; no input sent; retry, "
        "and if it stays this way, press Ctrl-D twice in the worker's own terminal"
    ),
    "native-exited": (
        "the worker's process exited but its terminal has not; retry, and if it stays open, "
        "close that terminal by hand"
    ),
    "unverified": (
        "the worker's terminal could not be verified; retry, and if it stays this way, "
        "press Ctrl-D twice in the worker's own terminal"
    ),
}
PROMPT_REFUSED = (
    "the worker's input line holds a draft, a dialog is open, or the prompt is not "
    "recognized; clear the draft or close the dialog and retry, or press Ctrl-D twice in its "
    "terminal"
)


class Refused(Exception):
    def __init__(
        self,
        reason: str,
        *,
        dialog_closed: bool = False,
        escape_sent: bool = False,
        exit_started: bool = False,
    ) -> None:
        super().__init__(reason)
        self.dialog_closed = dialog_closed
        self.escape_sent = escape_sent
        self.exit_started = exit_started


class UncertainSend(OSError):
    def __init__(self, message: str, *, dialog_closed: bool = False) -> None:
        super().__init__(message)
        self.dialog_closed = dialog_closed


@dataclass(frozen=True)
class QuitOutcome:
    refused: str | None = None
    dialog_closed: bool = False
    escape_sent: bool = False
    exit_started: bool = False


@dataclass(frozen=True)
class SendState:
    dialog_closed: bool = False
    exit_started: bool = False


def post_escape_reason(reason: str, *, dialog_closed: bool) -> str:
    adjusted = reason.replace("; no input sent;", "; no Ctrl-D sent;")
    return f"{DIALOG_CLOSED_PREFIX}; {adjusted}" if dialog_closed else adjusted


def post_send_refusal(reason: str, state: SendState) -> str:
    if not state.dialog_closed and not state.exit_started:
        return reason
    replacement = "; no second Ctrl-D sent;" if state.exit_started else "; no Ctrl-D sent;"
    adjusted = reason.replace("; no input sent;", replacement)
    if state.exit_started:
        adjusted = (
            f"first Ctrl-D was sent, then refused before the second Ctrl-D: {adjusted}; "
            "it will not be sent again; if the worker stays open, press Ctrl-D twice in its "
            "terminal and retry"
        )
    if state.dialog_closed and not adjusted.startswith(DIALOG_CLOSED_PREFIX):
        return f"{DIALOG_CLOSED_PREFIX}; {adjusted}"
    return adjusted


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
        try:
            ready = left > 0 and bool(select.select([], [self.input], [], left)[1])
        except OSError as exc:
            raise Refused(OWNERSHIP_REASONS["unverified"]) from exc
        if not ready:
            raise Refused(
                "the worker's terminal did not answer in time; no input sent; retry, "
                "and if it stays this way, press Ctrl-D twice in the worker's own terminal"
            )
        try:
            written = os.write(self.input, raw)
        except OSError as exc:
            if exc.errno in (errno.EPIPE, errno.EAGAIN, errno.EWOULDBLOCK, errno.EBADF):
                raise Refused(OWNERSHIP_REASONS["unverified"]) from exc
            raise
        if written != len(raw):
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
RULE = re.compile(r"─{20,}")
CURSOR_VISIBLE = re.compile(rb"2\|([0-9]{1,3})\|1\n")
CURSOR_HIDDEN = re.compile(rb"(0|[1-9][0-9]{0,3})\|(0|[1-9][0-9]{0,3})\|0\n")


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


def empty_input_box(lines: list[str], row: int) -> bool:
    if row <= 0 or len(lines) <= row + 1:
        return False
    top, bottom = (SGR.sub("", lines[at]) for at in (row - 1, row + 1))
    typed = without_hint("\n".join(lines[:row]), lines[row])
    box = f"{top}\n{typed.rstrip(' ')}\n{bottom}"
    return top == bottom and re.fullmatch(r"─{20,}\n>\n─{20,}", box) is not None


def has_quota_dialog_body(lines: list[str]) -> bool:
    plain = [SGR.sub("", line).rstrip(" ") for line in lines]
    header = next(
        (
            idx
            for idx in range(len(plain) - 1, 2, -1)
            if plain[idx] == QUOTA_HEADER and empty_input_box(lines, idx - 2)
        ),
        None,
    )
    if header is None:
        return False
    limit = min(len(plain), header + QUOTA_MAX_BODY_LINES + 1)
    keyboard = next(
        (idx for idx in range(header + 1, limit) if plain[idx] == QUOTA_KEYBOARD),
        None,
    )
    if keyboard is None:
        return False
    body = plain[header + 1 : keyboard]
    has_rule = any(RULE.fullmatch(line) for line in (*body, *plain[keyboard + 1 :]))
    selected = [line for line in body if line.startswith(">")]
    return not has_rule and selected == [QUOTA_SELECTED] and QUOTA_NOT_NOW in body


def has_quota_dialog(screen: bytes) -> bool:
    return has_quota_dialog_body(screen.decode("utf-8", errors="replace").split("\n"))


def prompt_row(screen: bytes, cursor: bytes) -> int | None:
    report = CURSOR_VISIBLE.fullmatch(cursor)
    if report is None or (row := int(report[1])) == 0:
        return None
    lines = screen.decode("utf-8", errors="replace").split("\n")
    if not empty_input_box(lines, row):
        return None
    if has_quota_dialog_body(lines):
        return None
    for line in lines[row + 2 :]:
        plain = SGR.sub("", line)
        if plain.rstrip(" ") == QUOTA_HEADER or plain.lstrip(" ").startswith(KEYBOARD_PREFIX):
            return None
    return row


def prompt_line(screen: bytes, row: int) -> bytes:
    lines = screen.split(b"\n")
    return lines[row] if 0 <= row < len(lines) else b""


def quota_dialog(screen: bytes, cursor: bytes) -> tuple[int, int] | None:
    report = CURSOR_HIDDEN.fullmatch(cursor)
    if report is None:
        return None
    lines = screen.decode("utf-8", errors="replace").split("\n")
    return (int(report[1]), int(report[2])) if has_quota_dialog_body(lines) else None


def guard(
    witness: TerminalWitness,
    *,
    attached: int,
    row: int | None = None,
    cursor: tuple[int, int, int] | None = None,
) -> str:
    if row is not None and cursor is not None:
        raise ValueError("guard accepts either row or cursor, not both")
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
    elif cursor is not None:
        cursor_x, cursor_y, cursor_flag = cursor
        checks += (("cursor_flag", cursor_flag), ("cursor_x", cursor_x), ("cursor_y", cursor_y))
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


def read_pane_screen(
    witness: TerminalWitness, control: Control, pane: str, deadline: float
) -> tuple[bytes, bytes]:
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
    return screen.stdout, cursor.stdout


def require_prompt(
    witness: TerminalWitness, control: Control, pane: str, deadline: float
) -> tuple[int, bytes]:
    screen, cursor = read_pane_screen(witness, control, pane, deadline)
    if (row := prompt_row(screen, cursor)) is None:
        raise Refused(PROMPT_REFUSED)
    return row, prompt_line(screen, row)


def require_second_prompt(
    witness: TerminalWitness,
    control: Control,
    deadline: float,
    *,
    expected_row: int,
    expected_line: bytes,
) -> None:
    pane = witness.pane.pane.decode("ascii")
    screen, cursor = read_pane_screen(witness, control, pane, deadline)
    if (
        prompt_row(screen, cursor) != expected_row
        or prompt_line(screen, expected_row) != expected_line
    ):
        raise Refused(PROMPT_REFUSED)


def require_prompt_or_quota(
    witness: TerminalWitness, control: Control, pane: str, deadline: float
) -> tuple[tuple[int, bytes] | None, tuple[int, int] | None]:
    screen, cursor = read_pane_screen(witness, control, pane, deadline)
    if (row := prompt_row(screen, cursor)) is not None:
        return (row, prompt_line(screen, row)), None
    if (hidden := quota_dialog(screen, cursor)) is not None:
        return None, hidden
    raise Refused(PROMPT_REFUSED)


def send_escape(
    witness: TerminalWitness,
    control: Control,
    pane: str,
    cursor: tuple[int, int],
) -> None:
    cx, cy = cursor
    try:
        control.send(
            f"if-shell -F -t {pane} '{guard(witness, attached=1, cursor=(cx, cy, 0))}' "
            f"{{ send-keys -t {pane} Escape ; display-message -p dismissed }} "
            f"{{ display-message -p -t {pane} '{REFUSAL_FORMAT}' }}"
        )
        while True:
            ok, output = control.reply()
            if not ok:
                raise Refused(OWNERSHIP_REASONS["unverified"], escape_sent=True)
            if output == b"dismissed\n":
                return
            if reason := refusal(output, attached=1):
                raise Refused(reason)
    except Refused:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise Refused(OWNERSHIP_REASONS["unverified"], escape_sent=True) from exc


def wait_for_prompt(
    witness: TerminalWitness,
    control: Control,
    pane: str,
    deadline: float,
) -> int:
    now = time.monotonic()
    cap = (
        deadline - DISMISS_DEADLINE_MARGIN if deadline - now > DISMISS_DEADLINE_MARGIN else deadline
    )
    wait_until = min(cap, now + DISMISS_WAIT_SECONDS)
    last_screen: tuple[bytes, bytes] | None = None
    while True:
        try:
            screen, cursor = read_pane_screen(witness, control, pane, deadline)
        except Refused as exc:
            dialog_closed = last_screen is not None and not has_quota_dialog(last_screen[0])
            reason = post_escape_reason(str(exc), dialog_closed=dialog_closed)
            raise Refused(reason, dialog_closed=dialog_closed, escape_sent=True) from exc
        last_screen = (screen, cursor)
        if (row := prompt_row(screen, cursor)) is not None:
            return row
        remaining = wait_until - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(DISMISS_POLL_SECONDS, remaining))
    if last_screen is not None and has_quota_dialog(last_screen[0]):
        raise Refused(DIALOG_STAYED_OPEN, dialog_closed=False, escape_sent=True)
    raise Refused(
        post_escape_reason(PROMPT_REFUSED, dialog_closed=True),
        dialog_closed=True,
        escape_sent=True,
    )


def dismiss_quota_dialog(
    witness: TerminalWitness,
    control: Control,
    deadline: float,
    *,
    hidden: tuple[int, int],
    busy: Callable[[], str | None],
) -> tuple[int, bytes]:
    pane = witness.pane.pane.decode("ascii")
    send_escape(witness, control, pane, hidden)
    wait_for_prompt(witness, control, pane, deadline)
    try:
        require_owned(witness, control, deadline)
        if (reason := busy()) is not None:
            raise Refused(reason)
        return require_prompt(witness, control, pane, deadline)
    except Refused as exc:
        raise Refused(
            post_escape_reason(str(exc), dialog_closed=True),
            dialog_closed=True,
            escape_sent=True,
        ) from exc


def send_ctrl_d(
    witness: TerminalWitness,
    control: Control,
    row: int,
    *,
    final: bool,
    state: SendState,
) -> None:
    pane = witness.pane.pane.decode("ascii")
    if final:
        action = (
            f"set-hook -gu session-closed ; set-option -s exit-empty on ; "
            f"send-keys -t {pane} C-d ; display-message -p requested"
        )
        expected = b"requested\n"
    else:
        action = f"send-keys -t {pane} C-d ; display-message -p pressed"
        expected = b"pressed\n"
    try:
        control.send(
            f"if-shell -F -t {pane} '{guard(witness, attached=1, row=row)}' "
            f"{{ {action} }} {{ display-message -p -t {pane} '{REFUSAL_FORMAT}' }}"
        )
        while True:
            ok, output = control.reply()
            if not ok:
                raise OSError("private terminal control request failed")
            if output == expected:
                return
            if reason := refusal(output, attached=1):
                raise Refused(
                    post_send_refusal(reason, state),
                    dialog_closed=state.dialog_closed,
                    escape_sent=state.dialog_closed,
                    exit_started=state.exit_started,
                )
    except Refused as exc:
        if (state.dialog_closed and not exc.dialog_closed) or (
            state.exit_started and not exc.exit_started
        ):
            raise Refused(
                post_send_refusal(str(exc), state),
                dialog_closed=state.dialog_closed,
                escape_sent=state.dialog_closed,
                exit_started=state.exit_started,
            ) from exc
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if state.dialog_closed:
            raise UncertainSend(str(exc), dialog_closed=True) from exc
        raise


def send_quit(
    witness: TerminalWitness,
    control: Control,
    deadline: float,
    *,
    busy: Callable[[], str | None],
    claim: Callable[[], str | None],
) -> bool:
    pane = witness.pane.pane.decode("ascii")
    require_owned(witness, control, deadline)
    require_prompt_or_quota(witness, control, pane, deadline)
    for check in (busy, claim):
        if (reason := check()) is not None:
            raise Refused(reason)
    require_owned(witness, control, deadline)
    prompt, hidden = require_prompt_or_quota(witness, control, pane, deadline)
    dialog_closed = hidden is not None
    if hidden is not None:
        prompt = dismiss_quota_dialog(witness, control, deadline, hidden=hidden, busy=busy)
    if prompt is None:
        raise Refused(PROMPT_REFUSED)
    row, expected_line = prompt
    first_state = SendState(dialog_closed=dialog_closed, exit_started=False)
    send_ctrl_d(witness, control, row, final=False, state=first_state)
    second_state = SendState(dialog_closed=dialog_closed, exit_started=True)
    if (pause := min(CTRL_D_PAUSE_SECONDS, deadline - time.monotonic())) > 0:
        time.sleep(pause)
    try:
        require_owned(witness, control, deadline)
        if (reason := busy()) is not None:
            raise Refused(reason)
        require_second_prompt(
            witness, control, deadline, expected_row=row, expected_line=expected_line
        )
    except Refused as exc:
        raise Refused(
            post_send_refusal(str(exc), second_state),
            dialog_closed=dialog_closed,
            escape_sent=dialog_closed,
            exit_started=True,
        ) from exc
    send_ctrl_d(witness, control, row, final=True, state=second_state)
    return dialog_closed


def request_quit(
    witness: TerminalWitness,
    env: Mapping[str, str],
    deadline: float,
    *,
    busy: Callable[[], str | None],
    claim: Callable[[], str | None],
) -> QuitOutcome:
    try:
        with connect(witness, env, deadline) as control:
            dialog_closed = send_quit(witness, control, deadline, busy=busy, claim=claim)
    except Refused as exc:
        return QuitOutcome(
            str(exc),
            dialog_closed=exc.dialog_closed,
            escape_sent=exc.escape_sent,
            exit_started=exc.exit_started,
        )
    return QuitOutcome(
        None, dialog_closed=dialog_closed, escape_sent=dialog_closed, exit_started=True
    )
