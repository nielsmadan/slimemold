import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from slimemold.adapters.codex.codex_transport import executable_image
from slimemold.runtime.resource_sample import ProcessReading
from slimemold.sessions.private_terminal import PrivateTerminalSpawner, stop_bootstrap
from slimemold.spores import attempt_origin_shutdown, origin_terminal
from slimemold.spores.attempt_origin_shutdown import Processes, observe
from slimemold.spores.origin_control import request_quit
from slimemold.spores.origin_terminal import TerminalWitness, identity, read_pane

pytestmark = pytest.mark.skipif(
    sys.platform not in ("darwin", "linux"), reason="requires Darwin or Linux process observation"
)

NATIVE_STUB = """
import os, select, sys, termios, time, tty
from pathlib import Path
rule = '─' * 40
print(rule, '>' + sys.argv[1], rule, 'AG | example-model medium | 3%', sep='\\n')
sys.stdout.write('\\x1b[2;3H')
sys.stdout.flush()
fd = sys.stdin.fileno()
old = termios.tcgetattr(fd)
tty.setcbreak(fd)
try:
    Path('ready').touch()
    hidden = False
    dialog = False
    ctrl_d = 0
    buf = ''
    while True:
        if not hidden and Path('hide-cursor').is_file():
            sys.stdout.write('\\x1b[?25l')
            sys.stdout.flush()
            hidden = True
        if not dialog and Path('open-dialog').is_file():
            sys.stdout.write('\\x1b[1;1H──── Select an option ' + '─' * 18 + '\\x1b[2;3H')
            sys.stdout.flush()
            dialog = True
        if not select.select([fd], [], [], 0.01)[0]:
            continue
        data = os.read(fd, 64)
        if not data:
            break
        done = False
        for byte in data:
            if byte == 4:
                ctrl_d += 1
                if ctrl_d == 2:
                    Path('received').write_text('C-d C-d\\n')
                    done = True
                    break
            elif byte in (10, 13):
                Path('received').write_text(buf + '\\n')
                done = True
                break
            elif byte in (8, 127):
                if buf:
                    buf = buf[:-1]
                    sys.stdout.write('\\b \\b')
                    sys.stdout.flush()
            elif 32 <= byte <= 126:
                ch = chr(byte)
                buf += ch
                sys.stdout.write(ch)
                sys.stdout.flush()
        if done:
            break
    while not Path('exit-stub').is_file():
        time.sleep(0.01)
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
"""


def proc_reading(pid: int) -> ProcessReading:
    directory = Path("/proc") / str(pid)
    try:
        fields = (directory / "stat").read_text().rpartition(") ")[2].split()
        if fields[0] == "Z":
            raise ProcessLookupError(pid)
        return ProcessReading(
            pid, int(fields[1]), int(fields[19]) * 10_000, 0, 0, "stub", directory.stat().st_uid
        )
    except FileNotFoundError as exc:
        raise ProcessLookupError(pid) from exc


def proc_image(pid: int) -> str:
    return os.readlink(f"/proc/{pid}/exe")


@pytest.fixture(autouse=True)
def process_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "linux":
        monkeypatch.setattr(origin_terminal, "read_process", proc_reading)
        monkeypatch.setattr(attempt_origin_shutdown, "read_process", proc_reading)
        monkeypatch.setattr(origin_terminal, "executable_image", proc_image)


