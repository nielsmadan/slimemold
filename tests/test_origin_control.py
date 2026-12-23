import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from origin_observer_fixture import input_idle
from slimemold import attempt_origin_shutdown, origin_terminal
from slimemold.attempt_origin_shutdown import Processes, observe
from slimemold.codex_transport import executable_image
from slimemold.origin_control import request_quit
from slimemold.origin_terminal import TerminalWitness, identity, read_pane
from slimemold.private_terminal import PrivateTerminalSpawner, stop_bootstrap
from slimemold.resource_sample import ProcessReading

pytestmark = pytest.mark.skipif(
    sys.platform not in ("darwin", "linux"), reason="requires Darwin or Linux process observation"
)

NATIVE_STUB = """
import sys, time
from pathlib import Path
rule = '─' * 40
print(rule, '>' + sys.argv[1], rule, '? for shortcuts   Gemini 3.6 Flash · medium', sep='\\n')
sys.stdout.write('\\x1b[2;3H')
sys.stdout.flush()
Path('ready').touch()
Path('received').write_text(sys.stdin.readline())
while not Path('exit-stub').is_file():
    time.sleep(0.01)
"""


def proc_reading(pid: int) -> ProcessReading:
    directory = Path("/proc") / str(pid)
    try:
        fields = (directory / "stat").read_text().rpartition(") ")[2].split()
        return ProcessReading(
            pid, int(fields[1]), int(fields[19]), 0, 0, "stub", directory.stat().st_uid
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

    def quit(self, idle: bool, before_send: Callable[[], None]) -> str:
        return request_quit(self.witness, self.env, time.monotonic() + 3, lambda: idle, before_send)

    def assert_no_quit(self) -> None:
        assert not (self.home / "received").exists()
        assert observe(self.witness) == Processes("live", "live", "live")


@contextmanager
def private_terminal(draft: str = "") -> Iterator[Fixture]:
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
        socket = home / "origin.sock"
        terminal = launcher._owned_terminal(
            (sys.executable, "-I", "-c", NATIVE_STUB, draft), socket, "fixture"
        )
        root = terminal.root
        try:
            wait_for((home / "ready").is_file)
            pane = read_pane(
                socket, terminal.source, root.pid, launcher._client, time.monotonic() + 1
            )
            image = (
                proc_image(pane.process.pid)
                if sys.platform == "linux"
                else executable_image(pane.process.pid)
            )
            assert image is not None
            witness = TerminalWitness(
                socket, terminal.source, identity(root.pid).birth_us, pane, pane.process, image
            )
            fixture = Fixture(home, tmux, env, launcher, root, witness)
            wait_for(lambda: fixture.fmt("#{cursor_x}|#{cursor_y}") == b"2|1")
            yield fixture
        finally:
            if root.poll() is None:
                stop_bootstrap(root)


def test_owned_control_connection_submits_quit() -> None:
    with private_terminal() as terminal:
        assert terminal.quit(True, lambda: None) == "submitted"
        (terminal.home / "exit-stub").touch()
        assert terminal.root.wait(timeout=2) == 0
        assert (terminal.home / "received").read_text() == "/quit\n"


def unexpected_claim() -> None:
    pytest.fail("unsafe native input reached the submission claim")


@pytest.mark.parametrize(("idle", "draft"), [(False, ""), (True, " draft input")])
def test_busy_or_nonempty_prompt_stops_before_claim(idle: bool, draft: str) -> None:
    with private_terminal(draft) as terminal:
        assert (
            terminal.quit(idle, unexpected_claim) == "native input is not verified idle and empty"
        )
        terminal.assert_no_quit()


def test_unfinished_other_conversation_keeps_owned_terminal_live() -> None:
    first: dict[str, object] = {
        "event": "PreInvocation",
        "root": "first",
        "session": "first",
        "binding": "A",
        "invocation": 0,
    }
    later = {**first, "root": "later", "session": "later", "binding": "B"}
    events = [first, later, {**later, "event": "Stop", "idle": True}]
    with private_terminal() as terminal:
        assert terminal.quit(input_idle(events, 1), unexpected_claim) == (
            "native input is not verified idle and empty"
        )
        terminal.assert_no_quit()


@pytest.mark.parametrize("change", ["mode", "cursor", "client"])
def test_owned_control_connection_rechecks_pane_at_action(change: str) -> None:
    with private_terminal() as terminal, ExitStack() as cleanup:
        pane = terminal.pane

        def change_target() -> None:
            if change == "mode":
                terminal.command("copy-mode", "-t", pane)
            elif change == "cursor":
                terminal.command("send-keys", "-t", pane, "-l", " ")
                wait_for(lambda: terminal.fmt("#{cursor_x}") == b"3")
            else:
                client = cleanup.enter_context(
                    subprocess.Popen(
                        (
                            terminal.tmux,
                            "-S",
                            str(terminal.witness.socket),
                            "-N",
                            "-C",
                            "attach-session",
                            "-E",
                            "-f",
                            "ignore-size",
                            "-t",
                            "fixture",
                        ),
                        env=terminal.env,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                )
                cleanup.callback(stop_bootstrap, client)
                wait_for(lambda: terminal.fmt("#{session_attached}") == b"2")

        assert terminal.quit(True, change_target) == "terminal identity changed at action"
        terminal.assert_no_quit()
