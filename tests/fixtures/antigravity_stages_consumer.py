import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from slimemold.antigravity_stages import InjectedStage, Installation, run_antigravity
from slimemold.clock_io import child_environment
from slimemold.launcher import StartHeld


def main(argv: Sequence[str], env: Mapping[str, str]) -> None:
    source = Path(__file__).resolve()
    settings = json.loads(source.with_name("consumer.json").read_bytes())
    python = str(Path(settings["runtime"]) / "bin/python")
    if Path(argv[0]) != source:
        if Path(argv[0]).name != "fleet-antigravity":
            raise ValueError("fixture expected the public launch alias")
        command = (python, "-I", "-B", str(source), "--fleet-core-prepare", *argv[1:])
        os.execve(python, command, {**env, "HOME": settings["account"]})  # noqa: S606

    def installation() -> Installation:
        return Installation(
            account_home=Path(env["HOME"]),
            app_home=Path(settings["app"]),
            config_home=Path(settings["config"]),
            data_home=Path(settings["data"]),
            state_home=Path(settings["state"]),
            fleet_root=Path(settings["fleet"]),
            hooklinesinker=Path(settings["hls"]),
        )

    def injector(_: Installation) -> tuple[tuple[str, ...], Mapping[str, str]]:
        return (settings["injector"],), child_environment(env)

    def child_env(stage: InjectedStage) -> Mapping[str, str]:
        return {
            **child_environment(env),
            "HOME": str(stage.account_home),
            "XDG_CONFIG_HOME": str(stage.config_home),
            "XDG_DATA_HOME": str(stage.data_home),
            "PATH": settings["path"],
            "AGENT_HARNESS": "antigravity",
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
            "AC_ANTIGRAVITY_HOOK_PYTHON": str(stage.python),
            **stage.terminal_env,
        }

    try:
        run_antigravity(
            argv[1:],
            env,
            source=source,
            installation=installation,
            injector=injector,
            child_env=child_env,
        )
    except StartHeld as exc:
        sys.exit(exc.exit_code)


if __name__ == "__main__":
    try:
        main(sys.argv, os.environ)
    except (OSError, ValueError, TypeError):
        sys.exit("fixture Antigravity launch refused")