def wait_for(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 1
    while not check():
        if time.monotonic() >= deadline:
            pytest.fail("private terminal did not reach the expected state")
        time.sleep(0.01)


@dataclass(frozen=True)
class Fixture:
    home: Path
    tmux: str
    env: dict[str, str]
    launcher: PrivateTerminalSpawner
    root: subprocess.Popen[bytes]
    witness: TerminalWitness

    @property
    def pane(self) -> str:
        return self.witness.pane.pane.decode("ascii")

    def command(self, *args: str) -> bytes:
        result = self.launcher._client(self.witness.socket, args, time.monotonic() + 1)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def fmt(self, expression: str) -> bytes:
        return self.command("display-message", "-t", self.pane, "-p", expression)

    def quit(self, busy: str | None, claim: Callable[[], str | None]) -> str | None:
        try:
            return request_quit(
                self.witness, self.env, time.monotonic() + 3, busy=lambda: busy, claim=claim
            ).refused
        except OSError as exc:
            pytest.fail(
                f"request_quit raised {type(exc).__name__}: {exc} "
                f"(errno={exc.errno}, root_poll={self.root.poll()}, "
                f"socket_exists={self.witness.socket.exists()})"
            )

    @contextmanager
    def attached(self, clients: bytes) -> Iterator[None]:
        with subprocess.Popen(
            (
                self.tmux,
                "-S",
                str(self.witness.socket),
                "-N",
                "-C",
                "attach-session",
                "-E",
                "-f",
                "ignore-size",
                "-t",
                self.witness.pane.name,
            ),
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as client:
            try:
                wait_for(lambda: self.fmt("#{session_attached}") == clients)
                yield
            finally:
                stop_bootstrap(client)

    def assert_no_quit(self) -> None:
        assert not (self.home / "received").exists()
        assert observe(self.witness) == Processes("live", "live", "live")


@contextmanager
def private_terminal(draft: str = "", name: str = "fixture") -> Iterator[Fixture]:
    if (tmux := shutil.which("tmux")) is None:
        pytest.skip("private tmux unavailable")
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        home = Path(temp).resolve()
        env = {
            "HOME": str(home),
            "XDG_STATE_HOME": str(home / "state"),
            "PATH": os.pathsep.join((str(Path(tmux).parent), os.defpath)),
            "TERM": "xterm-256color",
        }
        launcher = PrivateTerminalSpawner(
            home / "state/slimemold/clock", home, env, "fixture", executable=sys.executable
        )
        sock = home / "origin.sock"
        terminal = launcher._owned_terminal(
            (sys.executable, "-I", "-c", NATIVE_STUB, draft), sock, name
        )
        root = terminal.root
        try:
            wait_for((home / "ready").is_file)
            pane = read_pane(
                sock, terminal.source, root.pid, launcher._client, time.monotonic() + 1
            )
            image = (
                proc_image(pane.process.pid)
                if sys.platform == "linux"
                else executable_image(pane.process.pid)
            )
            assert image is not None
            witness = TerminalWitness(
                sock, terminal.source, identity(root.pid).birth_us, pane, pane.process, image
            )
            fixture = Fixture(home, tmux, env, launcher, root, witness)
            wait_for(lambda: fixture.fmt("#{cursor_x}|#{cursor_y}") == b"2|1")
            yield fixture
        finally:
            if root.poll() is None:
                stop_bootstrap(root)


def test_start_waits_for_a_server_that_does_not_listen_yet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = PrivateTerminalSpawner._client
    with tempfile.TemporaryDirectory(dir="/tmp") as temp, socket.socket(socket.AF_UNIX) as bound:
        early = [Path(temp) / "bound"]
        bound.bind(str(early[0]))

        def first_query_comes_early(
            self: PrivateTerminalSpawner, sock: Path, command: tuple[str, ...], deadline: float
        ) -> subprocess.CompletedProcess[bytes]:
            return client(self, early.pop() if early else sock, command, deadline)

        monkeypatch.setattr(PrivateTerminalSpawner, "_client", first_query_comes_early)
        with private_terminal() as terminal:
            assert observe(terminal.witness) == Processes("live", "live", "live")


GREY_HINT = " \x1b[90mAuto mode: safe commands approved\x1b[39m"


@pytest.mark.parametrize("hint", ["", GREY_HINT])
def test_owned_control_connection_submits_quit(hint: str) -> None:
    with private_terminal(hint) as terminal:
        assert terminal.quit(None, lambda: None) is None
        (terminal.home / "exit-stub").touch()
        assert terminal.root.wait(timeout=2) == 0
        assert (terminal.home / "received").read_text() == "C-d C-d\n"


def unexpected_claim() -> None:
    pytest.fail("unsafe native input reached the submission claim")


@pytest.mark.parametrize(
    ("busy", "draft", "reason"),
    [("mid-turn", "", "mid-turn"), (None, " draft input", "holds a draft")],
)
def test_busy_or_nonempty_prompt_stops_before_claim(
    busy: str | None, draft: str, reason: str
) -> None:
    with private_terminal(draft) as terminal:
        assert reason in (terminal.quit(busy, unexpected_claim) or "")
        terminal.assert_no_quit()


def test_refused_claim_sends_nothing() -> None:
    with private_terminal() as terminal:
        assert terminal.quit(None, lambda: "claimed elsewhere") == "claimed elsewhere"
        terminal.assert_no_quit()


def replaced(witness: TerminalWitness, part: str) -> TerminalWitness:
    pane, native = witness.pane, witness.native
    match part:
        case "server":
            return replace(witness, server_birth_us=witness.server_birth_us + 1)
        case "supervisor":
            process = replace(pane.process, birth_us=pane.process.birth_us + 1)
            return replace(witness, pane=replace(pane, process=process))
        case "native":
            return replace(witness, native=replace(native, birth_us=native.birth_us + 1))
        case "image":
            return replace(witness, image="/bin/other")
    return replace(witness, source=(witness.source[0], witness.source[1] + 1))


@pytest.mark.parametrize("part", ["server", "supervisor", "native", "image", "socket"])
def test_replaced_target_gets_no_input(part: str) -> None:
    with private_terminal() as terminal:
        other = replace(terminal, witness=replaced(terminal.witness, part))
        assert "was replaced" in (other.quit(None, unexpected_claim) or "")
        terminal.assert_no_quit()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("mode", "copy mode"),
        ("cursor", "holds a draft"),
        ("cursor_hidden", "holds a draft"),
        ("dialog", "dialog is open"),
        ("client", "client is attached"),
    ],
)
def test_owned_control_connection_rechecks_pane_at_action(change: str, reason: str) -> None:
    with private_terminal() as terminal, ExitStack() as cleanup:
        pane = terminal.pane

        def change_target() -> None:
            if change == "mode":
                terminal.command("copy-mode", "-t", pane)
            elif change == "cursor":
                terminal.command("send-keys", "-t", pane, "-l", " ")
                wait_for(lambda: terminal.fmt("#{cursor_x}") == b"3")
            elif change == "cursor_hidden":
                (terminal.home / "hide-cursor").touch()
                wait_for(lambda: terminal.fmt("#{cursor_flag}") == b"0")
            elif change == "dialog":
                (terminal.home / "open-dialog").touch()
                wait_for(
                    lambda: (
                        b"Select an option" in terminal.command("capture-pane", "-p", "-t", pane)
                        and terminal.fmt("#{cursor_x}|#{cursor_y}|#{cursor_flag}") == b"2|1|1"
                    )
                )
            else:
                cleanup.enter_context(terminal.attached(b"2"))

        assert reason in (terminal.quit(None, change_target) or "")
        terminal.assert_no_quit()


def test_hidden_cursor_is_refused() -> None:
    with private_terminal("\x1b[?25l") as terminal:
        wait_for(lambda: terminal.fmt("#{cursor_flag}") == b"0")
        reason = terminal.quit(None, unexpected_claim)
        assert reason is not None and "press Ctrl-D twice" in reason
        terminal.assert_no_quit()
