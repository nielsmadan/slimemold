import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest

from slimemold.cli import main
from slimemold.commands import launch as launch_command
from slimemold.commands.common import BUILD
from slimemold.sessions import launch


def test_version_prints_the_package_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out == f"slimemold {BUILD.version}\n"


def test_no_arguments_exits_cleanly() -> None:
    assert main([]) == 0


LAUNCH = ["--config", "/example/launcher.toml", "pi", "p/m", "high", "/role.md", "--help"]


class Replaced(Exception):
    pass


def _fake_sys(isolated: int) -> SimpleNamespace:
    return SimpleNamespace(
        flags=SimpleNamespace(isolated=isolated),
        executable=sys.executable,
        stderr=sys.stderr,
    )


def test_launch_help_describes_the_operands(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(os, "execv", lambda *_: pytest.fail("launched"))
    with pytest.raises(SystemExit) as exit_info:
        main(["launch", "--help"])
    assert exit_info.value.code == 0
    assert "slimemold launch [--config FILE] {claude,codex,pi" in capsys.readouterr().out


def test_launch_restarts_the_interpreter_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, Sequence[str]]] = []

    def execv(program: str, argv: Sequence[str]) -> None:
        calls.append((program, argv))
        raise Replaced

    monkeypatch.setattr(launch_command, "sys", _fake_sys(0))
    monkeypatch.setattr(os, "execv", execv)
    with pytest.raises(Replaced):
        main(["launch", *LAUNCH])
    assert calls == [
        (sys.executable, [sys.executable, "-I", "-m", "slimemold.launch", *LAUNCH]),
    ]


def test_launch_runs_directly_when_already_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Sequence[str]] = []

    def start(argv: Sequence[str], _env: Mapping[str, str], _account: Path) -> None:
        calls.append(argv)
        raise Replaced

    monkeypatch.setattr(launch_command, "sys", _fake_sys(1))
    monkeypatch.setattr(launch, "main", start)
    with pytest.raises(Replaced):
        main(["launch", *LAUNCH])
    assert calls == [LAUNCH]


def test_launch_reports_wrong_operands(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(launch_command, "sys", _fake_sys(1))
    assert main(["launch", "unknown"]) == 1
    assert capsys.readouterr().err.startswith("slimemold launch: usage:")
