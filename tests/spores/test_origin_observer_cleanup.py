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

from slimemold.runtime.resource_sample import read_process
from slimemold.sessions.private_terminal import OwnedTerminal, socket_id
from slimemold.spores.attempt_origin import OriginStart
from slimemold.spores.origin_observer import Budget, Handoff, OriginObserver, OriginProgram
from slimemold.spores.origin_terminal import Identity, Pane

COMMAND = """
import os
from pathlib import Path
Path('command.pid').write_text(str(os.getpid()))
os.execv('/bin/sleep', ['sleep', '20'])
"""
SURVIVOR = """
import os, signal, time
from pathlib import Path
signal.signal(signal.SIGHUP, signal.SIG_IGN)
Path('command.pid').write_text(str(os.getpid()))
end = time.monotonic() + 20
while time.monotonic() < end and not Path('release-survivor').exists():
    time.sleep(0.01)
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
    command_pid: int
    first_pane_timed_out = False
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
        if self.mode == "launch-expiry":
            assert deadline is not None
            time.sleep(max(0, deadline - time.monotonic()) + 0.02)
        return owned

    def _pane(self, server: int, source: tuple[int, int], budget: Budget) -> Pane:
        if self.mode == "first-pane-timeout" and not self.first_pane_timed_out:
            self.first_pane_timed_out = True
            raise TimeoutError("synthetic first pane probe timeout")
        if self.mode == "launch-expiry":
            assert budget.remaining() == 0
        return super()._pane(server, source, budget)

    def _observe(
        self,
        handoff: Handoff,
        directory: int,
        argv: tuple[str, ...],
        budget: Budget,
        pane: Callable[[], Pane],
    ) -> Identity | None:
        assert self.root is not None
        command_pid = self.socket.parent / "command.pid"
        assert until(lambda: command_pid.is_file() and bool(command_pid.read_bytes()))
        pid = self.command_pid = int(command_pid.read_text())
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
            case "shared" | "survivor":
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


def assert_cleanup_outcome(app: DisposedObserver, stderr: str, deadline: int) -> None:
    mode = app.mode
    unverified = "slimemold: origin terminal cleanup unverified\n"
    assert app.root is not None
    if mode in ("changed-socket", "shared", "replaced-pane"):
        assert app.other_pane is not None
        if mode == "replaced-pane":
            for pid in (app.root.pid, app.other_pane):
                assert birth(pid) == app.seen[pid]
        else:
            assert {pid: birth(pid) for pid in app.seen} == app.seen
        assert stderr == unverified
        if mode == "changed-socket":
            assert app.replacement is not None
            assert socket_id(app.socket) == app.replacement
    elif mode == "survivor":
        assert birth(app.root.pid) != app.seen[app.root.pid]
        assert birth(app.command_pid) == app.seen[app.command_pid]
        assert stderr == unverified
    else:
        if mode in ("timeout", "launch-expiry"):
            assert time.time() >= deadline
        if mode == "first-pane-timeout":
            assert app.first_pane_timed_out
        assert until(lambda: all(birth(pid) != stamp for pid, stamp in app.seen.items())), {
            pid: birth(pid) == stamp for pid, stamp in app.seen.items()
        }
        assert stderr == ""


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin process generation probes")
@pytest.mark.parametrize(
    "mode",
    [
        "timeout",
        "launch-expiry",
        "first-pane-timeout",
        "exception",
        "missing-stage",
        "changed-socket",
        "shared",
        "replaced-pane",
        "survivor",
    ],
)
def test_failed_observation_cleans_up_only_the_owned_terminal(
    mode: str, capsys: pytest.CaptureFixture[str]
) -> None:
    if (tmux := shutil.which("tmux")) is None:
        pytest.skip("private tmux unavailable")
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        home = Path(temp).resolve()
        launch = home / "launch"
        launch.write_text(SURVIVOR if mode == "survivor" else COMMAND)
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
            assert_cleanup_outcome(app, capsys.readouterr().err, deadline)
        finally:
            if mode == "survivor":
                (home / "release-survivor").touch()
            try:
                app.teardown_terminal(app.other, socket, app.replacement)
            finally:
                old = socket.with_suffix(".old")
                app.teardown_terminal(app.root, old if old.exists() else socket, app.source)
            if mode == "survivor" and hasattr(app, "command_pid"):
                assert until(lambda: birth(app.command_pid) != app.seen[app.command_pid])
