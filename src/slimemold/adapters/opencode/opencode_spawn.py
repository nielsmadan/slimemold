import subprocess
from collections.abc import Mapping
from pathlib import Path
from threading import Thread

from slimemold.runtime.layout import opencode_attempt
from slimemold.sessions.private_terminal import PrivateTerminalSpawner
from slimemold.spores import attempt_opencode


def opencode_socket_name(attempt: str) -> str:
    return f"opencode-{attempt}.tmux"


class OpenCodeSpawner(PrivateTerminalSpawner):
    def __init__(
        self,
        directory: Path,
        cwd: Path,
        env: Mapping[str, str],
        *,
        managed: tuple[str, ...] | None = None,
    ) -> None:
        if not managed:
            raise ValueError("OpenCode dispatch requires the built-in launcher")
        super().__init__(directory, cwd, env, "opencode", managed=managed)
        self._directory = directory
        self._runtime = Path(env["BELLHOP_RUNTIME_DIR"])

    def __call__(self, argv: tuple[str, ...]) -> subprocess.Popen[bytes]:
        match argv:
            case ("fleet-opencode", _, _, role, "--session", session, "--cwd", cwd, "--", _):
                attempt = opencode_attempt(Path(role), session)
                if cwd != str(self._cwd):
                    raise ValueError("OpenCode dispatch working directory mismatch")
            case _:
                raise ValueError("expected a fleet-opencode launch with a native session ID")
        terminal = self.open_terminal(
            (*self._launcher, *argv[1:]),
            self._runtime / opencode_socket_name(attempt),
            Path(role).stem,
        )
        Thread(target=terminal.root.wait, daemon=True).start()
        attempt_opencode.record_terminal(
            self._directory,
            attempt,
            self._cwd,
            terminal.root.pid,
            terminal.pane_pid,
            witness=attempt_opencode.TerminalRecord(
                self._runtime / opencode_socket_name(attempt),
                terminal.source,
                terminal.session,
                terminal.pane,
                Path(role).stem,
            ),
        )
        return terminal.root
