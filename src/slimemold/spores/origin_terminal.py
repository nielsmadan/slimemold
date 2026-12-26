import os
import re
import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from slimemold.adapters.codex.codex_transport import executable_image
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.resource_sample import read_process
from slimemold.sessions.private_terminal import TerminalClient, socket_id

type Ownership = Literal["owned", "mismatch", "native-exited", "unverified"]


class Mismatch(ValueError):
    pass


@dataclass(frozen=True)
class Identity:
    pid: int
    parent: int
    birth_us: int

    def generation(self) -> Generation:
        return Generation(self.pid, self.birth_us // 1_000_000)


def identity(pid: int) -> Identity:
    sample = read_process(pid)
    if sample.uid != os.getuid():
        raise Mismatch("process is not owned by the observer account")
    return Identity(pid, sample.parent, sample.started_us)


@dataclass(frozen=True)
class Pane:
    session: bytes
    pane: bytes
    process: Identity
    name: str


@dataclass(frozen=True)
class TerminalWitness:
    socket: Path
    source: tuple[int, int]
    server_birth_us: int
    pane: Pane
    native: Identity
    image: str

    @property
    def server(self) -> int:
        return self.pane.process.parent


def read_pane(
    socket: Path, source: tuple[int, int], server: int, client: TerminalClient, deadline: float
) -> Pane:
    if socket_id(socket) != source:
        raise Mismatch("private terminal socket changed")
    result = client(
        socket,
        (
            "list-panes",
            "-a",
            "-F",
            (
                "#{pid}|#{session_id}|#{pane_id}|#{pane_pid}|#{pane_dead}"
                "|#{server_sessions}|#{session_windows}|#{window_panes}|#{session_name}"
            ),
        ),
        deadline,
    )
    if socket_id(socket) != source:
        raise Mismatch("private terminal socket changed")
    if result.returncode:
        raise OSError("private terminal pane query failed")
    row = re.fullmatch(
        rb"([1-9][0-9]*)\|(\$[0-9]+)\|(%[0-9]+)\|([1-9][0-9]*)\|0\|1\|1\|1\|([a-z0-9-]+)\n",
        result.stdout,
    )
    if row is None or int(row[1]) != server:
        raise Mismatch("private terminal does not contain one live owned pane")
    pane = identity(int(row[4]))
    if pane.parent != server:
        raise Mismatch("pane is not a child of the private terminal server")
    return Pane(row[2], row[3], pane, row[5].decode("ascii"))


def probe(witness: TerminalWitness, client: TerminalClient, deadline: float) -> Ownership:
    def native_status() -> Ownership:
        try:
            if identity(witness.native.pid) != witness.native:
                return "mismatch"
            image = executable_image(witness.native.pid)
            if identity(witness.native.pid) != witness.native:
                return "mismatch"
        except ProcessLookupError:
            return "native-exited"
        if image is None:
            return "unverified"
        return "owned" if image == witness.image else "mismatch"

    try:
        if time.monotonic() >= deadline:
            return "unverified"
        if (result := native_status()) != "owned":
            return result
        if (
            socket_id(witness.socket) != witness.source
            or identity(witness.server).birth_us != witness.server_birth_us
            or read_pane(witness.socket, witness.source, witness.server, client, deadline)
            != witness.pane
            or identity(witness.server).birth_us != witness.server_birth_us
        ):
            raise Mismatch("private terminal changed")
        result = native_status()
        if result == "owned" and socket_id(witness.socket) != witness.source:
            raise Mismatch("private terminal socket changed")
        return result if time.monotonic() < deadline else "unverified"
    except (Mismatch, ProcessLookupError):
        with suppress(OSError, ValueError):
            if time.monotonic() < deadline and native_status() == "native-exited":
                return "native-exited" if time.monotonic() < deadline else "unverified"
        return "mismatch"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unverified"
