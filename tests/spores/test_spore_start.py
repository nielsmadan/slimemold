import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Literal
from unittest.mock import Mock

import pytest

from fixtures.dispatch_fixture import Worker
from fixtures.provider_fixture import record
from slimemold import cli
from slimemold.adapters.opencode.opencode_spawn import OpenCodeSpawner
from slimemold.commands import common as cli_common
from slimemold.config import service_policy
from slimemold.config.sync import load_settings
from slimemold.jobs.definitions import EXCLUDED_HARNESSES
from slimemold.runtime import self_exit
from slimemold.runtime.launch_records import Kind, note_process_list_error
from slimemold.runtime.layout import Engine
from slimemold.runtime.leftover_sessions import Generation
from slimemold.scheduler.clock_io import child_environment
from slimemold.sessions.private_terminal import OwnedTerminal
from slimemold.spores import (
    attempt_drop,
    attempt_opencode,
    attempt_readiness,
    attempt_start,
    spore_checkout,
    spore_levels,
    spore_sandbox,
    spore_start,
)
from slimemold.spores.attempt_readiness import Readiness
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction
from slimemold.spores.spore_start import launcher_for, runtime_directory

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
    monkeypatch.setattr(cli_common, "calling_agent", lambda: "another-lead")
    assert cli.main(args) == 1
    assert "only the dispatching lead" in capsys.readouterr().err

    monkeypatch.setattr(cli_common, "calling_agent", lambda: "lead")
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


def test_a_worker_is_not_started_while_the_provider_of_its_profile_is_out(tmp_path: Path) -> None:
    config = tmp_path / "slimemold"
    (config / "agents/spores").mkdir(parents=True)
    (config / "config.toml").write_text(
        'agents_dir="agents"\nprompt_dir="prompts"\nwrapper_dir="bin"\n'
        'bellhop_config="../bellhop/config.toml"\ndefault_cwd="."\n[homes]\ncodex="."\n'
    )
    (config / "agents/spores/profiles.toml").write_text(
        '[normal]\nharness="codex"\nmodel="mini"\neffort="low"\n'
        '[large]\nharness="claude"\nmodel="opus"\neffort="high"\n'
    )
    record(config, "openai")
    with pytest.raises(
        ValueError, match=r"openai is out until .*; profiles that can be used: large"
    ):
        launcher_for(tmp_path, {"XDG_CONFIG_HOME": str(tmp_path)}, REQUEST, "attempt")
    (config / "agents/spores/levels.toml").write_text('[low]\nopenai="normal"\nanthropic="large"\n')
    with pytest.raises(
        ValueError, match=r"openai is out until .*Dispatch the task again under a new task key"
    ):
        launcher_for(tmp_path, {"XDG_CONFIG_HOME": str(tmp_path)}, REQUEST, "attempt")


