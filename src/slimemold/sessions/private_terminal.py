import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.launch_records import clock_directory, state_home
from slimemold.runtime.layout import HOME_KEYS
from slimemold.scheduler.clock_io import child_environment

NO_SERVER = (b"no server running on ", b"error connecting to ")
START_SECONDS = 5.0
CHILD_EXIT_SECONDS = 2.0
PROTECTED_ENV_VARS = frozenset(
    {
        "HOME",
        "PATH",
        "TERM",
        "TMUX",
        "TMUX_PANE",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "BELLHOP_RUNTIME_DIR",
        "BELLHOP_HOOKLINESINKER",
        *HOME_KEYS.values(),
    }
)


@dataclass(frozen=True)
class OwnedTerminal:
    root: subprocess.Popen[bytes]
    source: tuple[int, int]
    session: bytes
    pane: bytes
    pane_pid: int


def binary(name: str, env: Mapping[str, str]) -> str:
    path = shutil.which(name, path=env.get("PATH", os.defpath))
    if path is None or not Path(path).is_absolute():
        raise FileNotFoundError(f"an absolute {name} executable is required on PATH")
    return path


def socket_id(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISSOCK(info.st_mode) else None


type TerminalClient = Callable[[Path, tuple[str, ...], float], subprocess.CompletedProcess[bytes]]


def tmux_client(executable: str, cwd: Path, env: Mapping[str, str]) -> TerminalClient:
    def run(
        sock: Path, command: tuple[str, ...], deadline: float
    ) -> subprocess.CompletedProcess[bytes]:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("private terminal query timed out")
        return subprocess.run(
            (executable, "-S", str(sock), "-N", *command),
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=left,
            check=False,
        )

    return run


class TerminalCleanupError(RuntimeError):
    pass


def stop_bootstrap(root: subprocess.Popen[bytes], *, deadline: float | None = None) -> None:
    def phase_timeout(divisor: float = 1.0) -> float:
        if deadline is None:
            return CHILD_EXIT_SECONDS
        return max(0.05, min(CHILD_EXIT_SECONDS, (deadline - time.monotonic()) / divisor))

    root.terminate()
    try:
        root.wait(timeout=phase_timeout(2.0))
    except subprocess.TimeoutExpired:
        root.kill()
        root.wait(timeout=phase_timeout(1.0))


def _cleanup_failed_open(  # noqa: PLR0913
    root: subprocess.Popen[bytes],
    sock: Path,
    source: tuple[int, int] | None,
    script: Path | None,
    exc: BaseException,
    *,
    cleanup_deadline: float | None = None,
) -> None:
    try:
        if cleanup_deadline is None:
            stop_bootstrap(root)
        else:
            stop_bootstrap(root, deadline=cleanup_deadline)
    except (OSError, subprocess.SubprocessError) as stop_exc:
        raise TerminalCleanupError(f"{exc}; stop_bootstrap failed: {stop_exc}") from stop_exc
    finally:
        if script is not None:
            script.unlink(missing_ok=True)
    if source is not None and socket_id(sock) == source:
        sock.unlink(missing_ok=True)


def _pane_command(script: Path, name: str, close: str) -> tuple[str, ...]:
    return (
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
        "-P",
        "-F",
        "#{session_id}|#{pane_id}|#{pane_pid}",
        "-s",
        name,
        "-x",
        "100",
        "-y",
        "30",
        "--",
        "exec " + shlex.join(("/bin/sh", str(script))),
    )


class PrivateTerminalSpawner:
    def __init__(  # noqa: PLR0913
        self,
        directory: Path,
        cwd: Path,
        env: Mapping[str, str],
        harness: str,
        *,
        executable: str | None = None,
        managed: tuple[str, ...] | None = None,
        passed: Mapping[str, str] | None = None,
        probe_timeout: float = START_SECONDS,
    ) -> None:
        self._label = harness.capitalize()
        state = state_home(env)
        if (
            state is None
            or not directory.is_absolute()
            or clock_directory(state).resolve() != directory.resolve()
        ):
            raise ValueError(
                f"the {self._label} launcher and controller must use the same clock state"
            )
        if not cwd.is_absolute() or not cwd.is_dir():
            raise ValueError(f"expected an absolute {self._label} working directory")
        self._cwd = cwd.resolve()
        self._env = {**child_environment(env), "XDG_STATE_HOME": str(state)}
        if passed is not None:
            for key, value in passed.items():
                if key not in PROTECTED_ENV_VARS:
                    self._env[key] = value
        if (home_key := HOME_KEYS.get(harness)) is not None and home_key in env:
            self._env[home_key] = env[home_key]
        name = f"fleet-{harness}" if executable is None else executable
        self._launcher = managed or (binary(name, self._env),)
        self._tmux = binary("tmux", self._env)
        if probe_timeout <= 0:
            raise TimeoutError(f"private {self._label} terminal capability check timed out")
        try:
            probe = subprocess.run(
                (self._tmux, "-N", "-V"),
                env=self._env,
                cwd=self._cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=probe_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise TimeoutError(
                f"private {self._label} terminal capability check timed out"
            ) from None
        if probe.returncode:
            raise ValueError("expected tmux with -N support (3.2 or newer)")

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
        try:
            return tmux_client(self._tmux, self._cwd, self._env)(sock, command, deadline)
        except (TimeoutError, subprocess.TimeoutExpired):
            raise TimeoutError(f"private {self._label} terminal startup timed out") from None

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
                if not query.stderr.startswith(NO_SERVER):
                    raise OSError(f"private tmux ownership query exited {query.returncode}")
            time.sleep(0.025)
        raise OSError(f"private {self._label} terminal server did not start")

    def open_terminal(  # noqa: PLR0913
        self,
        argv: tuple[str, ...],
        sock: Path,
        name: str,
        deadline: float | None = None,
        *,
        on_server: Callable[[int, tuple[int, int]], None] | None = None,
        cleanup_deadline: float | None = None,
    ) -> OwnedTerminal:
        return self._open_owned(
            argv, sock, name, deadline, on_server=on_server, cleanup_deadline=cleanup_deadline
        )

    def _terminal(self, argv: tuple[str, ...], sock: Path, name: str) -> subprocess.Popen[bytes]:
        return self._owned_terminal(argv, sock, name).root

    def _owned_terminal(
        self, argv: tuple[str, ...], sock: Path, name: str, deadline: float | None = None
    ) -> OwnedTerminal:
        return self._open_owned(argv, sock, name, deadline)

    def _open_owned(  # noqa: PLR0913
        self,
        argv: tuple[str, ...],
        sock: Path,
        name: str,
        deadline: float | None = None,
        *,
        on_server: Callable[[int, tuple[int, int]], None] | None = None,
        cleanup_deadline: float | None = None,
    ) -> OwnedTerminal:
        if os.path.lexists(sock):
            raise FileExistsError("private terminal socket already exists")
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("private terminal deadline expired before launch")
        root = self._detached((self._tmux, "-S", str(sock), "-f", os.devnull, "-D"))
        if deadline is None:
            deadline = time.monotonic() + START_SECONDS
        source = script = None
        try:
            source = self._wait_for_server(root, sock, deadline)
            if on_server is not None:
                on_server(root.pid, source)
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
            command = _pane_command(script, name, close)
            if socket_id(sock) != source:
                raise ValueError("private tmux socket changed before terminal setup")
            started = self._client(sock, command, deadline)
            if started.returncode:
                raise OSError(
                    f"could not open the private {self._label} terminal (tmux exit {started.returncode})"
                )
            pane = re.fullmatch(rb"(\$[0-9]+)\|(%[0-9]+)\|([1-9][0-9]*)\n", started.stdout)
            if pane is None:
                raise ValueError("could not identify the launched private terminal pane")
            while script.exists() and root.poll() is None and time.monotonic() < deadline:
                time.sleep(0.025)
            if script.exists():
                raise OSError(f"the private {self._label} terminal did not start its command")
        except BaseException as exc:
            _cleanup_failed_open(root, sock, source, script, exc, cleanup_deadline=cleanup_deadline)
            raise
        return OwnedTerminal(root, source, pane[1], pane[2], int(pane[3]))
