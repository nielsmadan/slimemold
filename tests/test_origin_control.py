import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import pytest

from slimemold.codex_transport import executable_image
from slimemold.origin_control import request_quit
from slimemold.origin_terminal import TerminalWitness, identity, read_pane
from slimemold.private_terminal import PrivateTerminalSpawner, stop_bootstrap

NATIVE_STUB = """
import sys, time
from pathlib import Path
rule = '─' * 40
print(rule, '>', rule, '? for shortcuts   Gemini 3.6 Flash · medium', sep='\\n')
sys.stdout.write('\\x1b[2;3H')
sys.stdout.flush()
Path('ready').touch()
Path('received').write_text(sys.stdin.readline())
while not Path('exit-stub').is_file():
    time.sleep(0.01)
"""


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin process identity")
def test_owned_control_connection_rechecks_pane_at_action() -> None:
    if (tmux := shutil.which("tmux")) is None:
        pytest.skip("private tmux unavailable")
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        home = Path(temp).resolve()
        exercise_control(home, tmux)


def exercise_control(home: Path, tmux: str) -> None:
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
        (sys.executable, "-I", "-c", NATIVE_STUB), socket, "fixture"
    )
    root = terminal.root
    try:
        deadline = time.monotonic() + 2
        while not (home / "ready").is_file() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (home / "ready").is_file()
        pane = read_pane(socket, terminal.source, root.pid, launcher._client, deadline)
        image = executable_image(pane.process.pid)
        assert image is not None
        witness = TerminalWitness(
            socket, terminal.source, identity(root.pid).birth_us, pane, pane.process, image
        )
        target = pane.pane.decode("ascii")

        def change_pane() -> None:
            changed = launcher._client(socket, ("copy-mode", "-t", target), time.monotonic() + 1)
            assert changed.returncode == 0

        refused = request_quit(witness, env, time.monotonic() + 2, lambda: True, change_pane)
        assert refused == "terminal identity changed at action"
        assert not (home / "received").exists()
        reset = launcher._client(
            socket, ("send-keys", "-t", target, "-X", "cancel"), time.monotonic() + 1
        )
        assert reset.returncode == 0
        assert (
            request_quit(witness, env, time.monotonic() + 2, lambda: True, lambda: None)
            == "submitted"
        )
        (home / "exit-stub").touch()
        assert root.wait(timeout=2) == 0
        assert (home / "received").read_text() == "/quit\n"
    finally:
        if root.poll() is None:
            stop_bootstrap(root)
