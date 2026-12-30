import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Never

from slimemold.runtime.child_runs import RUN_LOG
from slimemold.runtime.files import read_file
from slimemold.spores.attempt_origin import unique_fields

RECORD_BYTES = 64 * 1024
LOCALE = "LC_"
FOREIGN = ("SLIMEMOLD_", "BELLHOP_", "CALLBOARD_", RUN_LOG)
HOME_VARIABLES = frozenset({"CLAUDE_CONFIG_DIR", "CODEX_HOME", "PI_CODING_AGENT_DIR"})


@dataclass(frozen=True)
class PaneStart:
    home: str
    cwd: str
    command: tuple[str, ...]
    names: tuple[str, ...]
    home_variable: str = "CLAUDE_CONFIG_DIR"


@dataclass(frozen=True)
class ForkRecord:
    receipt: str
    socket: str
    socket_file: tuple[int, int]
    server: str
    mark: str
    pane: PaneStart

    def fields(self) -> dict[str, object]:
        return {"schema_version": 1, **asdict(self)}


def texts(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("not a usable fork record")
    return tuple(value)


def read_record(path: Path) -> ForkRecord | None:
    raw = read_file(path, RECORD_BYTES, private=True)
    if raw is None:
        return None
    match json.loads(raw, object_pairs_hook=unique_fields):
        case {
            "schema_version": 1,
            "receipt": str(receipt),
            "socket": str(socket),
            "socket_file": [int(device), int(inode)],
            "server": str(server),
            "mark": str(mark),
            "pane": {
                "home": str(home),
                "cwd": str(cwd),
                "command": command,
                "names": names,
                **rest,
            },
        } if set(rest) <= {"home_variable"}:
            home_variable = rest.get("home_variable", "CLAUDE_CONFIG_DIR")
            if not isinstance(home_variable, str) or home_variable not in HOME_VARIABLES:
                raise ValueError("not a usable fork record")
            pane = PaneStart(home, cwd, texts(command), texts(names), home_variable)
            return ForkRecord(receipt, socket, (device, inode), server, mark, pane)
        case _:
            raise ValueError("not a usable fork record")


def allowed(name: str, names: Sequence[str]) -> bool:
    return (name in names or name.startswith(LOCALE)) and not name.startswith(FOREIGN)


def pane_environment(
    env: Mapping[str, str],
    names: Sequence[str],
    home: str,
    variable: str = "CLAUDE_CONFIG_DIR",
) -> dict[str, str]:
    kept = {name: value for name, value in env.items() if allowed(name, names)}
    return {**kept, variable: home}


def main(path: Path, env: Mapping[str, str]) -> Never:
    record = read_record(path)
    if record is None:
        raise ValueError("the fork's record is missing")
    pane = record.pane
    os.chdir(pane.cwd)
    child = pane_environment(env, pane.names, pane.home, pane.home_variable)
    os.execve(pane.command[0], pane.command, child)  # noqa: S606


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]), os.environ)
    except (IndexError, ValueError, OSError, RecursionError) as error:
        sys.exit(f"slimemold fork: {error}")
