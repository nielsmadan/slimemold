import argparse
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Sequence

from slimemold.adapters.antigravity.antigravity_profile import hook_definitions
from slimemold.config.service_policy import service_home
from slimemold.sessions import launch


def add_launch(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    commands.add_parser(
        "launch",
        help="start a harness from the launcher file",
        usage=f"slimemold launch {launch.OPERANDS}",
        description="Replace this process with a harness, started as the launcher file says. "
        "FILE must be an absolute path.",
    )


def add_integration(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    integration = commands.add_parser("integration", help="export harness integrations")
    actions = integration.add_subparsers(required=True)
    export = actions.add_parser("export", help="print a named hooks fragment as JSON")
    export.add_argument("harness", choices=["antigravity"])


def run_integration() -> int:
    print(json.dumps(hook_definitions(), indent=2))
    return 0


def run_launch_argv(argv: Sequence[str]) -> int:
    try:
        if not sys.flags.isolated:
            command = [sys.executable, "-I", "-m", "slimemold.launch", *argv]
            os.execv(command[0], command)  # noqa: S606
        launch.main(argv, os.environ, service_home())
    except (ValueError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"slimemold launch: {error}", file=sys.stderr)
        return 1
