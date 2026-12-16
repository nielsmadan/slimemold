import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest

from slimemold import cli, service_policy
from slimemold.dispatch import Request, record_request
from slimemold.spore_start import runtime_directory

REQUEST = Request("widgets", "task", "lead", "normal", "Measure the title.")


def install_wrapper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = tmp_path / "bin"
    wrapper.mkdir()
    command = wrapper / "fleet-codex"
    command.write_text(
        "#!" + sys.executable + "\nimport json, sys\nfrom pathlib import Path\n"
        "with Path('calls').open('a') as out: print(json.dumps(sys.argv[1:]), file=out)\n"
    )
    command.chmod(0o700)
    tmux = wrapper / "tmux"
    tmux.write_text('#!/bin/sh\n[ "$*" = "-N -V" ]\n')
    tmux.chmod(0o700)
    monkeypatch.setenv("PATH", str(wrapper) + os.pathsep + os.defpath)


def test_lead_can_recover_a_partial_start_without_the_launcher_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    directory = tmp_path / "slimemold/clock"
    receipt = record_request(directory, REQUEST)
    args = ["spore", "start", receipt]
    monkeypatch.setattr(cli, "calling_agent", lambda: "another-lead")
    assert cli.main(args) == 1
    assert "only the dispatching lead" in capsys.readouterr().err

    monkeypatch.setattr(cli, "calling_agent", lambda: "lead")
    with monkeypatch.context() as patch:
        patch.setattr(
            service_policy,
            "installed_start_decision",
            lambda: service_policy.StartDecision("paused", "held by fixture"),
        )
        assert cli.main(args) == 0
    held = json.loads(capsys.readouterr().out)
    assert held["state"] == "paused"

    install_wrapper(tmp_path, monkeypatch)
    agents = tmp_path / "agents"
    spores = agents / "spores"
    spores.mkdir(parents=True)
    (agents / "AGENTS.md").write_text("Fleet rules.\n")
    (spores / "AGENTS.md").write_text("Worker role.\n")
    profiles = spores / "profiles.toml"
    profiles.write_text('[normal]\nharness="pi"\nmodel="example/model"\neffort="low"\n')
    config = directory.parent / "config.toml"
    config.write_text(
        'agents_dir="../agents"\nprompt_dir="prompts"\nwrapper_dir="../bin"\n'
        'bellhop_config="bellhop.toml"\ndefault_cwd=".."\n[homes]\ncodex=".."\n'
    )
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "fixture"),
    )
    assert cli.main(args) == 1
    assert "supports Codex profiles" in capsys.readouterr().err
    profiles.write_text('[normal]\nharness="codex"\nmodel="example"\neffort="low"\n')
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        monkeypatch.setenv("BELLHOP_RUNTIME_DIR", runtime)
        assert cli.main(args) == 0
        progress = json.loads(capsys.readouterr().out)
        assert (progress["attempt"], progress["state"]) == (held["attempt"], "waiting")
        calls = tmp_path / "calls"
        deadline = time.monotonic() + 3
        while not calls.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        role = directory / "spores" / f"spore-{held['attempt']}.md"
        assert (
            role.read_text()
            == "# AGENTS.md\n\nFleet rules.\n\n# spores/AGENTS.md\n\nWorker role.\n"
        )
        args_used = json.loads(calls.read_text())
        assert args_used[:5] == ["example", "low", str(role), "app-server", "--listen"]
        config.unlink()
        assert cli.main(args) == 0
        assert json.loads(capsys.readouterr().out) == progress
        assert len(calls.read_text().splitlines()) == 1


def test_runtime_directory_follows_bellhop_config_and_checks_ownership(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f"runtime_dir={json.dumps(str(tmp_path))}\n")
    tmp_path.chmod(0o700)
    assert runtime_directory(config, {}) == tmp_path
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError, match="mode 0700"):
        runtime_directory(config, {})
