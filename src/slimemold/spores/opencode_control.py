import os
import re
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Literal

from slimemold.runtime.launch_records import Kind
from slimemold.runtime.leftover_sessions import Generation, opencode_server_of
from slimemold.runtime.resource_sample import read_process_identity
from slimemold.runtime.self_exit import processes
from slimemold.scheduler.clock_io import child_environment
from slimemold.sessions.private_terminal import TerminalClient, binary, socket_id
from slimemold.spores import attempt_opencode
from slimemold.spores.attempt_members import ProcessPin
from slimemold.spores.attempt_origin import require_private_directory
from slimemold.spores.attempt_readiness import Call, UnreadableReport, opencode_row, report_problems
from slimemold.spores.dispatch_observation import read_report, report_environment
from slimemold.spores.origin_control import (
    REFUSAL_FORMAT,
    SGR,
    Control,
    Refused,
    refusal,
)
from slimemold.spores.origin_terminal import Mismatch, Ownership, Pane, identity, read_pane

EXIT_SECONDS = 5.0
SEND_SECONDS = 5.0
CTRL_C_PAUSE_SECONDS = 0.2
REPORT_SECONDS = 5.0
CURSOR_IDLE = re.compile(rb"5\|([1-9][0-9]{0,2})\|1\n")
BOTTOM_BORDER = re.compile(r"  ╹▀{20,}")

REASONS: Mapping[Ownership, str] = {
    "mismatch": (
        "the OpenCode worker's terminal, socket or process was replaced; no input sent; "
        "exit the worker manually and retry"
    ),
    "native-exited": (
        "the OpenCode worker exited but its terminal has not; retry, and if it stays open, "
        "close that terminal manually"
    ),
    "unverified": (
        "the OpenCode worker's terminal could not be verified; no input sent; retry, "
        "or exit the worker manually"
    ),
}
NO_WITNESS = (
    "no private terminal witness is saved for this OpenCode attempt; no input sent. "
    "Exit the worker manually and retry to record its exit"
)
PROMPT_REFUSED = (
    "the OpenCode worker's prompt is busy, holds a draft, or is not recognized; "
    "wait for it to go idle or clear the draft and retry"
)


@dataclass(frozen=True)
class QuitOutcome:
    refused: str | None = None
    exit_started: bool = False


def guard(
    start: attempt_opencode.Start,
    witness: attempt_opencode.TerminalWitness,
    *,
    attached: int,
    row: int | None = None,
) -> str:
    if start.terminal is None or start.pane is None:
        raise ValueError("incomplete OpenCode launch evidence")
    checks: tuple[tuple[str, int | str], ...] = (
        ("pid", start.terminal.pid),
        ("server_sessions", 1),
        ("session_id", witness.session.decode("ascii")),
        ("session_name", witness.name),
        ("session_windows", 1),
        ("window_panes", 1),
        ("pane_id", witness.pane.decode("ascii")),
        ("pane_pid", start.pane.pid),
        ("pane_dead", 0),
        ("pane_in_mode", 0),
        ("session_attached", attached),
    )
    if row is not None:
        checks += (("cursor_flag", 1), ("cursor_x", 5), ("cursor_y", row))
    condition = "1"
    for key, value in checks:
        condition = f"#{{&&:{condition},#{{==:#{{{key}}},{value}}}}}"
    return condition


def _server_matches(
    start: attempt_opencode.Start, witness: attempt_opencode.TerminalWitness
) -> Ownership:
    if start.server is None or start.pane is None:
        return "owned"
    table = processes()
    if not start.server.live(table):
        return "native-exited"
    if not opencode_server_of(start.pane.pid, start.server.pid, table):
        return "mismatch"
    try:
        info = read_process_identity(start.server.pid)
    except ProcessLookupError:
        return "native-exited"
    matches = (
        info.uid == os.getuid()
        and info.started_us // 1_000_000 == start.server.started_at
        and (witness.server_birth_us is None or info.started_us == witness.server_birth_us)
    )
    return "owned" if matches else "mismatch"


