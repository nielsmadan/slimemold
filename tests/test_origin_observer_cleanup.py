import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

import pytest

from slimemold.attempt_origin import OriginStart
from slimemold.leftover_sessions import Generation
from slimemold.origin_observer import Budget, Handoff, OriginObserver, OriginProgram, Pane
from slimemold.private_terminal import OwnedTerminal, socket_id
from slimemold.resource_sample import read_process

COMMAND = """
import os
from pathlib import Path
Path('command.pid').write_text(str(os.getpid()))
os.execv('/bin/sleep', ['sleep', '20'])
"""


def birth(pid: int) -> int | None:
    try:
        return read_process(pid).started_us
    except ProcessLookupError:
        return None


def until(check: Callable[[], bool]) -> bool:
    end = time.monotonic() + 2
    while not check():
        if time.monotonic() >= end:
            return False
        time.sleep(0.01)
    return True


class DisposedObserver(OriginObserver):
    root: subprocess.Popen[bytes] | None = None
    source: tuple[int, int] | None = None
    launch_pane_id: int
    seen: dict[int, int | None]
    mode: str
    other: subprocess.Popen[bytes] | None = None
    other_pane: int | None = None
    replacement: tuple[int, int] | None = None

    def _owned_terminal(
        self, argv: tuple[str, ...], sock: Path, name: str, deadline: float | None = None
    ) -> OwnedTerminal:
        owned = super()._owned_terminal(argv, sock, name, deadline)
        self.root, self.source = owned.root, owned.source
        self.launch_pane_id = int(owned.pane[1:])
        return owned

    def _observe(
        self,
        handoff: Handoff,
        directory: int,
        argv: tuple[str, ...],
        budget: Budget,
        pane: Callable[[], Pane],
    ) -> Generation | None:
        assert self.root is not None
        command_pid = self.socket.parent / "command.pid"
        assert until(lambda: command_pid.is_file() and bool(command_pid.read_bytes()))
        pid = int(command_pid.read_text())
        self.seen = {process: birth(process) for process in (self.root.pid, pid)}
        assert all(self.seen.values())
        if self.mode == "replaced-pane":
            self.add_pane()
            self._client(
                self.socket, ("kill-pane", "-t", f"%{self.launch_pane_id}"), time.monotonic() + 1
            ).check_returncode()
            return super()._observe(handoff, directory, argv, budget, pane)
        assert pane().process.pid == pid
        match self.mode:
            case "exception":
                raise OSError("synthetic observation failure")
            case "missing-stage":
                ready = handoff.path.with_name(handoff.ready_name)
                ready.touch(mode=0o600)
                ready.write_text("{}")
                return super()._observe(handoff, directory, argv, budget, pane)
            case "changed-socket":
                self.socket.rename(self.socket.with_suffix(".old"))
                other = super()._owned_terminal(("/bin/sleep", "20"), self.socket, "unrelated")
                self.other, self.replacement = other.root, other.source
                query = self._client(
                    self.socket, ("list-panes", "-F", "#{pane_pid}"), time.monotonic() + 1
                )
                self.other_pane = int(query.stdout)
                self.seen[self.other.pid] = birth(self.other.pid)
                self.seen[self.other_pane] = birth(self.other_pane)
                return None
            case "shared":
                return None
        return super()._observe(handoff, directory, argv, budget, pane)

    def add_pane(self) -> None:
        query = self._client(
            self.socket,
            ("split-window", "-d", "-P", "-F", "#{pane_pid}", "/bin/sleep", "20"),
            time.monotonic() + 1,
        )
        self.other_pane = int(query.stdout)
        self.seen[self.other_pane] = birth(self.other_pane)

    def _close_owned_pane(self, terminal: OwnedTerminal, deadline: float) -> None:
        if self.mode == "shared":
            self.add_pane()
        super()._close_owned_pane(terminal, deadline)

    def teardown_terminal(
        self, root: subprocess.Popen[bytes] | None, path: Path, source: tuple[int, int] | None
    ) -> None:
        if root is not None and root.poll() is None:
            with suppress(OSError):
                if source is not None and socket_id(path) == source:
                    end = time.monotonic() + 1
                    query = self._client(path, ("display-message", "-p", "#{pid}"), end)
                    if query.stdout.strip() == str(root.pid).encode():
                        self._client(path, ("kill-server",), end)
            root.wait(timeout=22)


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin process generation probes")
@pytest.mark.parametrize(
    "mode", ["timeout", "exception", "missing-stage", "changed-socket", "shared", "replaced-pane"]
)
def test_failed_observation_cleans_up_only_the_owned_terminal(
    mode: str, capsys: pytest.CaptureFixture[str]
) -> None:
    if (tmux := shutil.which("tmux")) is None:
        pytest.skip("private tmux unavailable")
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        home = Path(temp).resolve()
        launch = home / "launch"
        launch.write_text(COMMAND)
        directory = home / "state/slimemold/clock"
        socket = home / "o.sock"
        env = {
            "HOME": str(home),
            "XDG_STATE_HOME": str(home / "state"),
            "PATH": os.pathsep.join((str(Path(tmux).parent), os.defpath)),
        }
        app = DisposedObserver(
            directory,
            home,
            env,
            socket,
            OriginProgram(
                launch,
                (sys.executable, "-I", "-S", str(launch)),
                Path(sys.executable),
                Path("/bin/sleep"),
                home,
            ),
        )
        app.mode = mode
        deadline = int(time.time()) + 4
        attempt = uuid4().hex
        name = f"spore-{attempt}"
        role = home / f"{name}.md"
        start = OriginStart(attempt, (name, "antigravity", attempt), deadline)
        start.path(directory).parent.mkdir(parents=True, mode=0o700)
        try:
            assert (
                app(
                    ("fleet-antigravity", "test", "medium", str(role), "--", "brief"),
                    start.environment(directory),
                    deadline,
                )
                is None
            )
            if mode in ("changed-socket", "shared", "replaced-pane"):
                assert app.other_pane is not None
                assert app.root is not None
                if mode == "replaced-pane":
                    for pid in (app.root.pid, app.other_pane):
                        assert birth(pid) == app.seen[pid]
                else:
                    assert {pid: birth(pid) for pid in app.seen} == app.seen
                assert capsys.readouterr().err == "slimemold: origin terminal cleanup unverified\n"
                if mode == "changed-socket":
                    assert app.replacement is not None
                    assert socket_id(socket) == app.replacement
            else:
                if mode == "timeout":
                    assert time.time() >= deadline
                assert until(lambda: all(birth(pid) != stamp for pid, stamp in app.seen.items())), {
                    pid: birth(pid) == stamp for pid, stamp in app.seen.items()
                }
                assert capsys.readouterr().err == ""
        finally:
            try:
                app.teardown_terminal(app.other, socket, app.replacement)
            finally:
                old = socket.with_suffix(".old")
                app.teardown_terminal(app.root, old if old.exists() else socket, app.source)
