import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold.config import clock_service, service_policy
from slimemold.config.launcher_file import parse_launcher_file
from slimemold.config.sync import load_settings, render_agent
from slimemold.diagnostics import alerts, digest, usage_config
from slimemold.providers import pace_config
from slimemold.runtime.layout import load_agents
from slimemold.spores.spore_levels import load_levels

ROOT = Path(__file__).parents[2]
FIRST_FLEET = ROOT / "examples/first-fleet"
EXAMPLE = ROOT / "examples/unattended"
FILES = sorted(
    p for p in EXAMPLE.rglob("*") if p.is_file() and p.name not in {".DS_Store", "README.md"}
)
DOCS = (
    ROOT / "docs/user/alerts-and-the-daily-digest.md",
    ROOT / "docs/user/health-history-and-the-watchdog.md",
    ROOT / "docs/user/usage-and-limits.md",
)
WATCHDOG_TOP_KEYS = {
    "state_dir",
    "clock_policy",
    "poll_interval_secs",
    "command_timeout_secs",
    "selfcheck_deadline_secs",
    "rollback_timeout_secs",
    "window_secs",
    "failed_runs_for_rollback",
    "missed_slots_for_rollback",
    "commands",
}
WATCHDOG_COMMAND_KEYS = {"version", "health", "selfcheck", "rollback", "alert", "pause", "resume"}


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.relative_to(EXAMPLE).as_posix())
def test_user_guides_show_the_example_file(path: Path) -> None:
    blocks = {
        block
        for doc in DOCS
        for block in re.findall(
            r"^```[^\n]*\n(.*?)^```$", doc.read_text(encoding="utf-8"), re.DOTALL | re.MULTILINE
        )
    }
    assert path.read_text(encoding="utf-8") in blocks


def test_slimemold_accepts_the_unattended_example(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    program = tmp_path / "bin/slimemold"
    program.parent.mkdir(parents=True)
    program.write_text("#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o700)

    settings = replace(
        load_settings(FIRST_FLEET / "config/config.toml", account_home=home),
        program=program,
    )
    parse_launcher_file(
        tomllib.loads((FIRST_FLEET / "config/launcher.toml").read_text(encoding="utf-8")), home, ""
    )
    load_levels(FIRST_FLEET / "definitions")
    entries = [render_agent(a, settings, a.own) for a in load_agents(FIRST_FLEET / "definitions")]
    assert len(entries) == 1

    assert alerts.load_room(EXAMPLE / "config/alerts.toml") == "alerts"
    loaded_digest = digest.load_settings(EXAMPLE / "config/digest.toml")
    assert loaded_digest is not None
    assert loaded_digest.room == "digest"
    assert loaded_digest.at.strftime("%H:%M") == "08:00"

    loaded_pace = pace_config.load_settings(EXAMPLE / "config/pace.toml")
    assert loaded_pace is not None
    assert list(loaded_pace.subscriptions) == ["anthropic"]

    loaded_usage = usage_config.load_settings(
        EXAMPLE / "config/usage.toml", account_home=home, homes=settings.homes
    )
    assert loaded_usage is not None
    assert loaded_usage.roots == {"claude": (home / "first-fleet/claude/projects",)}

    service = clock_service.parse_clock_service_config(
        tomllib.loads((EXAMPLE / "etc/clock-service.toml").read_text(encoding="utf-8")),
        home,
        "0" * 64,
    )
    assert service.alert_command == "/opt/example/bin/alert-to-file"
    assert service.waiting_enabled is False

    etc = tmp_path / "etc"
    policy_dir = etc / "slimemold"
    policy_dir.mkdir(parents=True)
    policy_file = policy_dir / "clock.toml"
    policy_file.write_text(
        (EXAMPLE / "etc/clock.toml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    etc.chmod(0o755)
    policy_dir.chmod(0o755)
    policy_file.chmod(0o644)
    policy = service_policy.read_policy(etc, os.getuid())
    assert policy.administrator_list == frozenset({"gardener"})
    assert policy.pause_marker == Path("/var/db/watchdog/paused")


def test_watchdog_config_matches_schema() -> None:
    data = tomllib.loads((EXAMPLE / "etc/watchdog.toml").read_text(encoding="utf-8"))
    assert data.keys() <= WATCHDOG_TOP_KEYS
    for key in ("state_dir", "clock_policy"):
        assert Path(data[key]).is_absolute()
    for key in (
        "poll_interval_secs",
        "command_timeout_secs",
        "selfcheck_deadline_secs",
        "window_secs",
    ):
        assert isinstance(data[key], int) and data[key] > 0
    for key in ("failed_runs_for_rollback", "missed_slots_for_rollback"):
        assert isinstance(data[key], int) and 1 <= data[key] <= 100
    commands = data["commands"]
    assert commands.keys() <= WATCHDOG_COMMAND_KEYS
    for key in ("version", "health", "selfcheck", "alert"):
        argv = commands[key]
        assert isinstance(argv, list) and argv and Path(argv[0]).is_absolute()
    for key in ("pause", "resume"):
        for argv in commands[key]:
            assert isinstance(argv, list) and argv and Path(argv[0]).is_absolute()


def test_alert_to_file_sends_and_deduplicates(tmp_path: Path) -> None:
    script = EXAMPLE / "bin/alert-to-file"
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    argv = [
        sys.executable,
        str(script),
        "send",
        "alerts",
        "--from",
        "slimemold",
        "--key",
        "k1",
        "--json",
    ]
    first = subprocess.run(
        argv, input="disk low", text=True, capture_output=True, env=env, check=True
    )
    second = subprocess.run(
        argv, input="disk low", text=True, capture_output=True, env=env, check=True
    )
    assert json.loads(first.stdout) == {"ok": True}
    assert json.loads(second.stdout) == {"ok": True}
    lines = (tmp_path / "first-fleet/alerts/alerts.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {
        "room": "alerts",
        "from": "slimemold",
        "key": "k1",
        "text": "disk low",
    }
    md = subprocess.run(
        [
            sys.executable,
            str(script),
            "send",
            "alerts",
            "--from",
            "slimemold",
            "--key",
            "k2",
            "--markdown",
            "--json",
        ],
        input="# Summary",
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    assert json.loads(md.stdout) == {"ok": True}