def test_launcher_for_resolves_tilde_against_account_home_when_home_is_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    account = tmp_path / "account"
    foreign = tmp_path / "harness-home"
    monkeypatch.setenv("HOME", str(foreign))
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(foreign))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(account / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(service_policy, "service_home", lambda: account)
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "fixture"),
    )
    monkeypatch.setattr(cli_common, "calling_agent", lambda: REQUEST.lead)
    config = account / ".config/slimemold"
    (account / "agents/spores").mkdir(parents=True)
    config.mkdir(parents=True)
    (config / "config.toml").write_text(
        'agents_dir="~/agents"\nprompt_dir="~/prompts"\nwrapper_dir="~/bin"\n'
        'bellhop_config="~/.config/bellhop/config.toml"\ndefault_cwd="~/work"\n'
        '[homes]\ncodex="~/homes/codex"\n'
    )
    (account / "agents/spores/profiles.toml").write_text(
        '[normal]\nharness="codex"\nmodel="mini"\neffort="low"\n'
        '[large]\nharness="claude"\nmodel="opus"\neffort="high"\n'
    )
    record(config, "openai")
    env = child_environment(
        {
            "HOME": str(foreign),
            "ANTIGRAVITY_HOME": str(foreign),
            "XDG_CONFIG_HOME": str(account / ".config"),
        }
    )
    with pytest.raises(
        ValueError, match=r"openai is out until .*; profiles that can be used: large"
    ):
        launcher_for(tmp_path, env, REQUEST, "attempt")

    receipt = record_request(tmp_path / "state/slimemold/clock", REQUEST)
    assert cli.main(["spore", "start", receipt]) == 1
    assert "profiles that can be used: large" in capsys.readouterr().err


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_a_worker_without_wrappers_starts_through_the_packaged_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    config = tmp_path / "slimemold"
    (config / "agents/spores").mkdir(parents=True)
    launcher_file = config / "launcher.toml"
    launcher_file.write_text(f'[{harness}]\nhome="{tmp_path}"\n')
    launcher_file.chmod(0o600)
    (config / "config.toml").write_text(
        'agents_dir="agents"\nprompt_dir="prompts"\nlauncher_file="launcher.toml"\n'
        f'bellhop_config="../bellhop/config.toml"\ndefault_cwd=".."\n[homes]\n{harness}=".."\n'
    )
    for role in ("agents/AGENTS.md", "agents/spores/AGENTS.md"):
        (config / role).write_text("Role.\n")
    (config / "agents/spores/profiles.toml").write_text(
        f'[normal]\nharness="{harness}"\nmodel="example/model"\neffort="low"\n'
    )
    started: list[tuple[str, tuple[str, ...] | None]] = []

    def spawner(
        _directory: Path, _cwd: Path, env: dict[str, str], *, managed: tuple[str, ...] | None
    ) -> None:
        started.append((env["PATH"], managed))

    monkeypatch.setattr(spore_start, f"{harness.capitalize()}Spawner", spawner)
    monkeypatch.setattr(spore_start, "export_relay", lambda *_: tmp_path / "relay.json")
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        env = {
            "XDG_CONFIG_HOME": str(tmp_path),
            "BELLHOP_RUNTIME_DIR": runtime,
            "PATH": "/usr/bin:/bin",
        }
        launcher_for(tmp_path / "state", env, REQUEST, "a" * 32)
    module = (sys.executable, "-I", "-m", "slimemold.launch")
    assert started == [("/usr/bin:/bin", (*module, "--config", str(launcher_file), harness))]


def test_a_sandboxed_workers_role_carries_the_notes_on_its_tools(tmp_path: Path) -> None:
    (tmp_path / "spores").mkdir()
    for name in ("AGENTS.md", "spores/AGENTS.md"):
        (tmp_path / name).write_text("Role.\n")
    role = spore_start.prepare_role(
        tmp_path / "state", tmp_path, "spore-1", tmp_path / "clone", notes=("Leave it off.",)
    )
    assert role.read_text().endswith("requirement for this task.\n\nLeave it off.\n")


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
    monkeypatch.setattr(cli_common, "calling_agent", lambda: REQUEST.lead)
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


