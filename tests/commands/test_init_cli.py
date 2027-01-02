import json
import stat
from pathlib import Path

import pytest

from slimemold import cli
from slimemold.config import service_policy, sync


def _write_stub(bin_dir: Path, name: str, body: str) -> Path:
    path = bin_dir / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _install_all_stubs(
    bin_dir: Path,
    log_file: Path,
    *,
    bellhop_agents_json: str = '{"agents": []}',
    bellhop_agents_rc: int = 0,
    bellhop_launch_rc: int = 0,
) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for tool in ("claude", "tmux", "callboard", "hooklinesinker"):
        _write_stub(bin_dir, tool, f'printf "%s %s\\n" "{tool}" "$*" >> "{log_file}"\nexit 0')
    _write_stub(
        bin_dir,
        "bellhop",
        f'printf "bellhop %s\\n" "$*" >> "{log_file}"\n'
        'if [ "$1" = "agents" ]; then\n'
        f"  printf '%s' '{bellhop_agents_json}'\n"
        f"  exit {bellhop_agents_rc}\n"
        "fi\n"
        f"exit {bellhop_launch_rc}\n",
    )


def test_init_rejects_empty_and_larger_without_changing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for preset in ("empty", "larger"):
        rc = cli.main(["init", "--preset", preset, "--dir", str(tmp_path / "fleet")])
        assert rc == 1
        assert "not yet available" in capsys.readouterr().err
        assert not (tmp_path / "fleet").exists()


def test_init_reports_missing_prerequisites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    rc = cli.main(["init", "--preset", "minimal", "--dir", str(tmp_path / "fleet")])
    assert rc == 1
    assert "missing required tool(s)" in capsys.readouterr().err


def test_init_policy_guidance_distinguishes_missing_paused_and_untrusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    bin_dir = tmp_path / "stubs"
    log_file = tmp_path / "calls.log"
    _install_all_stubs(bin_dir, log_file)
    monkeypatch.setenv("PATH", str(bin_dir))
    base_args = ["init", "--preset", "minimal", "--dir", str(tmp_path / "first-fleet")]

    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("paused", "pause marker present"),
    )
    assert cli.main(base_args) == 1
    err = capsys.readouterr().err
    assert "paused" in err
    assert "sudo tee /etc/slimemold/clock.toml" not in err

    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("unavailable", "clock policy must be root-owned"),
    )
    assert cli.main(base_args) == 1
    err = capsys.readouterr().err
    assert "Repair /etc/slimemold/clock.toml" in err
    assert "sudo tee /etc/slimemold/clock.toml" not in err

    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("unavailable", "missing /etc/slimemold/clock.toml"),
    )
    assert cli.main(base_args) == 1
    assert "sudo mkdir -p /etc/slimemold" in capsys.readouterr().err


def test_init_syncs_launches_skips_second_launch_and_undoes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    bin_dir = tmp_path / "stubs"
    log_file = tmp_path / "calls.log"
    _install_all_stubs(bin_dir, log_file)
    _write_stub(bin_dir, "slimemold", "exit 0")
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "ok"),
    )
    monkeypatch.setattr(sync, "installed_program", lambda _path, **_kw: True)

    fleet_dir = tmp_path / "first-fleet"
    config_dir = tmp_path / ".config" / "slimemold"
    bellhop_cfg = tmp_path / ".config" / "bellhop" / "config.toml"
    base_args = [
        "init",
        "--preset",
        "minimal",
        "--dir",
        str(fleet_dir),
    ]

    # First run without --prepared stops before launch with manual guidance and --prepared resume cmd.
    assert cli.main(base_args) == 1
    out_err = capsys.readouterr()
    assert "cp -n" in out_err.out
    assert "--prepared" in out_err.err
    assert (
        "bellhop launch" not in log_file.read_text(encoding="utf-8") if log_file.exists() else True
    )
    assert bellhop_cfg.is_file()

    # Resume with --prepared skips sync (intact) and launches gardener.
    prepared_args = [*base_args, "--prepared"]
    assert cli.main(prepared_args) == 0
    out = capsys.readouterr().out
    assert "Launched gardener." in out
    assert "march-plants" in out
    assert "hooklinesinker install" not in log_file.read_text(encoding="utf-8")

    # Resume when gardener is already live -> skips launching a second gardener.
    live_json = json.dumps(
        {
            "agents": [
                {
                    "agent": "gardener",
                    "harness": "claude",
                    "configured": True,
                    "binding": {"state": "live", "session_id": "s1"},
                }
            ]
        }
    )
    _install_all_stubs(bin_dir, log_file, bellhop_agents_json=live_json)
    assert cli.main(prepared_args) == 0
    assert "gardener is already running; skipping launch." in capsys.readouterr().out

    # Undo while gardener is live -> refused.
    assert cli.main(["init", "--undo", "--dir", str(fleet_dir)]) == 1
    assert "active session(s) still running (gardener)" in capsys.readouterr().err

    # Undo while another agent is live -> names that agent, not gardener.
    other_live = json.dumps(
        {"agents": [{"agent": "my-own-agent", "binding": {"state": "live", "session_id": "s2"}}]}
    )
    _install_all_stubs(bin_dir, log_file, bellhop_agents_json=other_live)
    assert cli.main(["init", "--undo", "--dir", str(fleet_dir)]) == 1
    other_err = capsys.readouterr().err
    assert "my-own-agent" in other_err
    assert "Stop gardener" not in other_err

    # Undo once no sessions are live -> succeeds and does not suggest sudo rm.
    _install_all_stubs(bin_dir, log_file, bellhop_agents_json='{"agents": []}')
    assert cli.main(["init", "--undo", "--dir", str(fleet_dir)]) == 0
    undo_out = capsys.readouterr().out
    assert "sudo rm -r /etc/slimemold" not in undo_out
    assert not (config_dir / "config.toml").exists()


def test_init_undo_fails_closed_on_unverifiable_bellhop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    bin_dir = tmp_path / "stubs"
    log_file = tmp_path / "calls.log"
    _install_all_stubs(bin_dir, log_file, bellhop_agents_json="not-json", bellhop_agents_rc=0)
    monkeypatch.setenv("PATH", str(bin_dir))

    rc = cli.main(["init", "--undo", "--dir", str(tmp_path / "first-fleet")])
    assert rc == 1
    assert "refused" in capsys.readouterr().err

    # Unknown binding state in a non-null binding must also fail closed.
    unknown_state = json.dumps({"agents": [{"agent": "gardener", "binding": {"state": "mystery"}}]})
    _install_all_stubs(bin_dir, log_file, bellhop_agents_json=unknown_state, bellhop_agents_rc=0)
    rc2 = cli.main(["init", "--undo", "--dir", str(tmp_path / "first-fleet")])
    assert rc2 == 1
    assert "unknown state" in capsys.readouterr().err


def test_init_interactive_prompt_selects_preset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "3")
    rc = cli.main(["init", "--dir", str(tmp_path / "fleet")])
    assert rc == 1
    assert "preset 'larger' is not yet available" in capsys.readouterr().err
