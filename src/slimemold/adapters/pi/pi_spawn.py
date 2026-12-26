import subprocess
from collections.abc import Mapping
from pathlib import Path
from threading import Thread
from uuid import UUID

from slimemold.sessions.private_terminal import PrivateTerminalSpawner


def terminal_socket_name(name: str) -> str:
    return f"pi-{name}.tmux"


class PiSpawner(PrivateTerminalSpawner):
    def __init__(
        self,
        directory: Path,
        cwd: Path,
        env: Mapping[str, str],
        *,
        managed: tuple[str, ...] | None = None,
    ) -> None:
        super().__init__(directory, cwd, env, "pi", managed=managed)
        self._runtime = Path(env["BELLHOP_RUNTIME_DIR"])

    def __call__(self, argv: tuple[str, ...]) -> subprocess.Popen[bytes]:
        match argv:
            case ("fleet-pi", _, _, role, "--session-id", session, _):
                name = Path(role).stem
                attempt = UUID(session)
                if session != str(attempt) or name != f"spore-{attempt.hex}":
                    raise ValueError("the Pi task role must name its dispatch attempt")
            case _:
                raise ValueError("expected a fleet-pi launch with a native session ID")
        child = self._terminal(
            (*self._launcher, *argv[1:]), self._runtime / terminal_socket_name(name), name
        )
        Thread(target=child.wait, daemon=True).start()
        return child