def prepare_waiting_worker(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> None:
    with transaction(worker.directory, initialize=False) as db:
        attempt_readiness.load_exchange(db, worker.attempt, worker.deadline)
    monkeypatch.setattr(cli_common, "clock_state_dir", lambda _: worker.directory)


@pytest.mark.parametrize("with_note", [False, True], ids=["plain", "after-process-list-timeout"])
def test_wait_drives_late_join_and_answer(
    worker: Worker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    with_note: bool,
) -> None:
    prepare_waiting_worker(worker, monkeypatch)
    monkeypatch.setattr(cli_common, "calling_agent", lambda: "lead")
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)
    if with_note:
        note_process_list_error(
            worker.directory, f"spore-{worker.attempt}", subprocess.TimeoutExpired("/bin/ps", 3)
        )
        assert (worker.directory / "spore-start-notes" / f"{worker.attempt}.txt").is_file()
    people = worker.people.copy()
    worker.people.clear()
    sleeps = 0

    def sleep(_: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 1:
            worker.people.extend(people)
        elif sleeps == 2:
            assert worker.answer().state == "ready"
        else:
            pytest.fail("unexpected extra poll")

    monkeypatch.setattr(time, "sleep", sleep)
    assert cli.main(["spore", "start", "--wait", worker.receipt]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "attempt": worker.attempt,
        "state": "ready",
        "detail": "startup reply verified",
        "session": worker.sid,
    }
    with transaction(worker.directory, initialize=False) as db:
        exchange = attempt_readiness.saved_exchange(db, worker.attempt)
    assert exchange is not None
    assert exchange.challenge == worker.challenge
    assert worker.keys == [
        f"startup-{worker.attempt}-{exchange.challenge}",
        f"start-{worker.attempt}",
    ]
    assert sleeps == 2


def test_start_reports_same_process_list_note_on_failed_receipt_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_common, "clock_state_dir", lambda _: tmp_path)
    monkeypatch.setattr(cli_common, "calling_agent", lambda: "lead")
    receipt = record_request(tmp_path, REQUEST)
    attempt = begin_attempt(tmp_path, receipt, lead="lead").id
    deadline = int(time.time()) - 1
    with transaction(tmp_path, initialize=False) as db:
        attempt_readiness.create_exchange(db, attempt, deadline)
    note_process_list_error(tmp_path, f"spore-{attempt}", subprocess.TimeoutExpired("/bin/ps", 3))

    assert cli.main(["spore", "start", receipt]) == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply == {
        "attempt": attempt,
        "state": "failed",
        "detail": "no verified join by deadline. could not read the process list: "
        "timed out after 3 seconds",
        "session": None,
    }
    assert cli.main(["spore", "start", receipt]) == 1
    assert json.loads(capsys.readouterr().out) == reply
    with transaction(tmp_path, initialize=False, read_only=True) as db:
        exchange = attempt_readiness.saved_exchange(db, attempt)
    assert exchange is not None
    assert exchange.failure == "no verified join by deadline"


