from __future__ import annotations

import ctypes
import json
import os
import re
import select
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Thread
from uuid import uuid4

from slimemold.adapters.antigravity.antigravity_origin import ACK_FLAG, ACK_MAX, ORIGIN_DEADLINE
from slimemold.adapters.codex.codex_transport import executable_image
from slimemold.runtime.launch_records import note_process_list_error
from slimemold.runtime.launch_stages import INJECTED_MARKER
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.resource_sample import read_process
from slimemold.runtime.self_exit import processes
from slimemold.sessions.private_terminal import (
    CHILD_EXIT_SECONDS,
    START_SECONDS,
    OwnedTerminal,
    PrivateTerminalSpawner,
    socket_id,
)
from slimemold.spores.attempt_origin import (
    RECORD_MODE,
    OriginStart,
    require_private_directory,
    unique_fields,
)
from slimemold.spores.origin_terminal import Identity, Pane, TerminalWitness, identity, read_pane

ARGC = struct.Struct("=i")
INJECTED_ARGC = 21
POLL = 0.025
PANE_RECHECK_SECONDS = 0.25
STAGE_PROCESS_SECONDS = 10.0

if sys.platform == "darwin":
    type ProcessQueue = select.kqueue
else:
    type ProcessQueue = object


@dataclass(frozen=True)
class Budget:
    unix: int
    monotonic: float

    @classmethod
    def until(cls, unix: int) -> Budget:
        return cls(unix, time.monotonic() + (unix - time.time()))

    def remaining(self) -> float:
        return max(0, min(self.unix - time.time(), self.monotonic - time.monotonic()))


def runtime_python_image() -> Path:
    image = executable_image(os.getpid())
    if not image:
        raise ValueError("antigravity_spore: cannot identify the runtime Python image")
    return Path(image)


def injected_arguments(block: bytes) -> tuple[bytes, ...]:
    if len(block) < ARGC.size or ARGC.unpack_from(block)[0] != INJECTED_ARGC:
        return ()
    separator = block.find(b"\0", ARGC.size)
    if separator < 0:
        return ()
    start = separator + 1
    while start < len(block) and block[start] == 0:
        start += 1
    fields = []
    for _ in range(INJECTED_ARGC - 1):
        end = block.find(b"\0", start)
        if end < 0:
            return ()
        fields.append(block[start:end])
        start = end + 1
    return tuple(fields) if fields[-1] == b"--" else ()


def injected_stage(pid: int, launcher: Path, launch: tuple[str, ...]) -> bool:
    sysctl = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True).sysctl
    sysctl.argtypes = (
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_uint,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.c_void_p,
        ctypes.c_size_t,
    )
    sysctl.restype = ctypes.c_int
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    raw = ctypes.create_string_buffer(1024 * 1024)
    size = ctypes.c_size_t(len(raw))
    if sysctl(mib, len(mib), raw, ctypes.byref(size), None, 0) != 0 or size.value > len(raw):
        return False
    fields = injected_arguments(raw.raw[: size.value])
    return matches_injected_stage(fields, launcher, launch)


def packaged_launcher(path: bytes, runtime: bytes) -> bool:
    package = rb"/lib/python3\.[0-9]+/site-packages/slimemold/launch\.py"
    return re.fullmatch(re.escape(runtime) + package, path) is not None


def matches_injected_stage(
    fields: tuple[bytes, ...], launcher: Path, launch: tuple[str, ...]
) -> bool:
    suffix = tuple(map(os.fsencode, (*launch[1:4], ACK_FLAG, "--")))
    if fields[15:] != suffix:
        return False
    source = os.fsencode(launcher)
    core = (os.fsencode(INJECTED_MARKER), b"antigravity")
    match fields[1:6]:
        case (b"-I", b"-S", path, b"--fleet-injected", b"antigravity"):
            return path == source
        case (b"-I", b"-B", path, marker, harness) if (marker, harness) == core:
            runtime = fields[6]
            return (
                (path == source or packaged_launcher(path, runtime))
                and os.path.isabs(runtime)
                and fields[0] == os.path.join(runtime, b"bin/python")
            )
        case _:
            return False


@dataclass(frozen=True)
class Ready:
    raw: bytes
    info: os.stat_result


