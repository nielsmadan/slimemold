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

from slimemold.codex_transport import executable_image
from slimemold.origin_control import request_quit
from slimemold.origin_terminal import TerminalWitness, identity, read_pane
from slimemold.private_terminal import PrivateTerminalSpawner, stop_bootstrap

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Darwin process identity")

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
            image = executable_image(pane.process.pid)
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


@pytest.mark.parametrize(("idle", "draft"), [(False, ""), (True, " draft input")])
def test_busy_or_nonempty_prompt_stops_before_claim(idle: bool, draft: str) -> None:
    def unexpected() -> None:
        pytest.fail("unsafe native input reached the submission claim")

    with private_terminal(draft) as terminal:
        assert terminal.quit(idle, unexpected) == "native input is not verified idle and empty"
        assert not (terminal.home / "received").exists()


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
        assert not (terminal.home / "received").exists()
