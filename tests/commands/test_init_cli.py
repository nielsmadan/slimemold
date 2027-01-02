import os
import stat
import subprocess
from pathlib import Path

import pytest

from slimemold import cli
from slimemold.commands import init_cli
from slimemold.config import service_policy, sync


def _write_stub(bin_dir: Path, name: str, body: str) -> Path:
    path = bin_dir / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _install_all_stubs(bin_dir: Path, log_file: Path, *, bellhop_agents: str = "") -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for tool in ("claude", "tmux", "callboard", "hooklinesinker"):
        _write_stub(bin_dir, tool, f'printf "%s %s\\n" "{tool}" "$*" >> "{log_file}"\nexit 0')
    _write_stub(
        bin_dir,
        "bellhop",
        f'printf "bellhop %s\\n" "$*" >> "{log_file}"\n'
        f'if [ "$1" = "agents" ]; then printf "%s" "{bellhop_agents}"; fi\n'
        "exit 0",
    )


def test_init_rejects_empty_and_larger_without_changing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for preset in ("empty", "larger"):
        rc = cli.main(["init", "--preset", preset, "--dir", str(tmp_path / "fleet")])
        assert rc == 1
        err = capsys.readouterr().err
        assert "not yet available" in err
        assert not (tmp_path / "fleet").exists()


def test_init_reports_missing_prerequisites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    rc = cli.main(["init", "--preset", "minimal", "--dir", str(tmp_path / "fleet")])
    assert rc == 1
    assert "missing required tool(s)" in capsys.readouterr().err


def test_init_guides_policy_then_claude_then_succeeds_and_undoes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    bin_dir = tmp_path / "stubs"
    log_file = tmp_path / "calls.log"
    _install_all_stubs(bin_dir, log_file)
    monkeypatch.setenv("PATH", str(bin_dir))

    fleet_dir = tmp_path / "first-fleet"
    config_dir = tmp_path / ".config" / "slimemold"
    bellhop_cfg = tmp_path / ".config" / "bellhop" / "config.toml"
    base_args = [
        "init",
        "--preset",
        "minimal",
        "--dir",
        str(fleet_dir),
        "--config-dir",
        str(config_dir),
        "--bellhop-config",
        str(bellhop_cfg),
    ]

    # 1. Policy unavailable -> prints sudo instructions and stops cleanly.
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("unavailable", "missing /etc/slimemold/clock.toml"),
    )
    assert cli.main(base_args) == 1
    assert "sudo mkdir -p /etc/slimemold" in capsys.readouterr().err

    # 2. Policy allowed, Claude first-start not done -> prints manual claude instructions.
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "ok"),
    )
    assert cli.main(base_args) == 1
    assert "CLAUDE_CONFIG_DIR=" in capsys.readouterr().err

    # 3. Claude first-start completed -> syncs and launches gardener.
    _write_stub(bin_dir, "slimemold", "exit 0")
    monkeypatch.setattr(sync, "installed_program", lambda _path, **_kw: True)
    (fleet_dir / "claude" / ".claude.json").write_text("{}\n", encoding="utf-8")
    assert cli.main(base_args) == 0
    out = capsys.readouterr().out
    assert "Launched gardener." in out
    assert "march-plants" in out
    assert bellhop_cfg.is_file()
    log_text = log_file.read_text(encoding="utf-8")
    assert "hooklinesinker install --consumer local" in log_text
    assert "hooklinesinker hooks install --agent claude" in log_text
    assert "bellhop launch gardener --start-prompt" in log_text

    # 4. Undo removes init-managed files and keeps .claude.json.
    assert (
        cli.main(
            [
                "init",
                "--undo",
                "--dir",
                str(fleet_dir),
                "--config-dir",
                str(config_dir),
                "--bellhop-config",
                str(bellhop_cfg),
            ]
        )
        == 0
    )
    assert (fleet_dir / "claude" / ".claude.json").is_file()
    assert not (config_dir / "config.toml").exists()


def test_init_undo_refuses_when_gardener_is_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    bin_dir = tmp_path / "stubs"
    log_file = tmp_path / "calls.log"
    _install_all_stubs(bin_dir, log_file, bellhop_agents="gardener  idle  2s\\n")
    monkeypatch.setenv("PATH", str(bin_dir))

    rc = cli.main(["init", "--undo", "--dir", str(tmp_path / "first-fleet")])
    assert rc == 1
    assert "active agent sessions are still running" in capsys.readouterr().err


def test_init_interactive_prompt_selects_preset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "3")
    rc = cli.main(["init", "--dir", str(tmp_path / "fleet")])
    assert rc == 1
    assert "preset 'larger' is not yet available" in capsys.readouterr().err


def test_run_tool_respects_custom_env(tmp_path: Path) -> None:
    res = init_cli._run_tool(
        ["/bin/sh", "-c", "printf '%s' \"$TEST_INIT_VAR\""],
        env={**os.environ, "TEST_INIT_VAR": "ok"},
    )
    assert isinstance(res, subprocess.CompletedProcess)
    assert res.stdout == "ok"
