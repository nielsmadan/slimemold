import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from threading import Thread

from slimemold.clock_io import child_environment
from slimemold.codex_transport import control_path, terminal_socket
from slimemold.launch_records import clock_directory, state_home
from slimemold.layout import valid_name

START_SECONDS = 5.0
CHILD_EXIT_SECONDS = 2.0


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
        state = state_home(env)
        if (
            state is None
            or not directory.is_absolute()
            or clock_directory(state).resolve() != directory.resolve()
        ):
            raise ValueError("the Codex launcher and controller must use the same clock state")
        if not cwd.is_absolute() or not cwd.is_dir():
            raise ValueError("expected an absolute Codex working directory")
        self._cwd = cwd.resolve()
        self._env = {**child_environment(env), "XDG_STATE_HOME": str(state)}
        if "CODEX_HOME" in env:
            self._env["CODEX_HOME"] = env["CODEX_HOME"]
        self._fleet = binary("fleet-codex", self._env)
        self._tmux = binary("tmux", self._env)
        try:
            probe = subprocess.run(
                (self._tmux, "-N", "-V"),
                env=self._env,
                cwd=self._cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=START_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise TimeoutError("private Codex terminal capability check timed out") from None
        if probe.returncode:
            raise ValueError("expected tmux with -N support (3.2 or newer)")

    def __call__(self, argv: tuple[str, ...]) -> subprocess.Popen[bytes]:
        endpoint, terminal = address(argv)
        control_path(endpoint)
        sock = terminal_socket(endpoint)
        if os.path.lexists(sock):
            raise FileExistsError("private Codex terminal socket already exists")
        command = (self._fleet, *argv[1:])
        if terminal:
            child = self._terminal(command, sock, Path(argv[3]).stem)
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
                capture_output=True,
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
                if not query.stderr.startswith(b"error connecting to "):
                    raise OSError(f"private tmux ownership query exited {query.returncode}")
            time.sleep(0.025)
        raise OSError("private Codex terminal server did not start")

    def _terminal(self, argv: tuple[str, ...], sock: Path, name: str) -> subprocess.Popen[bytes]:
        root = self._detached((self._tmux, "-S", str(sock), "-f", os.devnull, "-D"))
        deadline = time.monotonic() + START_SECONDS
        source = script = None
        try:
            source = self._wait_for_server(root, sock, deadline)
            close = (
                f'run-shell "/usr/bin/find #{{q:socket_path}} -type s -inum {source[1]} '
                '-exec /bin/rm -f -- {} + 2>/dev/null" ; set-option -s exit-empty on'
            )
            # Keep the brief out of tmux's size-limited client command.
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=sock.parent, prefix=".pane-", delete=False
            ) as file:
                script = Path(file.name)
                file.write(f"/bin/rm -f -- {shlex.quote(file.name)} || exit 1\n")
                file.write(f"exec {shlex.join(argv)}\n")
            command = (
                "set-option",
                "-g",
                "default-shell",
                "/bin/sh",
                ";",
                "set-hook",
                "-g",
                "session-closed",
                close,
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
                "exec " + shlex.join(("/bin/sh", str(script))),
            )
            if socket_id(sock) != source:
                raise ValueError("private tmux socket changed before terminal setup")
            started = self._client(sock, command, deadline)
            if started.returncode:
                raise OSError(
                    f"could not open the private Codex terminal (tmux exit {started.returncode})"
                )
            while script.exists() and root.poll() is None and time.monotonic() < deadline:
                time.sleep(0.025)
            if script.exists():
                raise OSError("the private Codex terminal did not start its command")
        except BaseException:
            try:
                stop_bootstrap(root)
            finally:
                if script is not None:
                    script.unlink(missing_ok=True)
                if source is not None and socket_id(sock) == source:
                    sock.unlink(missing_ok=True)
            raise
        return root
