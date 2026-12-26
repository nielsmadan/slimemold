import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Never

from slimemold.antigravity_launch import exec_antigravity, prepare_antigravity
from slimemold.launcher import StartHeld
from slimemold.scheduler.clock_io import child_environment

MARKER = "--fleet-core-injected"
HOOK_PYTHON = "AC_ANTIGRAVITY_HOOK_PYTHON"


def main(argv: Sequence[str], env: Mapping[str, str]) -> Never:
    source = Path(__file__).resolve()
    settings = json.loads(source.with_name("consumer.json").read_bytes())
    runtime = Path(settings["runtime"])
    python = str(runtime / "bin/python")
    if argv[1:2] == [MARKER]:
        match argv:
            case (
                _,
                _,
                "antigravity",
                pinned,
                tmux,
                pane,
                account,
                app,
                config,
                data,
                state,
                handoff,
                *args,
            ):
                pass
            case _:
                raise ValueError("fixture received an invalid injected stage")
        if (
            Path(argv[0]) != source
            or pinned != str(runtime)
            or (account, app, config, data, state)
            != tuple(settings[key] for key in ("account", "app", "config", "data", "state"))
        ):
            raise ValueError("fixture received an unpinned launch")
        child = child_environment(env)
        child.update(
            {
                "HOME": account,
                "XDG_CONFIG_HOME": config,
                "XDG_DATA_HOME": data,
                "PATH": settings["path"],
                "AGENT_HARNESS": "antigravity",
                "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
                HOOK_PYTHON: python,
            }
        )
        if tmux and pane:
            child.update(TMUX=tmux, TMUX_PANE=pane)
        exec_antigravity(handoff, args, env=child)
    if Path(argv[0]).name != "fleet-antigravity":
        raise ValueError("fixture expected the public launch alias")
    outer_args = argv[1:]
    try:
        handoff = prepare_antigravity(
            outer_args,
            account_home=Path(settings["account"]),
            app_home=Path(settings["app"]),
            state_home=Path(settings["state"]),
            fleet_root=Path(settings["fleet"]),
            hooklinesinker=Path(settings["hls"]),
            origin_env=env,
        )
    except StartHeld as exc:
        sys.exit(exc.exit_code)
    command = (
        python,
        "-I",
        "-B",
        str(source),
        MARKER,
        "antigravity",
        str(runtime),
        env.get("TMUX", ""),
        env.get("TMUX_PANE", ""),
        *(settings[key] for key in ("account", "app", "config", "data", "state")),
        handoff,
        *outer_args,
    )
    injector = str(settings["injector"])
    os.execve(injector, (injector, *command), child_environment(env))  # noqa: S606


if __name__ == "__main__":
    try:
        main(sys.argv, os.environ)
    except (OSError, ValueError, TypeError):
        sys.exit("fixture Antigravity launch refused")