def test_wait_interrupt_resume_keeps_exchange_and_deadline(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_waiting_worker(worker, monkeypatch)
    monkeypatch.setattr(cli_common, "calling_agent", lambda: "lead")
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)
    worker.confirmation = "sent"

    def interrupt(_: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", interrupt)
    args = ["spore", "start", "--wait", worker.receipt]
    assert cli.main(args) == 130
    output = capsys.readouterr()
    assert output.out == "" and "same receipt" in output.err
    with transaction(worker.directory, initialize=False) as db:
        before = attempt_readiness.saved_exchange(db, worker.attempt)
    assert before is not None and before.challenge == worker.challenge
    assert worker.answer().state == "waiting"
    worker.confirmation = "confirmed"
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["attempt"] == worker.attempt
    with transaction(worker.directory, initialize=False) as db:
        after = attempt_readiness.saved_exchange(db, worker.attempt)
    assert after is not None
    assert (after.deadline, after.challenge) == (before.deadline, before.challenge)
    assert worker.keys == [
        f"startup-{worker.attempt}-{before.challenge}",
        f"startup-{worker.attempt}-{before.challenge}",
        f"start-{worker.attempt}",
    ]


def test_wait_respects_saved_deadline_on_resume(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_waiting_worker(worker, monkeypatch)
    monkeypatch.setattr(cli_common, "calling_agent", lambda: "lead")
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)
    worker.people.clear()
    assert cli.main(["spore", "start", worker.receipt]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "waiting"
    with transaction(worker.directory, initialize=False) as db:
        exchange = attempt_readiness.saved_exchange(db, worker.attempt)
    assert exchange is not None
    now = [exchange.deadline - 1]
    monkeypatch.setattr(time, "time", lambda: now[0])

    def expire(_: float) -> None:
        assert now[0] == exchange.deadline - 1
        now[0] = exchange.deadline

    monkeypatch.setattr(time, "sleep", expire)
    assert cli.main(["spore", "start", "--wait", worker.receipt]) == 1
    assert json.loads(capsys.readouterr().out)["detail"] == "no verified join by deadline"


def test_wait_rechecks_ownership_after_each_observation(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_waiting_worker(worker, monkeypatch)
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)
    worker.people.clear()
    callers = iter(["lead", "other"])
    monkeypatch.setattr(cli_common, "calling_agent", lambda: next(callers))
    sleeps = iter([None])
    monkeypatch.setattr(time, "sleep", lambda _: next(sleeps))
    assert cli.main(["spore", "start", "--wait", worker.receipt]) == 1
    output = capsys.readouterr()
    assert output.out == "" and "only the dispatching lead" in output.err


@pytest.mark.parametrize("interrupted", [False, True])
def test_wait_launches_once_and_recovers_identity(  # noqa: PLR0915
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    interrupted: bool,
) -> None:
    directory = tmp_path / "state"
    receipt = record_request(directory, Request("project", "work", "lead", "profile", "Fixture"))
    role = tmp_path / "worker.md"
    role.write_text("fixture")
    launcher = attempt_start.FleetLauncher(
        {"profile": Engine("pi", "fixture/model", "low")},
        role,
        tmp_path,
        lambda _: pytest.fail("unexpected real launch"),
    )
    monkeypatch.setattr(cli_common, "clock_state_dir", lambda _: directory)
    monkeypatch.setattr(cli_common, "calling_agent", lambda: "lead")
    monkeypatch.setattr(spore_start, "launcher_for", lambda *_: launcher)
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "fixture"),
    )
    workers: list[Worker] = []

    def launch(_directory: Path, attempt: str, *_args: object) -> dict[Kind, Generation]:
        worker = Worker(directory, "pi", monkeypatch, existing=(receipt, attempt))
        worker.people.clear()
        workers.append(worker)
        return {}

    monkeypatch.setattr(attempt_start, "launch_roots", launch)
    monkeypatch.setattr(attempt_readiness, "session_command", lambda args: workers[0].call(args))  # noqa: PLW0108
    sleeps = 0

    def sleep(_: float) -> None:
        nonlocal sleeps
        sleeps += 1
        worker = workers[0]
        if sleeps == 1:
            worker.people.append({"kind": "agent", "handle": "worker", "route": worker.sid})
        elif sleeps == 2:
            if interrupted:
                raise KeyboardInterrupt
            assert worker.answer().state == "ready"
        else:
            pytest.fail("unexpected extra poll")

    monkeypatch.setattr(time, "sleep", sleep)
    args = ["spore", "start", "--wait", receipt]
    status = cli.main(args)
    if interrupted:
        assert status == 130
        assert capsys.readouterr().out == ""
        worker = workers[0]
        with transaction(directory, initialize=False) as db:
            before = attempt_readiness.saved_exchange(db, worker.attempt)
        assert before is not None
        assert worker.answer().state == "ready"
        assert cli.main(args) == 0
        with transaction(directory, initialize=False) as db:
            after = attempt_readiness.saved_exchange(db, worker.attempt)
        assert after is not None
        assert (after.deadline, after.challenge) == (before.deadline, before.challenge)
    else:
        assert status == 0
    result = json.loads(capsys.readouterr().out)
    worker = workers[0]
    assert result["state"] == "ready" and result["attempt"] == worker.attempt
    with transaction(directory, initialize=False) as db:
        exchange = attempt_readiness.saved_exchange(db, worker.attempt)
    assert exchange is not None and exchange.challenge == worker.challenge
    assert worker.keys == [
        f"startup-{worker.attempt}-{exchange.challenge}",
        f"start-{worker.attempt}",
    ]
    assert len(workers) == 1


@pytest.mark.parametrize(("decision", "exit_code"), [("paused", 0), ("unavailable", 1)])
def test_wait_returns_policy_hold_without_polling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    decision: Literal["paused", "unavailable"],
    exit_code: int,
) -> None:
    directory = tmp_path / "state"
    receipt = record_request(directory, REQUEST)
    monkeypatch.setattr(cli_common, "clock_state_dir", lambda _: directory)
    monkeypatch.setattr(cli_common, "calling_agent", lambda: "lead")
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision(decision, "fixture hold"),
    )
    monkeypatch.setattr(time, "sleep", lambda _: pytest.fail("poll after hold"))
    assert cli.main(["spore", "start", "--wait", receipt]) == exit_code
    assert json.loads(capsys.readouterr().out)["state"] == decision


