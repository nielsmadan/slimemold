import os
import shlex
import shutil
import stat
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from threading import Thread

from slimemold.clock_io import child_environment
from slimemold.codex_transport import control_path
from slimemold.launch_records import clock_directory
from slimemold.layout import valid_name

START_SECONDS = 5.0
CHILD_EXIT_SECONDS = 2.0
CLOSE_TERMINAL = 'run-shell "/bin/rm -f -- #{q:socket_path}" ; set-option -s exit-empty on'


def binary(name: str, env: Mapping[str, str]) -> str:
    path = shutil.which(name, path=env.get("PATH", os.defpath))
    if path is None or not Path(path).is_absolute():
        raise FileNotFoundError(f"an absolute {name} executable is required on PATH")
    return path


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
        not uri.startswith("unix://")
        or not endpoint.is_absolute()
        or ".." in endpoint.parts
        or not uri.isprintable()
        or endpoint.suffix != ".sock"
        or not valid_name(Path(argv[3]).stem)
    ):
        raise ValueError("expected a local Codex endpoint and task role")
    control_path(endpoint)
    return endpoint, terminal


def socket_id(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISSOCK(info.st_mode) else None


def stop_bootstrap(root: subprocess.Popen[bytes]) -> None:
    root.terminate()
    try:
        root.wait(timeout=CHILD_EXIT_SECONDS)
    except subprocess.TimeoutExpired:
        root.kill()
        root.wait(timeout=CHILD_EXIT_SECONDS)


class CodexSpawner:
    def __init__(self, directory: Path, cwd: Path, env: Mapping[str, str]) -> None:
        clock = clock_directory(env)
        if clock is None or not directory.is_absolute() or clock.resolve() != directory.resolve():
            raise ValueError("the Codex launcher and controller must use the same clock state")
        if not cwd.is_absolute() or not cwd.is_dir():
            raise ValueError("expected an absolute Codex working directory")
        self._cwd = cwd.resolve()
        self._env = {**child_environment(env), "XDG_STATE_HOME": str(clock.parent.parent)}
        self._fleet = binary("fleet-codex", self._env)
        self._tmux = binary("tmux", self._env)

    def __call__(self, argv: tuple[str, ...]) -> subprocess.Popen[bytes]:
        endpoint, terminal = address(argv)
        command = (self._fleet, *argv[1:])
        if terminal:
            child = self._terminal(command, endpoint.with_suffix(".tmux"), Path(argv[3]).stem)
        else:
            child = self._detached(command)
        Thread(target=child.wait, daemon=True).start()
        return child

    def _detached(self, argv: tuple[str, ...]) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            argv,
            cwd=self._cwd,
            env=self._env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def _client(
        self, sock: Path, command: tuple[str, ...], deadline: float
    ) -> subprocess.CompletedProcess[bytes]:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("private Codex terminal startup timed out")
        try:
            return subprocess.run(
                (self._tmux, "-S", str(sock), "-N", *command),
                cwd=self._cwd,
                env=self._env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=left,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise TimeoutError("private Codex terminal startup timed out") from None

    def _wait_for_server(
        self, root: subprocess.Popen[bytes], sock: Path, deadline: float
    ) -> tuple[int, int]:
        while root.poll() is None and time.monotonic() < deadline:
            if (source := socket_id(sock)) is not None:
                query = self._client(sock, ("display-message", "-p", "#{pid}"), deadline)
                if query.returncode == 0:
                    if query.stdout.strip() != str(root.pid).encode() or socket_id(sock) != source:
                        raise ValueError("private tmux socket is not owned by the launched server")
                    return source
            time.sleep(0.025)
        raise OSError("private Codex terminal server did not start")

    def _terminal(self, argv: tuple[str, ...], sock: Path, name: str) -> subprocess.Popen[bytes]:
        if os.path.lexists(sock):
            raise FileExistsError("private Codex terminal socket already exists")
        root = self._detached((self._tmux, "-S", str(sock), "-f", os.devnull, "-D"))
        deadline = time.monotonic() + START_SECONDS
        source = None
        try:
            source = self._wait_for_server(root, sock, deadline)
            command = (
                "set-option",
                "-g",
                "default-shell",
                "/bin/sh",
                ";",
                "set-hook",
                "-g",
                "session-closed",
                CLOSE_TERMINAL,
                ";",
                "new-session",
                "-d",
                "-E",
                "-s",
                name,
                "-x",
                "100",
                "-y",
                "30",
                "--",
                "exec " + shlex.join(argv),
            )
            if self._client(sock, command, deadline).returncode:
                raise OSError("could not open the private Codex terminal")
        except BaseException:
            stop_bootstrap(root)
            if source is not None and socket_id(sock) == source:
                sock.unlink(missing_ok=True)
            raise
        return root
