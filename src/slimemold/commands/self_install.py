import argparse
from collections.abc import Sequence

from slimemold.install.cli import standalone_main


def add_self(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    commands.add_parser(
        "self",
        add_help=False,
        help="install, switch, restore, and roll back Slime Mold versions",
    )


def run_self_argv(argv: Sequence[str]) -> int:
    return standalone_main(argv, prog="slimemold self")


__all__ = ["add_self", "run_self_argv"]
