import ctypes
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from slimemold.runtime import darwin_proc
from slimemold.runtime.self_exit import peer_pid


def control_path(endpoint: Path) -> Path:
    info = endpoint.parent.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Codex runtime directory is not private")
    digest = hashlib.sha256(os.fsencode(endpoint)).hexdigest()[:16]
    return endpoint.parent / f".sm-{digest}.sock"


def terminal_socket(endpoint: Path) -> Path:
    return endpoint.with_suffix(".tmux")


def paired_terminal(endpoint: Path, parent: int) -> int | None:
    channel = control_path(endpoint)
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(2)
        try:
            conn.connect(str(channel))
        except FileNotFoundError:
            return None
        if peer_pid(conn) != parent:
            raise ValueError("Codex control socket owner changed")
        conn.sendall(b'{"op":"inspect"}\n')
        with conn.makefile("rb") as stream:
            reply = json.loads(stream.readline(128))
    pid = reply.get("terminal") if isinstance(reply, dict) else None
    if type(pid) is not int or pid <= 0:
        raise ValueError("Codex terminal not paired")
    return pid


def tool_command() -> list[str]:
    return [sys.executable, "-I", "-m", "slimemold.codex_tool"]


def parent_pid(pid: int) -> int:
    if sys.platform == "darwin":
        return darwin_proc.process_info(pid).parent
    result = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "ppid="],
        capture_output=True,
        text=True,
        check=True,
        timeout=2,
    )
    return int(result.stdout.strip())


UNIX_ADDRESS = re.compile(r"0x[0-9a-fA-F]+")


def valid_peers(raw: object) -> frozenset[str] | None:
    if not isinstance(raw, list) or not raw:
        return None
    if any(not isinstance(item, str) or UNIX_ADDRESS.fullmatch(item) is None for item in raw):
        return None
    return frozenset(raw)


def peer_addresses(pid: int, *, timeout: float = 2) -> list[str]:
    return sorted(
        {
            addr
            for r in files(pid, "ftn", "-U", timeout=timeout)
            if r.get("t") == "unix"
            and (name := r.get("n", "")).startswith("->")
            and UNIX_ADDRESS.fullmatch(addr := name[2:]) is not None
        }
    )


def socket_addresses(pid: int, *, timeout: float = 2) -> set[str]:
    return {
        r["d"]
        for r in files(pid, "ftd", "-U", timeout=timeout)
        if r.get("t") == "unix" and "d" in r
    }


def connected_terminal(
    pid: int, server: int, *, remaining: Callable[[], float] | None = None
) -> bool:
    peers = set(peer_addresses(pid, timeout=remaining() if remaining else 2))
    if not peers:
        return False
    return bool(
        peers.intersection(socket_addresses(server, timeout=remaining() if remaining else 2))
    )


def files(pid: int, fields: str, *selection: str, timeout: float = 2) -> list[dict[str, str]]:
    report = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), *selection, "-F" + fields],
        env={"LC_ALL": "C", "PATH": "/bin:/usr/bin"},
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )
    rows: list[dict[str, str]] = []
    for line in report.stdout.splitlines():
        if line.startswith("f"):
            rows.append({"f": line[1:]})
        elif rows and line:
            rows[-1][line[0]] = line[1:]
    return rows


def paired_pipes(worker: list[dict[str, str]], server: list[dict[str, str]]) -> bool:
    peers = {
        row.get("f"): row.get("n", "").removeprefix("->")
        for row in worker
        if row.get("t") == "PIPE" and re.fullmatch(r"->0x[0-9a-fA-F]+", row.get("n", ""))
    }
    ends = {row.get("d") for row in server if row.get("t") == "PIPE"}
    return set(peers) == {"0", "1"} and peers["0"] != peers["1"] and set(peers.values()) <= ends


def executable_image(pid: int) -> str | None:
    try:
        proc_pidpath = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath
        proc_pidpath.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
        proc_pidpath.restype = ctypes.c_int
        path = ctypes.create_string_buffer(4096)
        length = proc_pidpath(pid, path, len(path))
        raw = path.value
        if not (0 < length == len(raw) < len(path) - 1 and raw.startswith(b"/")):
            return None
        return raw.decode("utf-8")
    except (OSError, AttributeError, UnicodeDecodeError):
        return None


def native_tool(worker: int, server: int) -> bool:
    command = tool_command()
    if sys.platform == "darwin":
        try:
            argv = list(darwin_proc.process_argv(worker))
        except ValueError:
            return False
        if argv != command:
            image = executable_image(os.getpid())
            if image is None or executable_image(worker) != image or argv != [image, *command[1:]]:
                return False
    else:
        name = subprocess.run(
            ["/bin/ps", "-ww", "-p", str(worker), "-o", "command="],
            capture_output=True,
            text=True,
            check=True,
            timeout=2,
        ).stdout.strip()
        if name != " ".join(command):
            image = executable_image(os.getpid())
            if (
                image is None
                or executable_image(worker) != image
                or name != " ".join([image, *command[1:]])
            ):
                return False
    return paired_pipes(files(worker, "ftn", "-d", "0,1"), files(server, "ftd"))
