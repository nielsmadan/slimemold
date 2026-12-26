from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

PREPARE_MARKER = "--fleet-core-prepare"
INJECTED_MARKER = "--fleet-core-injected"


class StagePaths(NamedTuple):
    account_home: Path
    app_home: Path
    config_home: Path
    data_home: Path
    state_home: Path


@dataclass(frozen=True)
class InjectedStage:
    account_home: Path
    terminal_env: Mapping[str, str]
    handoff: str
    args: tuple[str, ...]


def injected_command(  # noqa: PLR0913
    python: Path,
    source: Path,
    harness: str,
    *,
    paths: StagePaths,
    env: Mapping[str, str],
    handoff: str,
    args: Sequence[str],
) -> tuple[str, ...]:
    tmux, pane = env.get("TMUX", ""), env.get("TMUX_PANE", "")
    if not (tmux and pane):
        tmux = pane = ""
    return (
        str(python),
        "-I",
        "-B",
        str(source),
        INJECTED_MARKER,
        harness,
        str(python.parent.parent),
        tmux,
        pane,
        *map(str, paths),
        handoff,
        *args,
    )


def parse_injected(python: Path, harness: str, fields: Sequence[str]) -> InjectedStage:
    match fields:
        case (named, runtime, tmux, pane, account, app, config, data, state, handoff, *args) if (
            named == harness and runtime == str(python.parent.parent)
        ):
            paths = (account, app, config, data, state)
        case _:
            raise ValueError("invalid injected launch stage")
    if not all(Path(path).is_absolute() for path in paths):
        raise ValueError("expected absolute injected launch stage paths")
    terminal = {"TMUX": tmux, "TMUX_PANE": pane} if tmux and pane else {}
    return InjectedStage(Path(account), terminal, handoff, tuple(args))
