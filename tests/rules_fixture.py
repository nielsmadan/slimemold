import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from slimemold import rules, service_policy
from slimemold.cli import main

ALERT = "alerts.toml"


@dataclass(frozen=True)
class Checkout:
    repo: Path
    config: Path

    def git(self, *args: str) -> str:
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-C",
                str(self.repo),
                *args,
            ],
            env={
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            },
            text=True,
            timeout=10,
        ).strip()

    def commit(self) -> str:
        self.git("add", "-A")
        self.git("commit", "--allow-empty", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def sync(self, *args: str) -> int:
        return main(["sync", "--config", str(self.config), *args])

    def source(self, name: str, data: bytes) -> None:
        directory = self.repo / "rules"
        directory.mkdir(exist_ok=True)
        (directory / name).write_bytes(data)

    def pin(self, commit: str, *args: str) -> int:
        return self.sync("--rules-commit", commit, *args)

    @property
    def alert(self) -> Path:
        return self.config.with_name(ALERT)

    @property
    def current(self) -> Path:
        return self.config.parent / rules.STORE / "current"

    def outputs(self) -> dict[str, bytes]:
        return {
            name: (self.config.parent / name).read_bytes()
            for name in ("launch.toml", "schedule", "prompts/example.md")
        }


def sync_config(path: Path, agents_dir: str, recipients: list[str]) -> Path:
    path.write_text(
        f'agents_dir="{agents_dir}"\nprompt_dir="prompts"\nwrapper_dir="bin"\n'
        'bellhop_config="launch.toml"\ndefault_cwd="."\nschedule_file="schedule"\n'
        f'clock_recipients={recipients!r}\n[homes]\ncodex="home"\n'.replace("'", '"')
    )
    return path


def install_policy(monkeypatch: pytest.MonkeyPatch, anchor: Path, recipients: list[str]) -> Path:
    directory = anchor / "slimemold"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    anchor.chmod(0o700)
    path = directory / "clock.toml"
    path.write_text(f"clock_recipients={recipients!r}".replace("'", '"'))
    path.chmod(0o600)
    monkeypatch.setattr(
        service_policy, "installed_policy", lambda: service_policy.read_policy(anchor, os.getuid())
    )
    return path
