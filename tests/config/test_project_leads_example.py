import re
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold.config.launcher_file import parse_launcher_file
from slimemold.config.sync import load_settings, render_agent
from slimemold.reviews import poll_releases
from slimemold.reviews.poll import load_settings as load_poll
from slimemold.runtime.layout import load_agents
from slimemold.spores.spore_levels import load_levels

ROOT = Path(__file__).parents[2]
EXAMPLE = ROOT / "examples/project-leads"
FILES = sorted(p for p in EXAMPLE.rglob("*") if p.is_file() and p.name != ".DS_Store")


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.relative_to(EXAMPLE).as_posix())
def test_spores_guide_shows_the_example_file(path: Path) -> None:
    page = (ROOT / "docs/user/spores-and-levels.md").read_text(encoding="utf-8")
    blocks = re.findall(r"^```\w+\n(.*?)^```$", page, re.DOTALL | re.MULTILINE)
    assert path.read_text(encoding="utf-8") in blocks


def test_slimemold_accepts_the_example(tmp_path: Path) -> None:
    home = Path("/home/example")
    program = tmp_path / "bin/slimemold"
    program.parent.mkdir(parents=True)
    program.write_text("#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o700)
    settings = replace(
        load_settings(EXAMPLE / "config/config.toml", account_home=home),
        program=program,
    )
    launcher = parse_launcher_file(
        tomllib.loads((EXAMPLE / "config/launcher.toml").read_text(encoding="utf-8")), home, ""
    )
    levels = load_levels(EXAMPLE / "definitions")
    poll = load_poll(EXAMPLE / "config/poll.toml")
    entries = [render_agent(a, settings, a.own) for a in load_agents(EXAMPLE / "definitions")]
    assert len(entries) == 2
    assert set(levels) == {"low", "mid", "high"}
    assert launcher.harnesses["claude"].home == settings.homes["claude"]
    assert poll is not None
    assert {repo.slug: repo.lead for repo in poll.repos} == {
        "owner/sprout": "sprout-lead",
        "owner/compost": "compost-lead",
    }
    assert all(repo.review == "author" for repo in poll.repos)
    releases = poll_releases.load_settings(EXAMPLE / "config/releases.toml")
    assert releases is not None
    assert set(releases.repos) == {repo.slug for repo in poll.repos}
