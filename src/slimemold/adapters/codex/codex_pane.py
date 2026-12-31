import re
import shlex
import subprocess
from collections.abc import Mapping
from pathlib import Path


def pane_location(target: str) -> tuple[str, str]:
    match shlex.split(target):
        case ["-S", socket, name] if Path(socket).is_absolute():
            pass
        case _:
            raise ValueError("unsupported Bellhop tmux target")
    match = re.fullmatch(r"[^:]+:(%[0-9]+)", name)
    if not match:
        raise ValueError("missing bound tmux pane")
    return socket, match[1]


def inventory(
    socket: str, env: Mapping[str, str], *, timeout: float | None = None
) -> dict[str, int]:
    limit = 2.0 if timeout is None else min(2.0, timeout)
    if limit <= 0:
        raise TimeoutError("call deadline expired before tmux pane query")
    result = subprocess.run(
        ["tmux", "-S", socket, "list-panes", "-a", "-F", "#{pane_id} #{pane_pid}"],
        env={**env, "LC_ALL": "C"},
        capture_output=True,
        text=True,
        timeout=limit,
        check=False,
    )
    if result.returncode:
        if result.stderr.strip() in {
            f"no server running on {socket}",
            f"error connecting to {socket} (No such file or directory)",
        }:
            return {}
        raise ValueError("could not inspect the bound tmux server")
    panes: dict[str, int] = {}
    for line in result.stdout.splitlines():
        row = re.fullmatch(r"(%[0-9]+) ([1-9][0-9]*)", line)
        if not row or panes.setdefault(row[1], int(row[2])) != int(row[2]):
            raise ValueError("invalid tmux pane inventory")
    if not panes:
        raise ValueError("empty tmux pane inventory")
    return panes


def pane_root(target: str, env: Mapping[str, str], *, timeout: float | None = None) -> int | None:
    socket, pane = pane_location(target)
    return inventory(socket, env, timeout=timeout).get(pane)
