import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Never

from slimemold.antigravity_launch import exec_antigravity, prepare_antigravity
from slimemold.launcher import runtime_python

PREPARE_MARKER = "--fleet-core-prepare"
INJECTED_MARKER = "--fleet-core-injected"
INJECTED_HARNESS = "antigravity"


@dataclass(frozen=True)
class Installation:
    account_home: Path
    app_home: Path
    config_home: Path
    data_home: Path
    state_home: Path
    fleet_root: Path
    hooklinesinker: Path


@dataclass(frozen=True)
class InjectedStage:
    python: Path
    account_home: Path
    app_home: Path
    config_home: Path
    data_home: Path
    terminal_env: Mapping[str, str]


def injected_command(  # noqa: PLR0913
    python: Path,
    source: Path,
    *,
    installation: Installation,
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
        INJECTED_HARNESS,
        str(python.parent.parent),
        tmux,
        pane,
        str(installation.account_home),
        str(installation.app_home),
        str(installation.config_home),
        str(installation.data_home),
        str(installation.state_home),
        handoff,
        *args,
    )


def parse_injected(
    python: Path, fields: Sequence[str]
) -> tuple[InjectedStage, str, tuple[str, ...]]:
    match fields:
        case (harness, runtime, tmux, pane, account, app, config, data, state, handoff, *args) if (
            harness == INJECTED_HARNESS and runtime == str(python.parent.parent)
        ):
            paths = tuple(map(Path, (account, app, config, data, state)))
        case _:
            raise ValueError("invalid Antigravity injected stage")
    if not all(path.is_absolute() for path in paths):
        raise ValueError("expected absolute Antigravity injected stage paths")
    terminal = {"TMUX": tmux, "TMUX_PANE": pane} if tmux and pane else {}
    account_home, app_home, config_home, data_home, _ = paths
    stage = InjectedStage(python, account_home, app_home, config_home, data_home, terminal)
    return stage, handoff, tuple(args)


def run_antigravity(  # noqa: PLR0913
    params: Sequence[str],
    env: Mapping[str, str],
    *,
    source: Path,
    installation: Callable[[], Installation],
    injector: Callable[[Installation], tuple[Sequence[str], Mapping[str, str]]],
    child_env: Callable[[InjectedStage], Mapping[str, str]],
) -> Never:
    python = runtime_python(Path(sys.prefix), Path(__file__), isolated=bool(sys.flags.isolated))
    if not source.is_absolute() or source.resolve(strict=True) != source:
        raise ValueError("expected the resolved Antigravity wrapper source")
    match params:
        case (marker, *args) if marker == PREPARE_MARKER:
            paths = installation()
            shared = (
                paths.account_home,
                paths.app_home,
                paths.config_home,
                paths.data_home,
                paths.state_home,
            )
            if not all(path.is_absolute() for path in shared):
                raise ValueError("expected absolute Antigravity installation paths")
            handoff = prepare_antigravity(
                args,
                account_home=paths.account_home,
                app_home=paths.app_home,
                state_home=paths.state_home,
                fleet_root=paths.fleet_root,
                hooklinesinker=paths.hooklinesinker,
                origin_env=env,
            )
            prefix, injector_env = injector(paths)
            argv = (
                *prefix,
                *injected_command(
                    python, source, installation=paths, env=env, handoff=handoff, args=args
                ),
            )
            os.execve(argv[0], argv, injector_env)  # noqa: S606
        case (marker, *fields) if marker == INJECTED_MARKER:
            stage, handoff, launch_args = parse_injected(python, fields)
            exec_antigravity(handoff, launch_args, env=child_env(stage))
        case _:
            raise ValueError("expected a private Antigravity launch stage")
