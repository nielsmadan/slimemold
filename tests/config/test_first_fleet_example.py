import re
import tomllib
from pathlib import Path

import pytest

from slimemold.config.launcher_file import parse_launcher_file
from slimemold.config.sync import load_settings, render_agent
from slimemold.runtime.layout import load_agents
from slimemold.spores.spore_levels import load_levels

ROOT = Path(__file__).parents[2]
EXAMPLE = ROOT / "examples/first-fleet"
FILES = sorted(p for p in EXAMPLE.rglob("*") if p.is_file() and p.name != ".DS_Store")


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.relative_to(EXAMPLE).as_posix())
def test_getting_started_shows_the_example_file(path: Path) -> None:
    page = (ROOT / "docs/user/getting-started.md").read_text(encoding="utf-8")
    blocks = re.findall(r"^```\w+\n(.*?)^```$", page, re.DOTALL | re.MULTILINE)
    assert path.read_text(encoding="utf-8") in blocks


def test_slimemold_accepts_the_example() -> None:
    home = Path("/home/example")
    settings = load_settings(EXAMPLE / "config/config.toml", account_home=home)
    launcher = parse_launcher_file(
        tomllib.loads((EXAMPLE / "config/launcher.toml").read_text(encoding="utf-8")), home, ""
    )
    load_levels(EXAMPLE / "definitions")
    entries = [render_agent(a, settings, a.own) for a in load_agents(EXAMPLE / "definitions")]
    assert len(entries) == 1
    assert launcher.harnesses["claude"].home == settings.homes["claude"]
