import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from slimemold import __version__
from slimemold.sync import load_settings, synchronize


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="slimemold", description="Run a fleet of coding agents.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sync = parser.add_subparsers(dest="command").add_parser(
        "sync", help="render agent launch config"
    )
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    sync.add_argument("--config", type=Path, default=config_home / "slimemold" / "config.toml")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "sync":
        try:
            names = synchronize(load_settings(args.config))
        except (ValueError, OSError) as exc:
            print(f"slimemold sync: {exc}", file=sys.stderr)
            return 1
        print(f"Synced {len(names)} agents: {', '.join(names)}")
    return 0
