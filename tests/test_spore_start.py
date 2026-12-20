import json
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from slimemold import attempt_drop, attempt_start, cli, service_policy
from slimemold.dispatch import Request, begin_attempt, record_request
from slimemold.spore_start import launcher_for, runtime_directory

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
        'bellhop_config="../bellhop/config.toml"\ndefault_cwd=".."\n[homes]\ncodex=".."\n'
    )
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "fixture"),
    )
    assert cli.main(args) == 1
    assert "expected a configured Pi home" in capsys.readouterr().err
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
        args_used = json.loads(calls.read_text())
        role = Path(args_used[2])
        assert role.is_relative_to(directory / "spores")
        assert role.name == f"spore-{held['attempt']}.md"
        assert (
            role.read_text()
            == "# AGENTS.md\n\nFleet rules.\n\n# spores/AGENTS.md\n\nWorker role.\n"
        )
        assert args_used[:5] == ["example", "low", str(role), "app-server", "--listen"]
        config.unlink()
        assert cli.main(args) == 0
        assert json.loads(capsys.readouterr().out) == progress
        assert len(calls.read_text().splitlines()) == 1


def test_fresh_start_requires_matching_bellhop_config(tmp_path: Path) -> None:
    config = tmp_path / "slimemold"
    config.mkdir()
    (config / "config.toml").write_text(
        'agents_dir="agents"\nprompt_dir="prompts"\nwrapper_dir="bin"\n'
        'bellhop_config="other.toml"\ndefault_cwd="."\n[homes]\ncodex="."\n'
    )
    with pytest.raises(ValueError, match="bellhop_config does not match"):
        launcher_for(tmp_path, {"XDG_CONFIG_HOME": str(tmp_path)}, REQUEST, "attempt")


def test_first_start_creates_the_configured_private_runtime(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    runtime = tmp_path / "run"
    config.write_text(f"runtime_dir={json.dumps(str(runtime))}\n")
    assert runtime_directory(config, {}) == runtime
    assert runtime.stat().st_mode & 0o777 == 0o700
    runtime.chmod(0o755)
    with pytest.raises(ValueError, match="mode 0700"):
        runtime_directory(config, {})


def test_dropped_attempt_cannot_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "calling_agent", lambda: REQUEST.lead)
    directory = tmp_path / "slimemold/clock"
    receipt = record_request(directory, REQUEST)
    attempt = begin_attempt(directory, receipt)
    attempt_drop.record_drop(directory, attempt.id, "Superseded", lambda: REQUEST.lead)
    assert cli.main(["spore", "start", receipt]) == 1
    assert "dropped this attempt before startup" in capsys.readouterr().err


def test_preparation_frees_the_writer_and_rechecks_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decision = service_policy.StartDecision("allowed", "fixture")
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: decision)
    preparing = Event()
    release = Event()

    def prepare(_request: Request, _attempt: str) -> attempt_start.FleetLauncher:
        preparing.set()
        assert release.wait(8)
        return attempt_start.FleetLauncher(
            {}, tmp_path / "role.md", tmp_path, lambda _: pytest.fail("start during hold")
        )

    receipt = record_request(tmp_path, REQUEST)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            attempt_start.start_for_readiness,
            tmp_path,
            receipt,
            prepare,
            deadline=int(time.time()) + 60,
        )
        assert preparing.wait(3)
        try:
            record_request(tmp_path, replace(REQUEST, task="other"))
            decision = service_policy.StartDecision("paused", "hold during preparation")
        finally:
            release.set()
        assert future.result(timeout=3).held == decision