def probe_opencode(
    start: attempt_opencode.Start,
    witness: attempt_opencode.TerminalWitness,
    client: TerminalClient,
    deadline: float,
) -> Ownership:
    if start.terminal is None or start.pane is None:
        return "mismatch"
    try:
        if time.monotonic() >= deadline:
            return "unverified"
        state = _server_matches(start, witness)
        if state == "owned":
            tmux_id = identity(start.terminal.pid)
            pane_id = identity(start.pane.pid)
            if (
                socket_id(witness.socket) != witness.source
                or tmux_id.birth_us != witness.tmux_birth_us
                or tmux_id.birth_us // 1_000_000 != start.terminal.started_at
                or pane_id.birth_us != witness.pane_birth_us
                or pane_id.birth_us // 1_000_000 != start.pane.started_at
                or pane_id.parent != start.terminal.pid
                or read_pane(witness.socket, witness.source, start.terminal.pid, client, deadline)
                != Pane(witness.session, witness.pane, pane_id, witness.name)
                or identity(start.terminal.pid).birth_us != witness.tmux_birth_us
            ):
                raise Mismatch("private OpenCode terminal changed")
            state = _server_matches(start, witness)
            if state == "owned" and socket_id(witness.socket) != witness.source:
                raise Mismatch("private OpenCode socket changed")
        return state if time.monotonic() < deadline else "unverified"
    except (Mismatch, ProcessLookupError):
        with suppress(OSError, ValueError):
            if time.monotonic() < deadline and _server_matches(start, witness) == "native-exited":
                return "native-exited" if time.monotonic() < deadline else "unverified"
        return "mismatch"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unverified"


def empty_opencode_prompt(screen: bytes, cursor: bytes) -> int | None:
    report = CURSOR_IDLE.fullmatch(cursor)
    if report is None:
        return None
    row = int(report[1])
    lines = [SGR.sub("", line) for line in screen.decode("utf-8", errors="replace").split("\n")]
    if row <= 0 or row >= len(lines) or lines[row].rstrip(" ") != "  ┃":
        return None
    if not _blank_above(lines, row):
        return None
    border = _border_below(lines, row)
    if border is None or border + 1 >= len(lines):
        return None
    status = lines[border + 1]
    return row if ("ctrl+p commands" in status and "esc interrupt" not in status) else None


def _blank_above(lines: list[str], row: int) -> bool:
    for idx in range(row - 1, -1, -1):
        stripped = lines[idx].rstrip(" ")
        if stripped == "  ┃":
            continue
        if stripped.startswith("  ┃"):
            return False
        return idx < row - 1
    return False


def _border_below(lines: list[str], row: int) -> int | None:
    nonempty: int | None = None
    for idx in range(row + 1, min(len(lines), row + 6)):
        stripped = lines[idx].rstrip(" ")
        if BOTTOM_BORDER.fullmatch(stripped):
            return idx if nonempty == idx - 1 else None
        if stripped == "  ┃":
            if nonempty is not None:
                return None
            continue
        if stripped.startswith("  ┃  ") and nonempty is None and " · " in stripped:
            nonempty = idx
            continue
        return None
    return None


@contextmanager
def connect(
    start: attempt_opencode.Start,
    witness: attempt_opencode.TerminalWitness,
    env: Mapping[str, str],
    deadline: float,
) -> Iterator[Control]:
    if start.terminal is None or start.pane is None:
        raise Refused(REASONS["mismatch"])
    try:
        tmux_id = identity(start.terminal.pid)
        original = (
            socket_id(witness.socket) == witness.source
            and tmux_id.birth_us == witness.tmux_birth_us
            and tmux_id.birth_us // 1_000_000 == start.terminal.started_at
        )
    except (Mismatch, ProcessLookupError):
        original = False
    if not original:
        raise Refused(REASONS["mismatch"])
    pane = witness.pane.decode("ascii")
    session = witness.session.decode("ascii")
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
            pane,
            guard(start, witness, attached=0),
            f"attach-session -E -f ignore-size -t '{session}'",
            f"display-message -p -t {pane} '{REFUSAL_FORMAT}'",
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
                raise Refused(REASONS["mismatch"])
            attached, output = control.reply()
            if reason := refusal(output, attached=0):
                raise Refused(reason)
            if not attached or output:
                raise OSError("private terminal control attach failed")
            yield control
        finally:
            if process.poll() is None:
                process.kill()


