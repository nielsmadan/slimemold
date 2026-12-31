import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from slimemold.cli import main
from slimemold.commands import common as _common
from slimemold.commands import start as cmd
from slimemold.config import recipient_list, service_policy
from slimemold.config import sync as sync_mod
from slimemold.config.sync import Settings as SyncSettings
from slimemold.fleet_cycle import restart_record
from slimemold.providers import (
    pace,
    pace_config,
    pace_notices,
    provider_out,
    provider_record,
    provider_started,
)
from slimemold.runtime import start_record
from slimemold.runtime.files import replace_file as real_replace_file
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.runtime.start_record import StartBusyError, StartRecord, StartSource, format_utc
from slimemold.scheduler.clock_io import Snapshot
from slimemold.sessions.permanent_start import (
    Budget,
    Deps,
    PolicyHold,
    PolicyInput,
    StartReply,
    StartTarget,
    TransientOpenError,
    fulfill_requested,
    socket_name,
    start_permanent,
)
from slimemold.sessions.private_terminal import PrivateTerminalSpawner, TerminalCleanupError
from slimemold.spores import origin_terminal


def _proc(pid: int, started_at: int) -> Process:
    return Process(parent=1, start=datetime.fromtimestamp(started_at, UTC), executable="/bin/sh")


def _write_config_tree(tmp_path: Path) -> tuple[Path, _common.ClockPaths]:
    cfg_home = tmp_path / "config"
    sm_dir = cfg_home / "slimemold"
    bh_dir = cfg_home / "bellhop"
    agents_dir = sm_dir / "agents"
    prompts_dir = sm_dir / "prompts"
    claude_home = tmp_path / "claude"
    runtime_dir = tmp_path / "run"
    state_dir = tmp_path / "state" / "slimemold" / "clock"
    workdir = tmp_path / "work"
    for path in (agents_dir, prompts_dir, bh_dir, claude_home, runtime_dir, state_dir, workdir):
        path.mkdir(parents=True, exist_ok=True)
    program = tmp_path / "bin" / "slimemold"
    program.parent.mkdir(parents=True, exist_ok=True)
    program.write_text("#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o755)
    launcher = sm_dir / "launcher.toml"
    launcher.write_text('pass = ["FLEET_ALLOWED"]\n', encoding="utf-8")
    launcher.chmod(0o600)
    bh_cfg = bh_dir / "config.toml"
    bh_cfg.write_text(
        "\n".join(
            [
                f'runtime_dir = "{runtime_dir}"',
                "# BEGIN slimemold managed agents",
                "[agents.demo]",
                'harness = "claude"',
                f'cwd = "{workdir}"',
                (
                    f'command = ["{program}", "launch", "--config", "{launcher}", '
                    f'"claude", "model-a", "low", "{prompts_dir / "demo.md"}"]'
                ),
                (
                    f'wake_command = ["{program}", "start", "--config", '
                    f'"{sm_dir / "config.toml"}", "--wake", "demo"]'
                ),
                f'env = {{ CLAUDE_CONFIG_DIR = "{claude_home}" }}',
                "# END slimemold managed agents",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (prompts_dir / "demo.md").write_text("# demo\n", encoding="utf-8")
    demo_dir = agents_dir / "demo"
    demo_dir.mkdir(parents=True, exist_ok=True)
    (demo_dir / "agent.toml").write_text(
        f'harness = "claude"\nmodel = "model-a"\neffort = "low"\ncwd = "{workdir}"\n',
        encoding="utf-8",
    )
    sm_cfg = sm_dir / "config.toml"
    sm_cfg.write_text(
        "\n".join(
            [
                f'bellhop_config = "{bh_cfg}"',
                f'agents_dir = "{agents_dir}"',
                f'prompt_dir = "{prompts_dir}"',
                f'default_cwd = "{workdir}"',
                f'launcher_file = "{launcher}"',
                f'program = "{tmp_path / "bin/slimemold"}"',
                "",
                "[homes]",
                f'claude = "{claude_home}"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    paths = _common.ClockPaths(
        home=tmp_path,
        config_home=cfg_home,
        state_dir=state_dir,
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "XDG_CONFIG_HOME": str(cfg_home),
            "XDG_STATE_HOME": str(tmp_path / "state"),
        },
    )
    return sm_cfg, paths


def _target_for(tmp_path: Path, paths: _common.ClockPaths) -> StartTarget:
    return StartTarget(
        agent="demo",
        harness="claude",
        model="model-a",
        effort="low",
        cwd=tmp_path / "work",
        prompt_path=tmp_path / "config/slimemold/prompts/demo.md",
        launch_prefix=("/opt/bin/slimemold", "launch", "claude"),
        runtime_dir=tmp_path / "run",
        state_dir=paths.state_dir,
        env={"PATH": "/usr/bin:/bin"},
    )


def _sync_settings(tmp_path: Path, cfg_path: Path) -> SyncSettings:
    sm_dir = cfg_path.parent
    return SyncSettings(
        bellhop_config=tmp_path / "config/bellhop/config.toml",
        agents_dir=sm_dir / "agents",
        prompt_dir=sm_dir / "prompts",
        default_cwd=tmp_path / "work",
        homes={"claude": tmp_path / "claude"},
        launcher_file=sm_dir / "launcher.toml",
        program=tmp_path / "bin/slimemold",
    )


def test_wake_cli_emits_v1_json_and_exits_zero_for_all_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path, paths = _write_config_tree(tmp_path)
    target = _target_for(tmp_path, paths)
    settings = _sync_settings(tmp_path, cfg_path)
    monkeypatch.setattr(cmd, "_resolve_paths", lambda _arg: (cfg_path, paths, False))
    monkeypatch.setattr(cmd, "_load_target", lambda *_a, **_kw: (target, settings, None, cfg_path))
    monkeypatch.setattr(cmd, "_make_deps", lambda *_a, **_kw: SimpleNamespace())

    future = int(time.time()) + 120
    cases = [
        (StartReply("started", attempt_id="att-1", deadline=future), "started"),
        (StartReply("already_running", session_id="s-1"), "already_running"),
        (
            StartReply("deferred", retry_at=future, reason="paused", message="paused"),
            "deferred",
        ),
        (StartReply("failed", reason="spawn_failed", message="boom"), "failed"),
    ]
    for reply, expected in cases:
        monkeypatch.setattr(cmd, "start_permanent", lambda *_a, _r=reply, **_kw: _r)
        req = json.dumps(
            {
                "schema_version": 1,
                "agent": "demo",
                "request_id": "wk_1",
                "deadline": "2026-12-31T18:00:30Z",
            }
        )
        monkeypatch.setattr(sys, "stdin", io.StringIO(req + "\n"))
        code = main(["start", "demo", "--config", str(cfg_path), "--wake"])
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["outcome"] == expected
        assert payload["request_id"] == "wk_1"


def test_wake_cli_rejects_bad_stdin_and_preserves_request_id(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = json.dumps(
        {
            "schema_version": 1,
            "agent": "other",
            "request_id": "wk_bad",
            "deadline": "2026-12-31T18:00:30Z",
        }
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(bad + "\n"))
    assert main(["start", "demo", "--wake"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["outcome"] == "failed"
    assert payload["reason"] == "invalid_request"
    assert payload["request_id"] == "wk_bad"


def test_direct_cli_exit_codes_and_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path, paths = _write_config_tree(tmp_path)
    target = _target_for(tmp_path, paths)
    settings = _sync_settings(tmp_path, cfg_path)
    monkeypatch.setattr(cmd, "_resolve_paths", lambda _arg: (cfg_path, paths, False))
    monkeypatch.setattr(cmd, "_load_target", lambda *_a, **_kw: (target, settings, None, cfg_path))
    monkeypatch.setattr(cmd, "_make_deps", lambda *_a, **_kw: SimpleNamespace())

    future = int(time.time()) + 120
    for reply, expected_code in (
        (StartReply("started", attempt_id="att-1", deadline=future), 0),
        (StartReply("already_running", session_id="s-1"), 0),
        (StartReply("deferred", retry_at=future, reason="paused", message="paused"), 75),
        (StartReply("failed", reason="boom", message="nope"), 1),
    ):
        monkeypatch.setattr(cmd, "start_permanent", lambda *_a, _r=reply, **_kw: _r)
        assert main(["start", "demo", "--config", str(cfg_path), "--json"]) == expected_code
        assert json.loads(capsys.readouterr().out)["outcome"] == reply.outcome

    # Missing finish PIDs and finish delegation.
    assert main(["start", "demo", "--config", str(cfg_path), "--finish", "att-1"]) == 1
    assert "invalid_request" in capsys.readouterr().err
    monkeypatch.setattr(
        cmd, "finish_attempt", lambda *_a: StartReply("already_running", session_id="s-done")
    )
    assert (
        main(
            [
                "start",
                "demo",
                "--config",
                str(cfg_path),
                "--finish",
                "att-1",
                "--pane-pid",
                "10",
                "--server-pid",
                "9",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["session_id"] == "s-done"

    def raise_unknown(*_a: object, **_kw: object) -> None:
        raise LookupError("unknown agent: ghost")

    monkeypatch.setattr(cmd, "_load_target", raise_unknown)
    assert main(["start", "ghost", "--config", str(cfg_path), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "unknown_agent"

    def raise_cfg(*_a: object, **_kw: object) -> None:
        raise ValueError("bad config")

    monkeypatch.setattr(cmd, "_load_target", raise_cfg)
    assert main(["start", "demo", "--config", str(cfg_path), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "invalid_config"


def test_load_target_isolates_caller_env_and_rejects_mismatched_bellhop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path, paths = _write_config_tree(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/attacker/claude")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("TMUX", "/evil,1,0")
    monkeypatch.setenv("TMUX_PANE", "%7")
    monkeypatch.setenv("MY_SECRET", "hidden")
    monkeypatch.setenv("FLEET_ALLOWED", "allowed-value")
    monkeypatch.setattr(cmd, "_tick_interval", lambda _home: 180)
    monkeypatch.setattr(cmd, "configured_runtime_path", lambda *_a: tmp_path / "run")

    monkeypatch.setenv("XDG_CONFIG_HOME", "/attacker/config")
    resolved_path, resolved_paths, is_service = cmd._resolve_paths(cfg_path)
    assert not is_service and resolved_path == cfg_path.absolute()
    assert resolved_paths.env["XDG_CONFIG_HOME"] == str(paths.config_home)
    loaded = cmd._load_target("demo", cfg_path, resolved_paths, is_service=False)
    assert not isinstance(loaded, StartReply)
    target, _settings, agent, resolved_cfg = loaded
    assert resolved_cfg == cfg_path
    assert agent.name == "demo"
    assert target.env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "claude")
    assert target.env["BELLHOP_RUNTIME_DIR"] == str(tmp_path / "run")
    assert target.env["XDG_CONFIG_HOME"] == str(paths.config_home)
    assert target.passed_env == {"FLEET_ALLOWED": "allowed-value"}
    assert "FLEET_ALLOWED" not in target.env
    assert target.tick_interval_secs == 180
    for forbidden in ("TERM", "TMUX", "TMUX_PANE", "MY_SECRET"):
        assert forbidden not in target.env

    other_paths = _common.ClockPaths(
        home=tmp_path,
        config_home=tmp_path / "other-config",
        state_dir=paths.state_dir,
        env=paths.env,
    )
    with pytest.raises(ValueError, match="bellhop_config does not match"):
        cmd._load_target("demo", cfg_path, other_paths, is_service=False)


def test_provider_hold_and_pacing_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_dir = tmp_path / "config/slimemold"
    state_dir = tmp_path / "state"
    cfg_dir.mkdir(parents=True)
    state_dir.mkdir(parents=True)
    now = 1_700_000_000

    assert cmd._provider_hold(cfg_dir, "demo", now) is None

    provider_record.save(
        cfg_dir,
        provider_record.Record(
            out={"anthropic": provider_record.Outage(until=now + 3600, since=now - 10, by="op")},
            waiting={"demo": ["anthropic"]},
        ),
    )
    hold = cmd._provider_hold(cfg_dir, "demo", now)
    assert hold is not None and hold.reason == "provider_out" and hold.retry_at == now + 3600

    back_hold = cmd._provider_hold(cfg_dir, "demo", now + 3601)
    assert back_hold is not None and back_hold.reason == "provider_back_pending_sync"

    (cfg_dir / provider_record.NAME).write_text("{broken", encoding="utf-8")
    bad = cmd._provider_hold(cfg_dir, "demo", now)
    assert bad is not None and bad.reason == "provider_record_unreadable" and bad.permanent is True

    pacing = SimpleNamespace(
        notices=SimpleNamespace(skip_at_stop=frozenset({"demo"}), exempt=frozenset())
    )
    monkeypatch.setattr(pace_config, "load_settings", lambda _p: pacing)
    monkeypatch.setattr(provider_started, "load", lambda _p: {"demo": ((now - 60, "anthropic"),)})
    monkeypatch.setattr(
        pace,
        "standings",
        lambda *_a: {
            "anthropic": pace.Standing(
                "anthropic", "stop", True, 100.0, 0.0, now + 1800, now, None, None
            )
        },
    )
    monkeypatch.setattr(pace_notices, "current", lambda *_a: True)
    paced = cmd._pacing_hold(cfg_dir, state_dir, "demo", now)
    assert paced is not None and paced.reason == "usage_limit" and paced.retry_at == now + 1800


def test_check_policy_enforces_rules_and_never_checks_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path, paths = _write_config_tree(tmp_path)
    settings = _sync_settings(tmp_path, cfg_path)
    scope = cmd._PolicyScope(cfg_path, paths, settings)
    target = _target_for(tmp_path, paths)
    now = 1_700_000_000
    budget = Budget(100.0, now + 30.0, lambda: 70.0, lambda: float(now))
    view = Snapshot(None, frozenset())

    def check(
        source: StartSource, for_slot: str | None = None, *, require_recipient: bool = False
    ) -> object:
        return cmd._check_policy(
            scope,
            PolicyInput(target, source, for_slot, view, now, budget, require_recipient),
        )

    # Guard: Callboard away must not be queried by slimemold start.
    monkeypatch.setattr(cmd, "unfinished_restart", lambda *_a: False)
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("paused", "op pause"),
    )
    assert check("manual").reason == "paused"  # type: ignore[attr-defined]

    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("unavailable", "no policy"),
    )
    assert check("manual").reason == "policy_unavailable"  # type: ignore[attr-defined]

    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "ok"),
    )
    monkeypatch.setattr(
        service_policy, "installed_policy", lambda: service_policy.ClockPolicy(frozenset())
    )
    monkeypatch.setattr(recipient_list, "permitted", lambda *_a: frozenset())
    denied = check("clock")
    assert (
        denied is not None and denied.reason == "not_allowed_recipient" and denied.permanent is True  # type: ignore[attr-defined]
    )
    assert check("manual") is None

    monkeypatch.setattr(recipient_list, "permitted", lambda *_a: frozenset({"demo"}))
    monkeypatch.setattr(restart_record, "under_way", lambda *_a: True)
    assert check("wake").reason == "restart_pending"  # type: ignore[attr-defined]
    assert check("restart") is None
    monkeypatch.setattr(restart_record, "under_way", lambda *_a: False)

    monkeypatch.setattr(cmd, "unfinished_restart", lambda *_a: True)
    assert check("manual").reason == "restart_window"  # type: ignore[attr-defined]
    assert check("manual", for_slot="slot-1") is None

    # F: usage_limit holds clock starts, never wake messages.
    monkeypatch.setattr(cmd, "unfinished_restart", lambda *_a: False)
    monkeypatch.setattr(
        cmd,
        "_pacing_hold",
        lambda *_a: PolicyHold("usage_limit", "at stop", retry_at=now + 600),
    )
    assert check("clock").reason == "usage_limit"  # type: ignore[attr-defined]
    assert check("wake") is None

    # A: require_recipient enforces clock_recipients even when source="wake".
    monkeypatch.setattr(recipient_list, "permitted", lambda *_a: frozenset())
    assert check("wake", require_recipient=True).reason == "not_allowed_recipient"  # type: ignore[attr-defined]


def test_run_bellhop_parses_ok_error_and_unreachable_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert cmd._run_bellhop({}, ("agents",), 0.0).error_code == "timeout"

    def ok_run(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            ["bellhop"], 0, json.dumps({"status": "ok", "agents": []}), ""
        )

    monkeypatch.setattr(subprocess, "run", ok_run)
    assert cmd._run_bellhop({}, ("agents",), 5.0).ok is True

    def err_run(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        body = json.dumps(
            {"status": "error", "error": {"code": "start_in_progress", "message": "busy"}}
        )
        return subprocess.CompletedProcess(["bellhop"], 1, body, "")

    monkeypatch.setattr(subprocess, "run", err_run)
    err = cmd._run_bellhop({}, ("start", "announce"), 5.0)
    assert not err.ok and not err.unreachable and err.error_code == "start_in_progress"

    def missing_run(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("bellhop")

    monkeypatch.setattr(subprocess, "run", missing_run)
    miss = cmd._run_bellhop({}, ("agents",), 5.0)
    assert miss.unreachable and miss.error_code == "missing_tool"

    def bad_json(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["bellhop"], 0, "not-json", "")

    monkeypatch.setattr(subprocess, "run", bad_json)
    assert cmd._run_bellhop({}, ("agents",), 5.0).unreachable is True

    def non_obj(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["bellhop"], 0, "[]", "")

    monkeypatch.setattr(subprocess, "run", non_obj)
    assert cmd._run_bellhop({}, ("agents",), 5.0).unreachable is True

    def bare_fail(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["bellhop"], 2, json.dumps({"status": "error"}), "")

    monkeypatch.setattr(subprocess, "run", bare_fail)
    assert cmd._run_bellhop({}, ("agents",), 5.0).unreachable is True


def test_open_terminal_and_spawn_finisher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path, paths = _write_config_tree(tmp_path)
    target = _target_for(tmp_path, paths)
    settings = _sync_settings(tmp_path, cfg_path)
    seen: list[tuple[tuple[str, ...], str]] = []

    class FakeRoot:
        pid = 200

        def wait(self) -> int:
            return 0

    class FakeSpawner:
        def __init__(
            self, _state: Path, _cwd: Path, _env: object, harness: str, **_kw: object
        ) -> None:
            self._harness = harness
            self.passed = _kw.get("passed")

        def open_terminal(
            self,
            argv: tuple[str, ...],
            sock: Path,
            _agent: str,
            _deadline: float,
            *,
            on_server: object = None,
            cleanup_deadline: float | None = None,
        ) -> object:
            del cleanup_deadline
            seen.append((argv, self._harness))
            if callable(on_server):
                on_server(200, (1, 2))
            return SimpleNamespace(root=FakeRoot(), pane_pid=210, socket=sock, source=(1, 2))

    monkeypatch.setattr(cmd, "PrivateTerminalSpawner", FakeSpawner)
    monkeypatch.setattr(cmd, "binary", lambda name, _env: f"/opt/bin/{name}")
    monkeypatch.setattr(
        origin_terminal,
        "identity",
        lambda pid: SimpleNamespace(generation=lambda: Generation(pid, 1_700_000_000)),
    )
    record = StartRecord(
        agent="demo",
        attempt_id="att-1",
        state="opening",
        source="manual",
        harness="claude",
        created_at=1_700_000_000,
        deadline=1_700_000_120,
        updated_at=1_700_000_000,
    )
    recorded_gens: list[Generation] = []
    handle = cmd._open_terminal(
        target,
        record,
        ("/opt/bin/slimemold", "launch"),
        tmp_path / "a.tmux",
        5.0,
        recorded_gens.append,
    )
    assert handle.server_pid == 200 and handle.pane_pid == 210 and handle.stop is not None
    assert recorded_gens == [Generation(200, 1_700_000_000)]
    assert seen[-1][1] == "claude"

    codex_target = StartTarget(**{**target.__dict__, "harness": "codex"})
    cmd._open_terminal(
        codex_target,
        record,
        ("bellhop", "codex-start", "demo"),
        tmp_path / "c.tmux",
        5.0,
        recorded_gens.append,
    )
    assert seen[-1][0][0] == "/opt/bin/bellhop"

    launched: list[list[str]] = []

    def fake_popen(argv: list[str], **_kw: object) -> object:
        launched.append(argv)
        return SimpleNamespace(pid=300)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(cmd, "slimemold_program", lambda _p: Path("/opt/bin/slimemold"))
    monkeypatch.setattr(
        origin_terminal,
        "identity",
        lambda pid: SimpleNamespace(generation=lambda: Generation(pid, 1_700_000_005)),
    )
    scope = cmd._PolicyScope(cfg_path, paths, settings)
    gen = cmd._spawn_finisher(scope, target, record, handle, 5.0)
    assert gen == Generation(300, 1_700_000_005)
    assert launched[0][:4] == ["/opt/bin/slimemold", "start", "demo", "--config"]
    assert "--finish" in launched[0] and "att-1" in launched[0]

    def missing_identity(_pid: int) -> object:
        raise ProcessLookupError("exited")

    monkeypatch.setattr(origin_terminal, "identity", missing_identity)
    assert cmd._spawn_finisher(scope, target, record, handle, 5.0) is None
    with pytest.raises(TimeoutError):
        cmd._spawn_finisher(scope, target, record, handle, 0.0)


def test_open_terminal_handles_identity_failure_and_spawner_keeps_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cfg_path, paths = _write_config_tree(tmp_path)
    target = _target_for(tmp_path, paths)

    class FakeRoot:
        pid = 200

        def wait(self) -> int:
            return 0

    class FakeSpawner:
        def __init__(self, *_a: object, **_kw: object) -> None:
            pass

        def open_terminal(
            self,
            _argv: tuple[str, ...],
            _sock: Path,
            _agent: str,
            _deadline: float,
            *,
            on_server: object = None,
            cleanup_deadline: float | None = None,
        ) -> object:
            del cleanup_deadline
            if callable(on_server):
                on_server(200, (1, 2))
            return SimpleNamespace(root=FakeRoot(), pane_pid=210, source=(1, 2))

    monkeypatch.setattr(cmd, "PrivateTerminalSpawner", FakeSpawner)
    monkeypatch.setattr(
        origin_terminal, "identity", lambda _pid: (_ for _ in ()).throw(OSError("gone"))
    )
    record = StartRecord(
        agent="demo",
        attempt_id="att-1",
        state="opening",
        source="manual",
        harness="claude",
        created_at=1_700_000_000,
        deadline=1_700_000_120,
        updated_at=1_700_000_000,
    )
    with pytest.raises(TransientOpenError) as exc_info:
        cmd._open_terminal(
            target,
            record,
            ("/opt/bin/slimemold", "launch"),
            tmp_path / "a.tmux",
            5.0,
            lambda _g: None,
        )
    assert exc_info.value.reason == "process_table_unavailable" and exc_info.value.stopped is True

    monkeypatch.setattr(
        "slimemold.sessions.private_terminal.binary", lambda name, _env: f"/opt/bin/{name}"
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(["tmux"], 0, b"", b""),
    )
    spawner = PrivateTerminalSpawner(
        paths.state_dir,
        target.cwd,
        {
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "CLAUDE_CONFIG_DIR": "/c",
            "ANTIGRAVITY_HOME": "/a",
        },
        "claude",
        managed=("/opt/bin/slimemold", "launch"),
        passed={"FLEET_ALLOWED": "kept", "PATH": "/ignored", "ANTIGRAVITY_HOME": "/ignored"},
    )
    assert spawner._env["FLEET_ALLOWED"] == "kept"
    assert spawner._env["CLAUDE_CONFIG_DIR"] == "/c"
    assert spawner._env["PATH"] == "/usr/bin:/bin"


def test_cli_bellhop_view_subtracts_elapsed_time_and_wake_wait_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[float] = []
    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    def fake_run(_env: object, args: tuple[str, ...], timeout: float) -> object:
        seen.append(timeout)
        now[0] += 4.0
        return SimpleNamespace(ok=True, payload={"agents": [], "sessions": []}, error_message="")

    monkeypatch.setattr(cmd, "_run_bellhop", fake_run)
    monkeypatch.setattr(cmd, "snapshot", lambda *_a: Snapshot(None, frozenset()))
    assert isinstance(cmd._CliBellhop({}).view("demo", 10.0), Snapshot)
    assert seen == [10.0, 6.0]

    with pytest.raises(SystemExit) as exit_info:
        main(["start", "demo", "--wake", "--wait"])
    assert exit_info.value.code == 2


def test_run_start_catches_lock_and_save_errors_with_fixed_wake_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path, paths = _write_config_tree(tmp_path)
    target = _target_for(tmp_path, paths)
    settings = _sync_settings(tmp_path, cfg_path)
    monkeypatch.setattr(cmd, "_resolve_paths", lambda _arg: (cfg_path, paths, False))
    monkeypatch.setattr(cmd, "_load_target", lambda *_a, **_kw: (target, settings, None, cfg_path))
    monkeypatch.setattr(cmd, "_make_deps", lambda *_a, **_kw: SimpleNamespace())
    req = json.dumps(
        {
            "schema_version": 1,
            "agent": "demo",
            "request_id": "wk_err",
            "deadline": "2026-12-31T18:00:30Z",
        }
    )
    for exc, expected_outcome, expected_reason in (
        (PermissionError("sandbox denied lock"), "deferred", "storage_unavailable"),
        (OSError("disk full"), "deferred", "storage_unavailable"),
        (ValueError("start lock file is not private"), "failed", "invalid_config"),
    ):

        def raise_exc(*_a: object, _e: Exception = exc, **_kw: object) -> None:
            raise _e

        monkeypatch.setattr(cmd, "start_permanent", raise_exc)
        monkeypatch.setattr(sys, "stdin", io.StringIO(req + "\n"))
        assert main(["start", "demo", "--config", str(cfg_path), "--wake"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["outcome"] == expected_outcome
        if expected_outcome == "failed":
            assert payload["reason"] == expected_reason
        else:
            assert "retry_at" in payload
        assert payload["request_id"] == "wk_err"


def test_stop_terminal_verifies_socket_and_uses_sigterm_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="smstop-") as run_name:
        run_dir = Path(run_name)
        _cfg_path, paths = _write_config_tree(tmp_path)
        target = StartTarget(**{**_target_for(tmp_path, paths).__dict__, "runtime_dir": run_dir})
        expected_sock = run_dir / socket_name("claude", "demo", "att-stop1")
        now = 1_700_000_000

        # Forged socket path is refused without signalling.
        forged = StartRecord(
            agent="demo",
            attempt_id="att-stop1",
            state="opening",
            source="clock",
            harness="claude",
            created_at=now,
            deadline=now + 120,
            updated_at=now,
            socket=str(tmp_path / "other.tmux"),
            tmux_server=Generation(200, now),
        )
        kills: list[tuple[int, int]] = []
        monkeypatch.setattr(os, "kill", lambda pid, sig: kills.append((pid, sig)))
        assert cmd._stop_terminal(target, forged, 5.0) == "unverified"
        assert not kills

        # Matching socket with missing tmux_server refuses to infer ownership and stops nothing.
        no_srv = StartRecord(
            agent="demo",
            attempt_id="att-stop1",
            state="opening",
            source="clock",
            harness="claude",
            created_at=now,
            deadline=now + 120,
            updated_at=now,
            socket=str(expected_sock),
            tmux_server=None,
        )
        monkeypatch.setattr(cmd, "socket_id", lambda _p: (1, 99))
        monkeypatch.setattr(cmd, "binary", lambda name, _env: f"/opt/bin/{name}")
        monkeypatch.setattr(
            cmd,
            "tmux_client",
            lambda *_a: lambda *_b: subprocess.CompletedProcess(["tmux"], 0, b"200\n", b""),
        )
        monkeypatch.setattr(
            cmd,
            "processes",
            lambda **_kw: {os.getpid(): _proc(os.getpid(), now), 200: _proc(200, now)},
        )
        assert cmd._stop_terminal(target, no_srv, 5.0) == "unverified"
        assert not kills

        # Verified tmux_server + matching socket + generation sends SIGTERM only.
        verified = StartRecord(
            agent="demo",
            attempt_id="att-stop1",
            state="opening",
            source="clock",
            harness="claude",
            created_at=now,
            deadline=now + 120,
            updated_at=now,
            socket=str(expected_sock),
            tmux_server=Generation(200, now),
        )
        alive = [True]

        def fake_identity(_pid: int) -> object:
            if not alive[0]:
                raise ProcessLookupError
            return SimpleNamespace(generation=lambda: Generation(200, now))

        def fake_kill(pid: int, sig: int) -> None:
            kills.append((pid, sig))
            alive[0] = False

        monkeypatch.setattr(origin_terminal, "identity", fake_identity)
        monkeypatch.setattr(os, "kill", fake_kill)
        assert cmd._stop_terminal(target, verified, 5.0) == "stopped"
        assert kills == [(200, signal.SIGTERM)]


def test_stop_target_rejects_ambiguous_errors_and_swapped_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cfg_path, paths = _write_config_tree(tmp_path)
    target = _target_for(tmp_path, paths)
    sock = tmp_path / "claude-demo-att.tmux"
    now = 1_700_000_000
    monkeypatch.setattr(cmd, "binary", lambda name, _env: f"/opt/bin/{name}")

    # Permission denied is unverified; exact No such file or directory is gone.
    monkeypatch.setattr(
        cmd,
        "tmux_client",
        lambda *_a: (
            lambda *_b: subprocess.CompletedProcess(
                ["tmux"],
                1,
                b"",
                b"error connecting to " + os.fsencode(sock) + b" (Permission denied)",
            )
        ),
    )
    assert cmd._query_socket_pid(target, sock, time.monotonic() + 5.0) == "unverified"
    monkeypatch.setattr(
        cmd,
        "tmux_client",
        lambda *_a: (
            lambda *_b: subprocess.CompletedProcess(
                ["tmux"],
                1,
                b"",
                b"error connecting to " + os.fsencode(sock) + b" (No such file or directory)\n",
            )
        ),
    )
    assert cmd._query_socket_pid(target, sock, time.monotonic() + 5.0) == "gone"

    # Live recorded tmux_server + no-server reply is contradictory -> unverified.
    live_rec = StartRecord(
        agent="demo",
        attempt_id="att",
        state="opening",
        source="clock",
        harness="claude",
        created_at=now,
        deadline=now + 120,
        updated_at=now,
        socket=str(sock),
        tmux_server=Generation(200, now),
    )
    # Incomplete process table (missing self) returns unverified instead of gone.
    monkeypatch.setattr(cmd, "processes", lambda **_kw: {200: _proc(200, now)})
    monkeypatch.setattr(cmd, "socket_id", lambda _p: (1, 99))
    assert cmd._resolve_stop_target(target, live_rec, sock, (1, 99), time.monotonic() + 5.0) == (
        "unverified"
    )
    assert cmd._missing_socket_status(live_rec, sock, time.monotonic() + 5.0) == "unverified"

    monkeypatch.setattr(
        cmd,
        "processes",
        lambda **_kw: {os.getpid(): _proc(os.getpid(), now), 200: _proc(200, now)},
    )
    monkeypatch.setattr(
        cmd,
        "tmux_client",
        lambda *_a: (
            lambda *_b: subprocess.CompletedProcess(
                ["tmux"], 1, b"", b"no server running on " + os.fsencode(sock)
            )
        ),
    )
    assert cmd._resolve_stop_target(target, live_rec, sock, (1, 99), time.monotonic() + 5.0) == (
        "unverified"
    )

    # Swapped socket_id before query refuses without invoking tmux_client.
    called: list[bool] = []
    monkeypatch.setattr(cmd, "socket_id", lambda _p: (2, 77))
    monkeypatch.setattr(
        cmd,
        "tmux_client",
        lambda *_a: lambda *_b: called.append(True),
    )
    assert cmd._resolve_stop_target(target, live_rec, sock, (1, 99), time.monotonic() + 5.0) == (
        "unverified"
    )
    assert not called

    # Post-query socket swap with tmux_server=None and "gone" still returns unverified.
    no_srv_rec = StartRecord(
        agent="demo",
        attempt_id="att",
        state="opening",
        source="clock",
        harness="claude",
        created_at=now,
        deadline=now + 120,
        updated_at=now,
        socket=str(sock),
        tmux_server=None,
    )
    ids = iter(((1, 99), (2, 88)))
    monkeypatch.setattr(cmd, "socket_id", lambda _p: next(ids))
    monkeypatch.setattr(
        cmd,
        "tmux_client",
        lambda *_a: (
            lambda *_b: subprocess.CompletedProcess(
                ["tmux"], 1, b"", b"no server running on " + os.fsencode(sock)
            )
        ),
    )
    assert cmd._resolve_stop_target(target, no_srv_rec, sock, (1, 99), time.monotonic() + 5.0) == (
        "unverified"
    )


def test_open_terminal_maps_cleanup_error_to_unstopped_transient_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cfg_path, paths = _write_config_tree(tmp_path)
    target = _target_for(tmp_path, paths)

    class FakeSpawner:
        def __init__(self, *_a: object, **_kw: object) -> None:
            pass

        def open_terminal(self, *_a: object, **_kw: object) -> object:
            raise TerminalCleanupError("stop failed")

    monkeypatch.setattr(cmd, "PrivateTerminalSpawner", FakeSpawner)
    record = StartRecord(
        agent="demo",
        attempt_id="att-1",
        state="opening",
        source="manual",
        harness="claude",
        created_at=1_700_000_000,
        deadline=1_700_000_120,
        updated_at=1_700_000_000,
    )
    with pytest.raises(TransientOpenError) as stop_exc:
        cmd._open_terminal(
            target,
            record,
            ("/opt/bin/slimemold", "launch"),
            tmp_path / "a.tmux",
            5.0,
            lambda _g: None,
        )
    assert stop_exc.value.reason == "terminal_stop_unverified" and stop_exc.value.stopped is False


def test_run_start_missing_config_and_invalid_utf8_wake_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_cfg = tmp_path / "does-not-exist.toml"
    req = json.dumps(
        {
            "schema_version": 1,
            "agent": "demo",
            "request_id": "wk_miss",
            "deadline": "2026-12-31T18:00:30Z",
        }
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(req + "\n"))
    assert main(["start", "demo", "--config", str(missing_cfg), "--wake"]) == 0
    missing_payload = json.loads(capsys.readouterr().out)
    assert missing_payload["outcome"] == "failed"
    assert missing_payload["reason"] == "invalid_config"
    assert missing_payload["request_id"] == "wk_miss"

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"\xff\xfe\n"), encoding="utf-8"))
    assert main(["start", "demo", "--config", str(missing_cfg), "--wake"]) == 0
    utf8_payload = json.loads(capsys.readouterr().out)
    assert utf8_payload["outcome"] == "failed"
    assert utf8_payload["reason"] == "invalid_request"

    class BrokenStdin:
        def readline(self) -> str:
            raise OSError("pipe broken")

    monkeypatch.setattr(sys, "stdin", BrokenStdin())
    assert main(["start", "demo", "--config", str(missing_cfg), "--wake"]) == 0
    io_payload = json.loads(capsys.readouterr().out)
    assert io_payload["outcome"] == "deferred"
    assert "retry_at" in io_payload


def test_emit_expired_started_exits_75_and_stop_owned_keeps_socket_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stale = StartReply("started", attempt_id="att-exp", deadline=int(time.time()) - 5)
    assert cmd._emit(stale, wake=False, as_json=True) == 75
    payload = json.loads(capsys.readouterr().out)
    assert payload["outcome"] == "deferred" and payload["reason"] == "start_in_progress"

    assert cmd._emit(stale, wake=False, as_json=False) == 75
    assert capsys.readouterr().out.startswith("deferred (start_in_progress):")

    _cfg_path, paths = _write_config_tree(tmp_path)
    target = _target_for(tmp_path, paths)
    sock = tmp_path / "keep.tmux"
    sock.write_text("placeholder", encoding="utf-8")

    class FakeRoot:
        pid = 200

        def wait(self) -> int:
            return 0

    class FakeSpawner:
        def __init__(self, *_a: object, **_kw: object) -> None:
            pass

        def open_terminal(
            self,
            _argv: tuple[str, ...],
            _sock: Path,
            _agent: str,
            _deadline: float,
            *,
            on_server: object = None,
            cleanup_deadline: float | None = None,
        ) -> object:
            del cleanup_deadline
            if callable(on_server):
                on_server(200, (1, 2))
            return SimpleNamespace(root=FakeRoot(), pane_pid=210, source=(1, 2))

    monkeypatch.setattr(cmd, "PrivateTerminalSpawner", FakeSpawner)
    monkeypatch.setattr(
        origin_terminal,
        "identity",
        lambda pid: SimpleNamespace(generation=lambda: Generation(pid, 1_700_000_000)),
    )
    monkeypatch.setattr(
        cmd, "stop_bootstrap", lambda _root: (_ for _ in ()).throw(OSError("still alive"))
    )
    monkeypatch.setattr(cmd, "socket_id", lambda _p: (1, 2))
    record = StartRecord(
        agent="demo",
        attempt_id="att-1",
        state="opening",
        source="manual",
        harness="claude",
        created_at=1_700_000_000,
        deadline=1_700_000_120,
        updated_at=1_700_000_000,
    )
    handle = cmd._open_terminal(
        target, record, ("/opt/bin/slimemold", "launch"), sock, 5.0, lambda _g: None
    )
    assert handle.stop is not None
    with pytest.raises(OSError, match="still alive"):
        handle.stop()
    assert sock.exists()


def _write_installed_program(tmp_path: Path) -> Path:
    version = tmp_path / "versions/1"
    program = version / "bin/slimemold"
    python_bin = version / "bin/python"
    program.parent.mkdir(parents=True, exist_ok=True)
    program.write_text("#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o755)
    python_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    python_bin.chmod(0o755)
    pkg = version / "lib/python3.13/site-packages/slimemold"
    commands = pkg / "commands"
    commands.mkdir(parents=True, exist_ok=True)
    (pkg / "launch.py").write_text("", encoding="utf-8")
    (commands / "launch.py").write_text("", encoding="utf-8")
    (commands / "start.py").write_text("", encoding="utf-8")
    stable = tmp_path / "bin/slimemold"
    stable.unlink(missing_ok=True)
    stable.symlink_to(program)
    return stable


def test_sync_to_start_expands_tilde_cwd(tmp_path: Path) -> None:
    cfg_path, paths = _write_config_tree(tmp_path)
    _write_installed_program(tmp_path)
    agents_dir = cfg_path.parent / "agents"
    (agents_dir / "demo/agent.toml").write_text(
        'harness = "claude"\nmodel = "model-a"\neffort = "low"\ncwd = "~/work"\nmanaged_start = true\n',
        encoding="utf-8",
    )
    provider_out.sync_available(cfg_path, time.time, check_wake_ability=lambda: ("supported", "ok"))
    bh_cfg = paths.config_home / "bellhop/config.toml"
    assert 'cwd = "~/work"' in bh_cfg.read_text(encoding="utf-8")
    loaded = cmd._load_target("demo", cfg_path, paths, is_service=False, wake=True)
    assert not isinstance(loaded, StartReply)
    assert loaded[0].cwd == paths.home / "work"
    assert loaded[0].cwd.is_absolute()


def test_new_start_reads_engine_from_bellhop_entry_and_defers_on_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path, paths = _write_config_tree(tmp_path)
    _write_installed_program(tmp_path)
    save_dir = cfg_path.parent
    bh_cfg = paths.config_home / "bellhop/config.toml"
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8") + f'codex = "{codex_home}"\n', encoding="utf-8"
    )
    (save_dir / "agents/demo/agent.toml").write_text(
        'harness = "claude"\nmodel = "model-a"\neffort = "low"\nmanaged_start = true\n',
        encoding="utf-8",
    )
    provider_out.sync_available(cfg_path, time.time, check_wake_ability=lambda: ("supported", "ok"))
    # Corrupt pace-move.json and switch agent.toml to codex; Bellhop still says claude.
    (save_dir / "pace-move.json").write_text("{corrupt", encoding="utf-8")
    (save_dir / "agents/demo/agent.toml").write_text(
        'harness = "codex"\nmodel = "gpt-5"\neffort = "high"\nmanaged_start = false\n',
        encoding="utf-8",
    )
    loaded = cmd._load_target("demo", cfg_path, paths, is_service=False, wake=True)
    assert not isinstance(loaded, StartReply)
    assert (loaded[0].harness, loaded[0].model, loaded[0].effort) == ("claude", "model-a", "low")

    # --wake without wake_command defers (never fails) and asks for slimemold sync.
    no_wake = bh_cfg.read_text(encoding="utf-8")
    bh_cfg.write_text(
        "\n".join(ln for ln in no_wake.splitlines() if "wake_command" not in ln) + "\n"
    )
    reply = cmd._load_target("demo", cfg_path, paths, is_service=False, wake=True)
    assert isinstance(reply, StartReply) and reply.outcome == "deferred"
    assert reply.message is not None and "run slimemold sync" in reply.message

    # Unrecognized command defers and asks for slimemold sync.
    bh_cfg.write_text(
        no_wake.replace('"launch", "--config"', '"bogus", "--flag"'), encoding="utf-8"
    )
    bad_cmd = cmd._load_target("demo", cfg_path, paths, is_service=False)
    assert isinstance(bad_cmd, StartReply) and bad_cmd.outcome == "deferred"
    assert bad_cmd.message is not None and "run slimemold sync" in bad_cmd.message

    # Missing entry and corrupt bellhop.toml defer, while --finish and switch_off_blocker ignore it.
    bh_cfg.write_text("# empty\n", encoding="utf-8")
    missing = cmd._load_target("demo", cfg_path, paths, is_service=False)
    assert isinstance(missing, StartReply) and missing.outcome == "deferred"
    assert missing.message is not None and "run slimemold sync" in missing.message

    bh_cfg.write_text("bad = [", encoding="utf-8")
    corrupt = cmd._load_target("demo", cfg_path, paths, is_service=False)
    assert isinstance(corrupt, StartReply) and corrupt.outcome == "deferred"
    assert corrupt.message is not None and "run slimemold sync" in corrupt.message

    # Valid bellhop.toml without demo's entry: --finish and switch_off_blocker still use the record.
    bh_cfg.write_text(f'runtime_dir = "{tmp_path / "run"}"\n', encoding="utf-8")

    now = int(time.time())
    start_record.save(
        paths.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-fin",
            state="opening",
            source="clock",
            harness="claude",
            created_at=now,
            deadline=now + 120,
            updated_at=now,
            starter=Generation(999999, now),
        ),
    )
    monkeypatch.setattr(cmd, "_resolve_paths", lambda _arg: (cfg_path, paths, False))
    seen_harness: list[str] = []

    def fake_settle(tgt: StartTarget, *_a: object, **_kw: object) -> tuple[None, StartReply]:
        seen_harness.append(tgt.harness)
        return None, StartReply("deferred", reason="start_in_progress", message="active")

    monkeypatch.setattr(cmd, "settle_existing", fake_settle)
    blocker = cmd.switch_off_blocker("demo", cfg_path)
    assert blocker is not None and "still running" in blocker
    assert seen_harness == ["claude"]

    seen_finish: list[str] = []

    def fake_finish(tgt: StartTarget, *_a: object, **_kw: object) -> StartReply:
        seen_finish.append(tgt.harness)
        return StartReply("already_running", session_id="s1")

    monkeypatch.setattr(cmd, "finish_attempt", fake_finish)
    code = main(
        [
            "start",
            "--config",
            str(cfg_path),
            "--finish",
            "att-fin",
            "--pane-pid",
            "1",
            "--server-pid",
            "2",
            "--json",
            "demo",
        ]
    )
    assert code == 0 and json.loads(capsys.readouterr().out)["outcome"] == "already_running"
    assert seen_finish == ["claude"]


def test_switch_off_blocker_reports_record_and_settle_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path, paths = _write_config_tree(tmp_path)
    now = int(time.time())
    monkeypatch.setattr(cmd, "_resolve_paths", lambda _arg: (cfg_path, paths, False))
    assert cmd.switch_off_blocker("demo", cfg_path) is None

    bad_path = start_record.record_path(paths.state_dir, "demo")
    bad_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    bad_path.write_text("not json", encoding="utf-8")
    bad_path.chmod(0o600)
    unreadable_msg = cmd.switch_off_blocker("demo", cfg_path)
    assert unreadable_msg is not None and str(bad_path) in unreadable_msg

    start_record.save(
        paths.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-live",
            state="live",
            source="clock",
            harness="claude",
            created_at=now - 60,
            deadline=now + 60,
            updated_at=now - 50,
            session_id="sess-live",
        ),
    )
    assert cmd.switch_off_blocker("demo", cfg_path) is None

    # Active record on defined agent exercises settle_existing and reports clear reasons.
    bad_path.unlink(missing_ok=True)
    start_record.save(
        paths.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-act",
            state="opening",
            source="clock",
            harness="claude",
            created_at=now,
            deadline=now + 120,
            updated_at=now,
            starter=Generation(999999, now),
        ),
    )
    monkeypatch.setattr(
        cmd,
        "settle_existing",
        lambda *_a, **_kw: (None, StartReply("deferred", reason="start_in_progress", message="x")),
    )
    active_msg = cmd.switch_off_blocker("demo", cfg_path)
    assert active_msg is not None and "still running" in active_msg

    monkeypatch.setattr(
        cmd,
        "settle_existing",
        lambda *_a, **_kw: (
            None,
            StartReply("deferred", reason="terminal_stop_unverified", message="still alive"),
        ),
    )
    unstopped_msg = cmd.switch_off_blocker("demo", cfg_path)
    assert unstopped_msg is not None and "terminal_stop_unverified" in unstopped_msg

    # Corrupt launcher.toml on an active record blames configuration, not the record file.
    (cfg_path.parent / "launcher.toml").write_text("bad = [", encoding="utf-8")
    cfg_blocker = cmd.switch_off_blocker("demo", cfg_path)
    assert cfg_blocker is not None and "cannot load configuration" in cfg_blocker
    (cfg_path.parent / "launcher.toml").write_text('pass = ["FLEET_ALLOWED"]\n', encoding="utf-8")

    # Disappearing agent on active record must refuse rather than returning None.
    monkeypatch.setattr(
        cmd, "_load_target", lambda *_a, **_kw: (_ for _ in ()).throw(LookupError("gone"))
    )
    gone_msg = cmd.switch_off_blocker("demo", cfg_path)
    assert gone_msg is not None and "disappeared" in gone_msg

    with start_record.start_lock(paths.state_dir, "locked", wait=0.0):
        busy_msg = cmd.switch_off_blocker("locked", cfg_path)
        assert busy_msg is not None and "still running" in busy_msg

    monkeypatch.setattr(
        cmd, "_resolve_paths", lambda _arg: (_ for _ in ()).throw(ValueError("bad service cfg"))
    )
    cfg_err = cmd.switch_off_blocker("demo", cfg_path)
    assert cfg_err is not None and "bad service cfg" in cfg_err


def test_switch_off_blocker_settles_sandbox_request_and_holds_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path, paths = _write_config_tree(tmp_path)
    now = int(time.time())
    monkeypatch.setattr(cmd, "_resolve_paths", lambda _arg: (cfg_path, paths, False))

    start_record.save(
        paths.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-sb-open",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 600,
            updated_at=now,
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    sb_msg = cmd.switch_off_blocker("demo", cfg_path)
    assert sb_msg is not None and "queued sandboxed start request" in sb_msg

    start_record.save(
        paths.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-sb-old",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now - 700,
            deadline=now - 60,
            updated_at=now - 700,
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    with ExitStack() as stack:
        assert cmd.switch_off_blocker("demo", cfg_path, stack) is None
        with (
            pytest.raises(StartBusyError),
            start_record.start_lock(paths.state_dir, "demo", wait=0.0),
        ):
            pytest.fail("lock_stack must keep demo start_lock held")
    with start_record.start_lock(paths.state_dir, "demo", wait=0.0):
        pass
    settled = start_record.load(paths.state_dir, "demo")
    assert settled is not None and settled.state == "failed"


def test_waiting_agent_defers_instead_of_starting_out_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path, paths = _write_config_tree(tmp_path)
    save_dir = cfg_path.parent
    bh_cfg = paths.config_home / "bellhop/config.toml"
    bh_cfg.write_text(
        "\n".join(
            ln
            for ln in bh_cfg.read_text(encoding="utf-8").splitlines()
            if not ln.startswith("command =")
        )
        + "\n",
        encoding="utf-8",
    )
    now = 1_700_000_000
    monkeypatch.setattr(time, "time", lambda: float(now))
    monkeypatch.setattr(cmd, "_resolve_paths", lambda _arg: (cfg_path, paths, False))

    def wake_reply() -> dict[str, object]:
        req = json.dumps(
            {
                "schema_version": 1,
                "agent": "demo",
                "request_id": "wk_out",
                "deadline": format_utc(now + 30),
            }
        )
        monkeypatch.setattr(sys, "stdin", io.StringIO(req + "\n"))
        assert main(["start", "demo", "--config", str(cfg_path), "--wake"]) == 0
        payload: dict[str, object] = json.loads(capsys.readouterr().out)
        return payload

    # Long provider outage (1 day) is capped at 15 minutes (900 s) in real --wake JSON.
    provider_record.save(
        save_dir,
        provider_record.Record(
            {"anthropic": provider_record.Outage(now + 86400, now, "clock")},
            {},
            {"demo": ["anthropic"]},
        ),
    )
    long_out = wake_reply()
    assert long_out["outcome"] == "deferred" and long_out["retry_at"] == format_utc(now + 900)

    # Shorter provider outage (120 s) is preserved.
    provider_record.save(
        save_dir,
        provider_record.Record(
            {"anthropic": provider_record.Outage(now + 120, now, "clock")},
            {},
            {"demo": ["anthropic"]},
        ),
    )
    short_out = wake_reply()
    assert short_out["outcome"] == "deferred" and short_out["retry_at"] == format_utc(now + 120)

    # None retry_at defaults within the cap (60 s).
    monkeypatch.setattr(
        cmd, "_provider_hold", lambda *_a: PolicyHold("provider_out", "out", retry_at=None)
    )
    none_out = wake_reply()
    assert none_out["outcome"] == "deferred" and none_out["retry_at"] == format_utc(now + 60)

    # Direct StartReply.to_json also enforces the 15-minute cap for every deferred reply.
    direct = StartReply("deferred", retry_at=now + 86400, reason="paused", message="p").to_json(
        wake=True, now=now
    )
    assert direct["retry_at"] == format_utc(now + 900)

    # Even without provider-out.json, an entry with no command defers as waiting for provider.
    monkeypatch.undo()
    provider_record.save(save_dir, provider_record.Record({}, {}, {}))
    wait_reply = cmd._load_target("demo", cfg_path, paths, is_service=False, wake=True)
    assert isinstance(wait_reply, StartReply)
    assert wait_reply.outcome == "deferred" and wait_reply.reason == "provider_out"
    assert wait_reply.message is not None and "run slimemold sync" in wait_reply.message


def _recording_deps(
    announced: list[str],
    opened: list[str],
    *,
    sandboxed: bool = False,
    recheck_target: object = None,
) -> Deps:
    class FakeBellhop:
        def view(self, *_a: object) -> Snapshot:
            return Snapshot(live=None, seen=frozenset())

        def announce(self, *_a: object) -> object:
            announced.append("announce")
            return SimpleNamespace(
                ok=True, error_code=None, message="ok", payload={}, transient=False
            )

    def open_term(*_a: object) -> object:
        opened.append("open")
        return SimpleNamespace(
            pane_pid=1, server_pid=2, socket=Path("x.sock"), stop=lambda: "stopped"
        )

    return Deps(
        bellhop=FakeBellhop(),  # type: ignore[arg-type]
        hls_sessions=lambda _t: {"sessions": []},
        processes=lambda _t: {
            os.getpid(): Process(parent=1, start=datetime.now(UTC), executable=sys.executable)
        },
        policy=lambda _req: None,
        sandbox_check=lambda *_a: sandboxed,
        open_terminal=open_term,  # type: ignore[arg-type]
        spawn_finisher=lambda *_a: None,
        stop_terminal=lambda *_a: "stopped",
        recheck_target=recheck_target,  # type: ignore[arg-type]
    )


def _capture_start_replies(monkeypatch: pytest.MonkeyPatch) -> list[StartReply]:
    seen_replies: list[StartReply] = []
    orig_start_permanent = start_permanent

    def capture_start(*a: object, **kw: object) -> StartReply:
        reply = orig_start_permanent(*a, **kw)  # type: ignore[arg-type]
        seen_replies.append(reply)
        return reply

    monkeypatch.setattr(cmd, "start_permanent", capture_start)
    return seen_replies


def test_wake_waiting_on_switch_off_lock_rechecks_entry_and_defers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path, paths = _write_config_tree(tmp_path)
    _write_installed_program(tmp_path)
    save_dir = cfg_path.parent
    bh_cfg = paths.config_home / "bellhop/config.toml"
    (save_dir / "agents/demo/agent.toml").write_text(
        'harness = "claude"\nmodel = "model-a"\neffort = "low"\nmanaged_start = true\n',
        encoding="utf-8",
    )
    provider_out.sync_available(cfg_path, time.time, check_wake_ability=lambda: ("supported", "ok"))
    (save_dir / "agents/demo/agent.toml").write_text(
        'harness = "claude"\nmodel = "model-a"\neffort = "low"\nmanaged_start = false\n',
        encoding="utf-8",
    )

    paused_before_write = threading.Event()
    release_write = threading.Event()
    caller_waiting = threading.Event()
    announced: list[str] = []
    opened: list[str] = []
    real_lock = start_record.start_lock

    @contextmanager
    def tracked_lock(state_dir: Path, agent: str, *, wait: float = 5.0) -> Iterator[None]:
        if wait > 0:
            caller_waiting.set()
        with real_lock(state_dir, agent, wait=wait):
            yield

    def paused_replace(path: Path, text: str, **kw: bool) -> None:
        if path.resolve() == bh_cfg.resolve():
            paused_before_write.set()
            assert release_write.wait(timeout=5.0)
        real_replace_file(path, text, **kw)

    monkeypatch.setattr(cmd, "_resolve_paths", lambda _arg: (cfg_path, paths, False))
    monkeypatch.setattr(
        cmd,
        "_make_deps",
        lambda *_a, recheck_target=None: _recording_deps(
            announced, opened, recheck_target=recheck_target
        ),
    )
    monkeypatch.setattr(start_record, "start_lock", tracked_lock)
    monkeypatch.setattr(sync_mod, "replace_file", paused_replace)

    sync_error: list[BaseException] = []

    def run_sync() -> None:
        try:
            provider_out.sync_available(cfg_path, time.time, settle_managed=cmd.switch_off_blocker)
        except BaseException as exc:  # noqa: BLE001
            sync_error.append(exc)

    t_sync = threading.Thread(target=run_sync)
    t_sync.start()
    assert paused_before_write.wait(timeout=5.0)

    seen_replies = _capture_start_replies(monkeypatch)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "schema_version": 1,
                    "agent": "demo",
                    "request_id": "wk_race",
                    "deadline": format_utc(int(time.time()) + 30),
                }
            )
            + "\n"
        ),
    )
    wake_code: list[int] = []
    t_wake = threading.Thread(
        target=lambda: wake_code.append(
            main(["start", "demo", "--config", str(cfg_path), "--wake"])
        )
    )
    t_wake.start()
    assert caller_waiting.wait(timeout=5.0)
    time.sleep(0.05)
    release_write.set()
    t_sync.join(timeout=5.0)
    t_wake.join(timeout=5.0)
    assert not sync_error and wake_code == [0]
    assert json.loads(capsys.readouterr().out)["outcome"] == "deferred"
    assert len(seen_replies) == 1 and seen_replies[0].reason == "config_out_of_sync"
    assert "no wake_command" in (seen_replies[0].message or "") and not announced and not opened


def test_recheck_target_guards_sandbox_branch_and_fulfill_requested(tmp_path: Path) -> None:
    _cfg_path, paths = _write_config_tree(tmp_path)
    target = _target_for(tmp_path, paths)
    changed = StartTarget(**{**target.__dict__, "model": "other-model"})
    announced: list[str] = []
    opened: list[str] = []
    deps = _recording_deps(announced, opened, sandboxed=True, recheck_target=lambda: changed)
    req = SimpleNamespace(request_id="wk_sb", deadline=int(time.time()) + 30)
    sb_reply = start_permanent(target, deps, wake_request=req)  # type: ignore[arg-type]
    assert sb_reply.outcome == "deferred" and sb_reply.message == "the entry changed; asked again"
    assert start_record.load(paths.state_dir, "demo") is None

    now = int(time.time())
    start_record.save(
        paths.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="sb-1",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 600,
            updated_at=now,
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    ff_reply = fulfill_requested(target, deps)
    assert ff_reply is not None
    assert ff_reply.outcome == "deferred" and ff_reply.message == "the entry changed; asked again"
    assert announced == [] and opened == []
