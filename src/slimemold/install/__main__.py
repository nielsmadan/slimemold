import importlib
import sys
import types
from pathlib import Path
from typing import cast


def _run() -> int:
    pkg_dir = Path(__file__).resolve().parent
    if __package__:
        cli = importlib.import_module(".cli", package=__package__)
        source_root: Path | None = None
    else:
        # Unpacked standalone directory: register package stubs pointing only here.
        parent = types.ModuleType("slimemold")
        parent.__path__ = [str(pkg_dir.parent)]
        pkg = types.ModuleType("slimemold.install")
        pkg.__path__ = [str(pkg_dir)]
        sys.modules["slimemold"] = parent
        sys.modules["slimemold.install"] = pkg
        cli = importlib.import_module("slimemold.install.cli")
        candidate = pkg_dir.parent.parent.parent
        source_root = candidate if (candidate / "pyproject.toml").is_file() else None
    return cast(int, cli.standalone_main(source_root=source_root))


if __name__ == "__main__":
    raise SystemExit(_run())