@dataclass(frozen=True)
class Handoff:
    path: Path
    start: OriginStart

    @property
    def ready_name(self) -> str:
        return self.path.with_suffix(".ready.json").name

    @property
    def ack_name(self) -> str:
        return self.path.with_suffix(".ack.json").name

    @contextmanager
    def directory(self) -> Iterator[int]:
        fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            require_private_directory(os.fstat(fd))
            yield fd
        finally:
            os.close(fd)

    def read(self, directory: int) -> Ready:
        fd = os.open(self.ready_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != RECORD_MODE
            ):
                raise ValueError("origin ready record is not private")
            raw = stream.read(ACK_MAX + 1)
        if len(raw) > ACK_MAX:
            raise ValueError("origin ready record is too large")
        return Ready(raw, info)

    def matches(self, ready: Ready, observed: Generation) -> bool:
        agent, harness, launch_id = self.start.key
        record = json.loads(ready.raw.decode("utf-8"), object_pairs_hook=unique_fields)
        if not isinstance(record, dict):
            return False
        nonce = record.get("phase_nonce")
        process = record.get("process")
        if (
            not isinstance(nonce, str)
            or re.fullmatch(r"[0-9a-f]{32}", nonce) is None
            or type(record.get("schema_version")) is not int
            or type(record.get("deadline")) is not int
            or not isinstance(process, dict)
            or type(process.get("pid")) is not int
            or type(process.get("started_at")) is not int
        ):
            return False
        expected = {
            "schema_version": 1,
            "attempt_id": self.start.attempt,
            "handle": agent,
            "harness": harness,
            "launch_id": launch_id,
            "deadline": self.start.deadline,
            "process": {"pid": observed.pid, "started_at": observed.started_at},
            "phase_nonce": nonce,
        }
        return record == expected

    def unchanged(self, directory: int, ready: Ready) -> bool:
        info = os.fstat(directory)
        require_private_directory(info)
        current = self.read(directory)
        return (
            os.path.samestat(info, self.path.parent.lstat())
            and os.path.samestat(ready.info, current.info)
            and ready.raw == current.raw
        )

    def publish(self, directory: int, raw: bytes, verify: Callable[[], bool]) -> bool:
        name = f".ack-{uuid4().hex}"
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, RECORD_MODE, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if not verify():
                return False
            os.link(
                name,
                self.ack_name,
                src_dir_fd=directory,
                dst_dir_fd=directory,
                follow_symlinks=False,
            )
            return True
        finally:
            os.unlink(name, dir_fd=directory)


@dataclass(frozen=True)
class OriginProgram:
    launcher: Path
    bootstrap: tuple[str, ...]
    python: Path
    native: Path
    app_home: Path
    launch_home: Path | None = None


