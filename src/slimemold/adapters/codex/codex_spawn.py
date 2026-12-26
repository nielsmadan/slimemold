import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from threading import Thread

from slimemold.adapters.codex.codex_transport import control_path, terminal_socket
from slimemold.runtime.layout import valid_name
from slimemold.sessions.private_terminal import PrivateTerminalSpawner


def address(argv: tuple[str, ...]) -> tuple[Path, bool]:
    if not argv or argv[0] != "fleet-codex":
        raise ValueError("the Codex spawner only accepts fleet-codex")
    match argv[4:]:
        case ("app-server", "--listen", uri):
            terminal = False
        case ("--remote", uri, _):
            terminal = True
        case _:
            raise ValueError("expected a Codex server or terminal launch")
    endpoint = Path(uri.removeprefix("unix://"))
    if (
        not uri.startswith("unix:///")
        or uri.startswith("unix:////")
        or not endpoint.is_absolute()
        or ".." in endpoint.parts
        or not uri.isprintable()
        or endpoint.suffix != ".sock"
        or not valid_name(Path(argv[3]).stem)
    ):
        raise ValueError("expected a local Codex endpoint and task role")
    return endpoint, terminal


class CodexSpawner(PrivateTerminalSpawner):
    def __init__(
        self,
        directory: Path,
        cwd: Path,
        env: Mapping[str, str],
        *,
        managed: tuple[str, ...] | None = None,
    ) -> None:
        super().__init__(directory, cwd, env, "codex", managed=managed)

    def __call__(self, argv: tuple[str, ...]) -> subprocess.Popen[bytes]:
        endpoint, terminal = address(argv)
        control_path(endpoint)
        sock = terminal_socket(endpoint)
        if os.path.lexists(sock):
            raise FileExistsError("private Codex terminal socket already exists")
        command = (*self._launcher, *argv[1:])
        if terminal:
            child = self._terminal(command, sock, Path(argv[3]).stem)
        else:
            child = self._detached(command)
        Thread(target=child.wait, daemon=True).start()
        return child