def _require_owned(
    start: attempt_opencode.Start,
    witness: attempt_opencode.TerminalWitness,
    control: Control,
    deadline: float,
) -> None:
    try:
        state = probe_opencode(start, witness, control.query, deadline)
    except (OSError, ValueError, subprocess.SubprocessError):
        state = "unverified"
    if state != "owned":
        raise Refused(REASONS.get(state, REASONS["unverified"]))


def _read_screen(
    witness: attempt_opencode.TerminalWitness,
    control: Control,
    deadline: float,
) -> tuple[bytes, bytes]:
    pane = witness.pane.decode("ascii")
    try:
        screen = control.query(witness.socket, ("capture-pane", "-p", "-e", "-t", pane), deadline)
        cursor = control.query(
            witness.socket,
            ("display-message", "-p", "-t", pane, "#{cursor_x}|#{cursor_y}|#{cursor_flag}"),
            deadline,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise Refused(REASONS["unverified"]) from exc
    if screen.returncode or cursor.returncode:
        raise Refused(REASONS["unverified"])
    return screen.stdout, cursor.stdout


def _require_prompt(
    witness: attempt_opencode.TerminalWitness,
    control: Control,
    deadline: float,
) -> int:
    screen, cursor = _read_screen(witness, control, deadline)
    if (row := empty_opencode_prompt(screen, cursor)) is None:
        raise Refused(PROMPT_REFUSED)
    return row


class _RefusedUnsent(Refused):
    pass


def _send_key(  # noqa: PLR0913
    start: attempt_opencode.Start,
    witness: attempt_opencode.TerminalWitness,
    control: Control,
    key: str,
    *,
    final: bool,
    row: int | None = None,
    exit_started: bool = False,
) -> None:
    pane = witness.pane.decode("ascii")
    action = (
        f"set-hook -gu session-closed ; set-option -s exit-empty on ; "
        f"send-keys -t {pane} {key} ; display-message -p requested"
        if final
        else f"send-keys -t {pane} {key} ; display-message -p pressed"
    )
    expected = b"requested\n" if final else b"pressed\n"
    control.send(
        f"if-shell -F -t {pane} '{guard(start, witness, attached=1, row=row)}' "
        f"{{ {action} }} {{ display-message -p -t {pane} '{REFUSAL_FORMAT}' }}"
    )
    while True:
        ok, output = control.reply()
        if not ok:
            raise OSError("private terminal control request failed")
        if output == expected:
            return
        if reason := refusal(output, attached=1):
            if exit_started:
                reason = (
                    f"first Ctrl-C was sent, then refused before the second Ctrl-C: {reason}; "
                    "it will not be sent again; if the worker stays open, exit it manually"
                )
                raise Refused(reason)
            raise _RefusedUnsent(reason)


def send_quit(  # noqa: PLR0913
    start: attempt_opencode.Start,
    witness: attempt_opencode.TerminalWitness,
    control: Control,
    deadline: float,
    *,
    mode: Literal["idle", "failed"],
    busy: Callable[[], str | None],
    claim: Callable[[], str | None],
    mark_sending: Callable[[], None],
) -> None:
    _require_owned(start, witness, control, deadline)
    if mode == "idle":
        _require_prompt(witness, control, deadline)
        if (reason := busy()) is not None:
            raise Refused(reason)
    if (reason := claim()) is not None:
        raise Refused(reason)
    _require_owned(start, witness, control, deadline)
    if mode == "idle":
        row = _require_prompt(witness, control, deadline)
        if (reason := busy()) is not None:
            raise Refused(reason)
        mark_sending()
        _send_key(start, witness, control, "C-d", final=True, row=row)
        return
    mark_sending()
    _send_key(start, witness, control, "C-c", final=False)
    if (pause := min(CTRL_C_PAUSE_SECONDS, deadline - time.monotonic())) > 0:
        time.sleep(pause)
    if not live_generations(start) or (
        start.server is not None and not start.server.live(processes())
    ):
        return
    _require_owned(start, witness, control, deadline)
    _send_key(start, witness, control, "C-c", final=True, exit_started=True)


def request_quit(  # noqa: PLR0913
    start: attempt_opencode.Start,
    witness: attempt_opencode.TerminalWitness,
    env: Mapping[str, str],
    deadline: float,
    *,
    mode: Literal["idle", "failed"],
    busy: Callable[[], str | None],
    claim: Callable[[], str | None],
) -> QuitOutcome:
    exit_started = False

    def mark_sending() -> None:
        nonlocal exit_started
        exit_started = True

    try:
        require_private_directory(witness.socket.parent.lstat())
        with connect(start, witness, env, deadline) as control:
            send_quit(
                start,
                witness,
                control,
                deadline,
                mode=mode,
                busy=busy,
                claim=claim,
                mark_sending=mark_sending,
            )
    except _RefusedUnsent as exc:
        return QuitOutcome(str(exc), exit_started=False)
    except Refused as exc:
        return QuitOutcome(str(exc), exit_started=exit_started)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if exit_started:
            return QuitOutcome(None, exit_started=True)
        return QuitOutcome(f"the OpenCode quit could not be prepared ({exc}); no input sent; retry")
    return QuitOutcome(None, exit_started=True)


def _idle_problem(row: dict[str, object] | None) -> str | None:
    if row is None:
        return "HooklineSinker has no record of the OpenCode worker's session"
    phase = row.get("phase")
    if phase != "idle":
        return f"HooklineSinker reports the OpenCode worker as {phase}; retry when idle"
    activity = row.get("activity")
    if (
        not isinstance(activity, dict)
        or type(subagents := activity.get("subagents")) is not int
        or subagents < 0
    ):
        return "HooklineSinker reports incomplete OpenCode activity"
    if subagents > 0:
        return "HooklineSinker reports the OpenCode worker has subagents running"
    return None


def opencode_busy_reason(
    attempt: str,
    start: attempt_opencode.Start,
    session: str,
    env: Mapping[str, str],
    *,
    call: Call | None = None,
) -> str | None:
    if start.server is None:
        return "OpenCode server process is not recorded"
    deadline = time.monotonic() + REPORT_SECONDS
    try:
        if call is None:
            report = read_report(
                ("hooklinesinker", "sessions", "--json"),
                report_environment(env),
                lambda: max(0.0, deadline - time.monotonic()),
            )
        else:
            report = call(("hooklinesinker", "sessions", "--json"))
        if report_problems(report):
            return "HooklineSinker's session report has problems"
        pin = ProcessPin(Kind.OPENCODE, "child", attempt, start.server.pid, start.server.started_at)
        row = opencode_row(report, session, pin, start.cwd)
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        RecursionError,
        UnreadableReport,
    ) as exc:
        return f"HooklineSinker could not verify the OpenCode session ({exc})"
    return _idle_problem(row)


def live_generations(start: attempt_opencode.Start) -> tuple[Generation, ...]:
    table = processes()
    if os.getpid() not in table:
        raise ValueError("incomplete process snapshot")
    return tuple(gen for gen in attempt_opencode.pinned_generations(start) if gen.live(table))


def cleanup_socket(witness: attempt_opencode.TerminalWitness) -> None:
    with suppress(OSError, ValueError):
        require_private_directory(witness.socket.parent.lstat())
        if socket_id(witness.socket) == witness.source:
            witness.socket.unlink(missing_ok=True)


def wait_for_exit(
    start: attempt_opencode.Start,
    witness: attempt_opencode.TerminalWitness | None,
    timeout: float,
) -> tuple[Generation, ...]:
    end = time.monotonic() + timeout
    while True:
        remaining = live_generations(start)
        if not remaining:
            if witness is not None:
                cleanup_socket(witness)
            return ()
        left = end - time.monotonic()
        if left <= 0:
            return remaining
        time.sleep(min(0.05, left))