def test_start_without_wait_past_deadline_and_unreadable_report_keeps_waiting(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_waiting_worker(worker, monkeypatch)
    monkeypatch.setattr(cli_common, "calling_agent", lambda: "lead")
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    capsys.readouterr()
    with transaction(worker.directory, initialize=False) as db:
        exchange = attempt_readiness.saved_exchange(db, worker.attempt)
    assert exchange is not None
    monkeypatch.setattr(time, "time", lambda: exchange.deadline + 10)

    def troubled(args: tuple[str, ...]) -> dict[str, object]:
        data = worker.call(args)
        if args == ("hooklinesinker", "sessions", "--json"):
            return {**data, "problems": [{"message": "other session problem"}]}
        return data

    monkeypatch.setattr(attempt_readiness, "session_command", troubled)
    assert cli.main(["spore", "start", worker.receipt]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "hooklinesinker sessions" in output.err
    assert "same receipt" in output.err
    with transaction(worker.directory, initialize=False, read_only=True) as db:
        after = attempt_readiness.saved_exchange(db, worker.attempt)
    assert after is not None and after.failure is None and after.result().state == "waiting"


def test_wait_recovers_after_deadline_when_unreadable_report_clears(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_waiting_worker(worker, monkeypatch)
    monkeypatch.setattr(cli_common, "calling_agent", lambda: "lead")
    people = list(worker.people)
    worker.people.clear()
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    capsys.readouterr()
    worker.people.extend(people)
    with transaction(worker.directory, initialize=False) as db:
        exchange = attempt_readiness.saved_exchange(db, worker.attempt)
    assert exchange is not None

    now = [exchange.deadline - 1]
    monkeypatch.setattr(time, "time", lambda: now[0])
    healthy = False

    def call(args: tuple[str, ...]) -> dict[str, object]:
        data = worker.call(args)
        if not healthy and args == ("hooklinesinker", "sessions", "--json"):
            return {**data, "problems": [{"message": "other session problem"}]}
        return data

    monkeypatch.setattr(attempt_readiness, "session_command", call)
    sleeps = 0

    def sleep(_: float) -> None:
        nonlocal sleeps, healthy
        sleeps += 1
        if sleeps == 1:
            now[0] = exchange.deadline + 5
        elif sleeps == 2:
            healthy = True
        elif sleeps == 3:
            monkeypatch.setattr(attempt_readiness, "session_command", worker.call)
            assert worker.answer().state == "ready"
        else:
            pytest.fail("unexpected extra poll")

    monkeypatch.setattr(time, "sleep", sleep)
    assert cli.main(["spore", "start", "--wait", worker.receipt]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "ready" and result["session"] == worker.sid


def test_wait_fails_after_deadline_when_unreadable_report_clears_without_join(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_waiting_worker(worker, monkeypatch)
    monkeypatch.setattr(cli_common, "calling_agent", lambda: "lead")
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)
    worker.people.clear()
    assert cli.main(["spore", "start", worker.receipt]) == 0
    capsys.readouterr()
    with transaction(worker.directory, initialize=False) as db:
        exchange = attempt_readiness.saved_exchange(db, worker.attempt)
    assert exchange is not None

    now = [exchange.deadline + 5]
    monkeypatch.setattr(time, "time", lambda: now[0])
    healthy = False

    def call(args: tuple[str, ...]) -> dict[str, object]:
        data = worker.call(args)
        if not healthy and args == ("callboard", "who", "--json"):
            return {**data, "warnings": ["transient warning"]}
        return data

    monkeypatch.setattr(attempt_readiness, "session_command", call)

    def sleep(_: float) -> None:
        nonlocal healthy
        healthy = True

    monkeypatch.setattr(time, "sleep", sleep)
    assert cli.main(["spore", "start", "--wait", worker.receipt]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "attempt": worker.attempt,
        "state": "failed",
        "detail": "no verified join by deadline",
        "session": None,
    }


def test_wait_ends_when_reports_never_become_readable(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_waiting_worker(worker, monkeypatch)
    monkeypatch.setattr(cli_common, "calling_agent", lambda: "lead")
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    capsys.readouterr()
    with transaction(worker.directory, initialize=False) as db:
        exchange = attempt_readiness.saved_exchange(db, worker.attempt)
    assert exchange is not None

    now = [exchange.deadline]
    monkeypatch.setattr(time, "time", lambda: now[0])

    def timed_out(args: tuple[str, ...]) -> dict[str, object]:
        if args == ("hooklinesinker", "sessions", "--json"):
            raise subprocess.TimeoutExpired(args, 12)
        return worker.call(args)

    monkeypatch.setattr(attempt_readiness, "session_command", timed_out)

    def advance(_: float) -> None:
        now[0] += cli_common.UNREADABLE_GRACE

    monkeypatch.setattr(time, "sleep", advance)
    exit_code = cli.main(["spore", "start", "--wait", worker.receipt])
    assert exit_code == cli_common.UNREADABLE
    assert exit_code not in (0, 1)
    output = capsys.readouterr()
    assert output.out == ""
    assert "hooklinesinker" in output.err
    assert "same receipt" in output.err
    with transaction(worker.directory, initialize=False, read_only=True) as db:
        after = attempt_readiness.saved_exchange(db, worker.attempt)
    assert after is not None and after.failure is None and after.result().state == "waiting"


def test_wait_resume_after_saved_deadline_uses_short_grace_not_new_five_minutes(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_waiting_worker(worker, monkeypatch)
    monkeypatch.setattr(cli_common, "calling_agent", lambda: "lead")
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    capsys.readouterr()
    with transaction(worker.directory, initialize=False) as db:
        exchange = attempt_readiness.saved_exchange(db, worker.attempt)
    assert exchange is not None

    now = [exchange.deadline + 10]
    monkeypatch.setattr(time, "time", lambda: now[0])

    def troubled(args: tuple[str, ...]) -> dict[str, object]:
        data = worker.call(args)
        if args == ("hooklinesinker", "sessions", "--json"):
            return {**data, "problems": [{"message": "other session problem"}]}
        return data

    monkeypatch.setattr(attempt_readiness, "session_command", troubled)
    sleeps = 0

    def advance(_: float) -> None:
        nonlocal sleeps
        sleeps += 1
        assert sleeps == 1
        now[0] += cli_common.UNREADABLE_GRACE

    monkeypatch.setattr(time, "sleep", advance)
    assert cli.main(["spore", "start", "--wait", worker.receipt]) == cli_common.UNREADABLE
    assert sleeps == 1
    assert "same receipt" in capsys.readouterr().err


def opencode_config(root: Path, table: str) -> Path:
    config = root / "slimemold"
    (config / "agents/spores").mkdir(parents=True)
    (config / "config.toml").write_text(
        'agents_dir="agents"\nprompt_dir="prompts"\nlauncher_file="launcher.toml"\n'
        'wrapper_dir="../bin"\nbellhop_config="../bellhop/config.toml"\ndefault_cwd=".."\n[homes]\n'
    )
    for role in ("agents/AGENTS.md", "agents/spores/AGENTS.md"):
        (config / role).write_text("Worker role.\n")
    (config / "agents/spores/profiles.toml").write_text(
        '[normal]\nharness="opencode"\nmodel="example/model"\neffort="low"\n'
    )
    launcher = config / "launcher.toml"
    launcher.write_text(table)
    launcher.chmod(0o600)
    return launcher


@pytest.mark.parametrize(
    "model,effort", [("bare", "low"), ("example/model#x", "low"), ("a/b", "a b"), ("a/b", "-high")]
)
def test_invalid_opencode_profile(model: str, effort: str) -> None:
    with pytest.raises(ValueError, match=r"model|effort"):
        spore_start.parse_profile(
            {"normal": {"harness": "opencode", "model": model, "effort": effort}}, "normal"
        )


def test_opencode_level_only_usable_for_dispatch(tmp_path: Path) -> None:
    root = opencode_config(tmp_path, "").parent / "agents"
    (root / "spores/levels.toml").write_text('[mid]\nexample="normal"\n')
    assert spore_levels.usable_for_level(root, "mid") == {"example": "normal"}
    with pytest.raises(ValueError, match="no usable profile"):
        spore_levels.usable_for_level(root, "mid", EXCLUDED_HARNESSES)


@pytest.mark.parametrize("configured", [True, False], ids=["configured", "missing home"])
def test_sync_checks_open_code_levels(tmp_path: Path, configured: bool) -> None:
    table = f'[opencode]\nhome="{tmp_path}"\n' if configured else ""
    launcher = opencode_config(tmp_path, table)
    (launcher.parent / "agents/spores/levels.toml").write_text('[mid]\nexample="normal"\n')
    settings = load_settings(launcher.with_name("config.toml"), account_home=tmp_path)
    if configured:
        spore_levels.validate(settings, tmp_path)
    else:
        with pytest.raises(ValueError, match=r"\[opencode\].home"):
            spore_levels.validate(settings, tmp_path)


@pytest.mark.parametrize("table", ["", "[opencode]", '[opencode]\nhome="missing"'])
def test_dispatch_requires_opencode_home(tmp_path: Path, table: str) -> None:
    opencode_config(tmp_path, table)
    with pytest.raises(ValueError, match="opencode"):
        launcher_for(tmp_path, {"XDG_CONFIG_HOME": str(tmp_path)}, REQUEST, "a" * 32)


def test_opencode_uses_managed_private_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher = opencode_config(tmp_path, f'[opencode]\nhome="{tmp_path}"\n')
    install_wrapper(tmp_path, monkeypatch)
    attempt = "a" * 32
    directory = tmp_path / "slimemold/clock"
    child = Mock(pid=345)
    opened = Mock(return_value=OwnedTerminal(child, (10, 20), b"$0", b"%0", 678))
    recorded = Mock()
    monkeypatch.setattr(OpenCodeSpawner, "open_terminal", opened)
    monkeypatch.setattr(attempt_opencode, "record_terminal", recorded)
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        env = {
            "XDG_CONFIG_HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path),
            "BELLHOP_RUNTIME_DIR": runtime,
            "PATH": str(tmp_path / "bin"),
        }
        selected = launcher_for(directory, env, REQUEST, attempt)
        assert selected.opencode_cwd == tmp_path.resolve()
        args = (
            "example/model",
            "low",
            str(selected.role),
            "--session",
            f"ses_{attempt}",
            "--cwd",
            str(tmp_path.resolve()),
            "--",
            "Wait for startup",
        )
        assert selected.spawn(("fleet-opencode", *args)) is child
        opened.assert_called_once_with(
            (
                sys.executable,
                "-I",
                "-m",
                "slimemold.launch",
                "--config",
                str(launcher),
                "opencode",
                *args,
            ),
            Path(runtime) / f"opencode-{attempt}.tmux",
            f"spore-{attempt}",
        )
        recorded.assert_called_once_with(
            directory,
            attempt,
            tmp_path.resolve(),
            345,
            678,
            witness=attempt_opencode.TerminalRecord(
                Path(runtime) / f"opencode-{attempt}.tmux",
                (10, 20),
                b"$0",
                b"%0",
                f"spore-{attempt}",
            ),
        )


def test_opencode_role_includes_working_directory_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opencode_config(tmp_path, f'[opencode]\nhome="{tmp_path}"\n')
    install_wrapper(tmp_path, monkeypatch)
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        env = {
            "XDG_CONFIG_HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path),
            "BELLHOP_RUNTIME_DIR": runtime,
            "PATH": str(tmp_path / "bin"),
        }
        selected = launcher_for(tmp_path / "slimemold/clock", env, REQUEST, "a" * 32)
        role_text = selected.role.read_text()
        assert "# OpenCode working directory" in role_text
        assert str(tmp_path.resolve()) in role_text
        assert "session_move" in role_text
        assert "git -C" in role_text
        assert "slimemold spore claim" in role_text
        assert "slimemold spore finish" in role_text
        assert "shutdown checks" in role_text


def test_opencode_role_preserves_existing_worker_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opencode_config(tmp_path, f'[opencode]\nhome="{tmp_path}"\n')
    install_wrapper(tmp_path, monkeypatch)
    checkout = tmp_path / "clone"
    checkout.mkdir()
    worker = Mock(
        checkout=Mock(path=checkout),
        notes=("Existing sandbox note.",),
    )
    worker.launcher.return_value = (sys.executable, "-m", "slimemold.launch")
    monkeypatch.setattr(spore_sandbox, "prepare_worker", lambda *_a, **_kw: worker)
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        env = {
            "XDG_CONFIG_HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path),
            "BELLHOP_RUNTIME_DIR": runtime,
            "PATH": str(tmp_path / "bin"),
        }
        selected = launcher_for(tmp_path / "slimemold/clock", env, REQUEST, "a" * 32)
        role_text = selected.role.read_text()
        assert "Existing sandbox note." in role_text
        assert "# OpenCode working directory" in role_text
        assert str(checkout.resolve()) in role_text
        assert "session_move" in role_text


def test_non_opencode_role_omits_opencode_working_directory_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opencode_config(tmp_path, "")
    profiles = tmp_path / "slimemold/agents/spores/profiles.toml"
    profiles.write_text('[normal]\nharness = "codex"\nmodel = "gpt-5"\neffort = "low"\n')
    config = tmp_path / "slimemold/config.toml"
    config.write_text(config.read_text() + f'codex = "{tmp_path}"\n')
    install_wrapper(tmp_path, monkeypatch)
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        env = {
            "XDG_CONFIG_HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path),
            "BELLHOP_RUNTIME_DIR": runtime,
            "PATH": str(tmp_path / "bin"),
        }
        selected = launcher_for(tmp_path / "slimemold/clock", env, REQUEST, "a" * 32)
        role_text = selected.role.read_text()
        assert "# OpenCode working directory" not in role_text
        assert "session_move" not in role_text


def test_startup_has_exited_retries_slow_ps_and_recover_reports_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt = "a" * 32
    checkout = tmp_path / f"spore-{attempt}"
    checkout.mkdir()
    ps_calls = [0]

    def slow_ps_once(*, timeout: float = 3) -> dict[int, self_exit.Process]:
        ps_calls[0] += 1
        if ps_calls[0] == 1:
            raise subprocess.TimeoutExpired(["/bin/ps"], timeout)
        return {}

    monkeypatch.setattr(attempt_start, "processes", slow_ps_once)
    monkeypatch.setattr(attempt_start, "failed_generations", lambda _d, _a: set())
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(["/usr/sbin/lsof"], 0, b"n/\n", b""),
    )
    assert attempt_start.startup_has_exited(tmp_path, attempt, checkout) is True
    assert ps_calls[0] == 2

    status = Readiness("failed", "the sandbox command must exec the harness in place", None)
    monkeypatch.setattr(
        spore_checkout,
        "cleanup",
        lambda _d, _a, _e, **_kw: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(["/usr/sbin/lsof"], 2)
        ),
    )
    timed_out = attempt_start.recover_failed_checkout(tmp_path, attempt, status)
    assert timed_out.detail == (
        "the sandbox command must exec the harness in place. "
        "could not check or remove checkout: lsof timed out after 2 seconds"
    )

    monkeypatch.setattr(
        spore_checkout,
        "cleanup",
        lambda _d, _a, _e, **_kw: (_ for _ in ()).throw(
            subprocess.CalledProcessError(1, ["/usr/sbin/lsof"])
        ),
    )
    exited = attempt_start.recover_failed_checkout(tmp_path, attempt, status)
    assert exited.detail == (
        "the sandbox command must exec the harness in place. "
        "could not check or remove checkout: lsof exited with status 1"
    )