class OriginObserver(PrivateTerminalSpawner):
    directory: Path
    socket: Path
    launcher: Path
    bootstrap: tuple[str, ...]
    python: str
    native: str
    app_home: Path
    launch_home: Path

    def __init__(
        self,
        directory: Path,
        cwd: Path,
        env: Mapping[str, str],
        socket: Path,
        program: OriginProgram,
    ) -> None:
        if sys.platform != "darwin":
            raise OSError("native origin observation requires Darwin process events")
        for path in (socket, program.launcher, program.python, program.native, program.app_home):
            if not path.is_absolute():
                raise ValueError("origin observer paths must be absolute")
        if program.launch_home is not None and not program.launch_home.is_absolute():
            raise ValueError("origin observer paths must be absolute")
        if not program.bootstrap or not Path(program.bootstrap[0]).is_absolute():
            raise ValueError("expected an explicit origin launcher command")
        super().__init__(directory, cwd, env, "antigravity", executable=program.bootstrap[0])
        self.directory = directory
        self.socket = socket
        self.launcher = program.launcher.resolve(strict=True)
        self.bootstrap = (*self._launcher, *program.bootstrap[1:])
        self.python = str(program.python.resolve(strict=True))
        self.native = str(program.native.resolve(strict=True))
        self.app_home = program.app_home
        self.launch_home = (
            program.launch_home if program.launch_home is not None else program.app_home
        )

    def __call__(
        self, argv: tuple[str, ...], environment: Mapping[str, str], deadline: int
    ) -> TerminalWitness | None:
        budget = Budget.until(deadline)
        start = self._assignment(argv, environment, deadline)
        if not budget.remaining():
            return None
        handoff = Handoff(start.path(self.directory), start)
        try:
            require_private_directory(self.socket.parent.lstat())
            with handoff.directory() as directory:
                for name in (handoff.path.name, handoff.ready_name, handoff.ack_name):
                    try:
                        os.stat(name, dir_fd=directory, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    raise ValueError("origin handoff already exists")
                assignments = tuple(f"{key}={value}" for key, value in environment.items())
                command = (
                    "/usr/bin/env",
                    *assignments,
                    f"{ORIGIN_DEADLINE}={deadline}",
                    f"ANTIGRAVITY_HOME={self.launch_home}",
                    *self.bootstrap,
                    *argv[1:4],
                    ACK_FLAG,
                    *argv[4:],
                )
                terminal = self._owned_terminal(
                    command,
                    self.socket,
                    start.key[0],
                    time.monotonic() + min(START_SECONDS, budget.remaining()),
                )
                root = terminal.root
                observed = original = None
                server_birth = None

                def pane() -> Pane:
                    nonlocal original, server_birth
                    if root.poll() is not None:
                        raise ValueError("private terminal server exited")
                    current = self._pane(root.pid, terminal.source, budget)
                    if (current.session, current.pane, current.process.pid, current.name) != (
                        terminal.session,
                        terminal.pane,
                        terminal.pane_pid,
                        start.key[0],
                    ):
                        raise ValueError("private terminal launch pane changed")
                    if original is None:
                        original = current
                        server_birth = identity(root.pid).birth_us
                    return current

                try:
                    native = self._observe(handoff, directory, argv, budget, pane)
                    if native is None or original is None or server_birth is None:
                        return None
                    observed = TerminalWitness(
                        self.socket, terminal.source, server_birth, original, native, self.native
                    )
                    return observed
                finally:
                    try:
                        if observed is None:
                            self._close_failed_terminal(terminal, original)
                    finally:
                        if root.returncode is None:
                            Thread(target=root.wait, daemon=True).start()
        except (OSError, ValueError, RecursionError):
            return None

    def _close_failed_terminal(self, terminal: OwnedTerminal, original: Pane | None) -> None:
        root = terminal.root
        witnessed = original.process if original is not None else None
        end = time.monotonic() + CHILD_EXIT_SECONDS
        try:
            if root.poll() is None:
                with suppress(OSError, ValueError):
                    if socket_id(self.socket) == terminal.source:
                        current = identity(terminal.pane_pid)
                        if current.parent == root.pid and (
                            witnessed is None or witnessed == current
                        ):
                            witnessed = current
                            self._close_owned_pane(terminal, min(end, time.monotonic() + 1))
                root.wait(timeout=max(0, end - time.monotonic()))
            if witnessed is not None and self._pane_process_exited(witnessed):
                return
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        with suppress(OSError, ValueError):
            print("slimemold: origin terminal cleanup unverified", file=sys.stderr)

    def _close_owned_pane(self, terminal: OwnedTerminal, deadline: float) -> None:
        pane = terminal.pane.decode("ascii")
        session = terminal.session.decode("ascii")
        condition = "1"
        for field, value in (
            ("pid", terminal.root.pid),
            ("server_sessions", 1),
            ("session_id", session),
            ("session_windows", 1),
            ("window_panes", 1),
            ("pane_id", pane),
            ("pane_pid", terminal.pane_pid),
            ("pane_dead", 0),
        ):
            condition = f"#{{&&:{condition},#{{==:#{{{field}}},{value}}}}}"
        close = f"set-hook -gu session-closed ; set-option -s exit-empty on ; kill-pane -t {pane}"
        # Check topology in tmux's command queue; the controller still owns the unreaped PID.
        self._client(self.socket, ("if-shell", "-F", "-t", pane, condition, close), deadline)

    def _pane_process_exited(self, process: Identity) -> bool:
        end = time.monotonic() + CHILD_EXIT_SECONDS
        while time.monotonic() < end:
            try:
                if read_process(process.pid).started_us != process.birth_us:
                    return True
            except ProcessLookupError:
                return True
            time.sleep(min(POLL, max(0, end - time.monotonic())))
        return False

    def _assignment(
        self, argv: tuple[str, ...], environment: Mapping[str, str], deadline: int
    ) -> OriginStart:
        match argv:
            case ("fleet-antigravity", _, _, role, "--", _):
                pass
            case _:
                raise ValueError("expected an origin-only Antigravity launch")
        attempt = environment.get("SLIMEMOLD_ATTEMPT_ID", "")
        name = f"spore-{attempt}"
        start = OriginStart(attempt, (name, "antigravity", attempt), deadline)
        if (
            re.fullmatch(r"[0-9a-f]{32}", attempt) is None
            or Path(role).stem != name
            or environment != start.environment(self.directory)
        ):
            raise ValueError("origin inputs do not match the reserved attempt")
        return start

    def _pane(self, server: int, source: tuple[int, int], budget: Budget) -> Pane:
        return read_pane(
            self.socket, source, server, self._client, time.monotonic() + min(1, budget.remaining())
        )

    def _stage(
        self, pane: Pane, argv: tuple[str, ...], budget: Budget, agent: str
    ) -> Identity | None:
        if not (remaining := budget.remaining()):
            return None
        try:
            table = processes(timeout=min(STAGE_PROCESS_SECONDS, remaining))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            note_process_list_error(self.directory, agent, error)
            return None
        candidates = [
            identity(pid)
            for pid, row in table.items()
            if pane.process.pid in (pid, row.parent)
            and executable_image(pid) == self.python
            and injected_stage(pid, self.launcher, argv)
        ]
        if len(candidates) != 1:
            return None
        stage = candidates[0]
        if stage == pane.process or stage.parent == pane.process.pid:
            return stage
        return None

    def _observe(
        self,
        handoff: Handoff,
        directory: int,
        argv: tuple[str, ...],
        budget: Budget,
        pane: Callable[[], Pane],
    ) -> Identity | None:
        original = pane()
        recheck = time.monotonic() + PANE_RECHECK_SECONDS
        while budget.remaining():
            try:
                ready = handoff.read(directory)
            except FileNotFoundError:
                if time.monotonic() >= recheck:
                    if pane() != original:
                        return None
                    recheck = time.monotonic() + PANE_RECHECK_SECONDS
                time.sleep(min(POLL, budget.remaining()))
            else:
                break
        else:
            return None
        agent = handoff.start.key[0]
        stage = self._stage(original, argv, budget, agent)
        if stage is None or not handoff.matches(ready, stage.generation()):
            return None
        if sys.platform != "darwin":
            return None
        with closing(select.kqueue()) as queue:
            queue.control(
                [
                    select.kevent(
                        stage.pid,
                        filter=select.KQ_FILTER_PROC,
                        flags=select.KQ_EV_ADD,
                        fflags=select.KQ_NOTE_EXEC | select.KQ_NOTE_EXIT,
                    )
                ],
                0,
            )

            def waiting() -> bool:
                return (
                    pane() == original
                    and self._stage(original, argv, budget, agent) == stage
                    and pane() == original
                    and handoff.unchanged(directory, ready)
                    and not queue.control(None, 1, 0)
                    and bool(budget.remaining())
                )

            if not waiting() or not handoff.publish(directory, ready.raw, waiting):
                return None
            return self._exec(queue, stage, budget, lambda: pane() == original)

    def _exec(
        self, queue: ProcessQueue, stage: Identity, budget: Budget, same_pane: Callable[[], bool]
    ) -> Identity | None:
        if sys.platform != "darwin":
            return None
        saw_exec = False
        while budget.remaining():
            events = queue.control(None, 1, min(POLL, budget.remaining()))
            if any(event.fflags & select.KQ_NOTE_EXIT for event in events):
                break
            saw_exec = saw_exec or any(event.fflags & select.KQ_NOTE_EXEC for event in events)
            if not saw_exec:
                continue
            if identity(stage.pid) != stage:
                break
            if executable_image(stage.pid) == self.native:
                if (
                    not same_pane()
                    or identity(stage.pid) != stage
                    or executable_image(stage.pid) != self.native
                ):
                    break
                pending = queue.control(None, 1, 0)
                if any(event.fflags & select.KQ_NOTE_EXIT for event in pending):
                    break
                if not pending and budget.remaining():
                    return stage
        return None
