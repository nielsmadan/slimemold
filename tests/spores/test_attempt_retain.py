import json
import os
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

import pytest

from fixtures.dispatch_fixture import Worker
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import (
    attempt_drop,
    attempt_readiness,
    attempt_retain,
    retirement_record,
    spore_start,
)
from slimemold.spores.dispatch import transaction
from spores.test_managed_origin_start import Site, runtime

_ = runtime


def prepare_worker(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> None:
    with transaction(worker.directory, initialize=False) as db:
        attempt_readiness.load_exchange(db, worker.attempt, worker.deadline)
    monkeypatch.setattr(_cmd_common, "clock_state_dir", lambda _: worker.directory)
    monkeypatch.setattr(_cmd_common, "calling_agent", lambda: "lead")
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)


def write_fake_hooklinesinker(directory: Path, body: str) -> Path:
    tools = directory / "fake-tools"
    tools.mkdir(exist_ok=True)
    script = tools / "hooklinesinker"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    return tools


def test_codex_retains_at_ready_and_skips_claude_and_pi(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_worker(worker, monkeypatch)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "waiting"
    assert worker.retained == []

    assert worker.answer().state == "ready"
    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "attempt": worker.attempt,
        "state": "ready",
        "detail": "startup reply verified",
        "session": worker.sid,
    }
    assert worker.retained == ([worker.binding_id] if worker.harness == "codex" else [])


def test_antigravity_retains_at_ready(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    receipt = site.dispatch(capsys)
    args = ["spore", "start", receipt]
    assert cli.main(args) == 0
    attempt, _, _ = site.launches[0]
    assert json.loads(capsys.readouterr().out)["state"] == "waiting"
    assert site.retained == []

    site.append_reply()
    assert cli.main(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "attempt": attempt,
        "state": "ready",
        "detail": "original session answered the startup check",
        "session": site.session,
    }
    assert site.retained == [site.binding_id]


def test_refused_retain_reports_and_retries_for_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    refuse = True

    def call(args: tuple[str, ...]) -> JSON:
        if args[:3] == ("hooklinesinker", "sessions", "retain") and refuse:
            return {
                "protocol": 1,
                "bindingId": args[3],
                "retained": False,
                "problems": ["ledger holds an unreadable record"],
            }
        return worker.call(args)

    monkeypatch.setattr(attempt_readiness, "session_command", call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["state"] == "ready"
    assert first["session"] == worker.sid
    assert "ledger holds an unreadable record" in first["detail"]

    refuse = False
    assert cli.main(["spore", "start", worker.receipt]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second == {
        "attempt": worker.attempt,
        "state": "ready",
        "detail": "startup reply verified",
        "session": worker.sid,
    }
    assert worker.retained == [worker.binding_id]


def test_refused_retain_reports_and_retries_for_antigravity(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    receipt = site.dispatch(capsys)
    args = ["spore", "start", receipt]
    assert cli.main(args) == 0
    attempt, _, _ = site.launches[0]
    capsys.readouterr()
    site.append_reply()

    refuse = True
    original_call = site.call

    def flaky_call(env: Mapping[str, str], cmd: tuple[str, ...], budget: float) -> JSON:
        if cmd[:3] == ("hooklinesinker", "sessions", "retain") and refuse:
            return {
                "protocol": 1,
                "bindingId": cmd[3],
                "retained": False,
                "problems": ["binding shares its process with another live binding"],
            }
        return original_call(env, cmd, budget)

    monkeypatch.setattr(spore_start, "native_command", flaky_call)
    assert cli.main(args) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["attempt"] == attempt
    assert first["state"] == "ready"
    assert first["session"] == site.session
    assert "shares its process" in first["detail"]

    refuse = False
    assert cli.main(args) == 0
    second = json.loads(capsys.readouterr().out)
    assert second == {
        "attempt": attempt,
        "state": "ready",
        "detail": "original session answered the startup check",
        "session": site.session,
    }
    assert site.retained == [site.binding_id]


@pytest.mark.parametrize("mode", ["refuse", "older", "fail", "missing", "hang"])
def test_codex_retain_faults_leave_readiness_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    real_session_command = attempt_readiness.session_command
    worker = Worker(tmp_path, "codex", monkeypatch)
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    if mode == "missing":
        empty_dir = tmp_path / "no-tools"
        empty_dir.mkdir()
        env = {"PATH": str(empty_dir)}
    else:
        scripts = {
            "refuse": (
                'printf \'{"protocol":1,"bindingId":"%s","retained":false,'
                '"problems":["no status record"]}\\n\' "$3"\nexit 1'
            ),
            "older": "echo \"error: unrecognized subcommand 'retain'\" >&2\nexit 2",
            "fail": 'echo "boom" >&2\nexit 1',
            "hang": "exec sleep 30",
        }
        tools = write_fake_hooklinesinker(tmp_path, scripts[mode])
        env = {"PATH": f"{tools}{os.pathsep}{os.defpath}"}

    def dispatch_call(args: tuple[str, ...]) -> JSON:
        if args[:3] == ("hooklinesinker", "sessions", "retain"):
            return real_session_command(args, env=env, timeout=0.2 if mode == "hang" else 10)
        return worker.call(args)

    monkeypatch.setattr(attempt_readiness, "session_command", dispatch_call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "ready"
    assert out["session"] == worker.sid
    assert "session was not retained" in out["detail"]
    expected = {
        "refuse": "no status record",
        "older": "does not support sessions retain",
        "fail": "boom",
        "missing": "not found",
        "hang": "timed out",
    }[mode]
    assert expected in out["detail"]


@pytest.mark.parametrize("mode", ["refuse", "older", "fail", "missing", "hang"])
def test_antigravity_retain_faults_leave_readiness_intact(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    real_native = spore_start.native_command
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    receipt = site.dispatch(capsys)
    args = ["spore", "start", receipt]
    assert cli.main(args) == 0
    capsys.readouterr()
    site.append_reply()
    if mode == "hang":
        monkeypatch.setattr(attempt_retain, "RETAIN_TIMEOUT", 0.2)

    if mode == "missing":
        empty_dir = tmp_path / "no-tools"
        empty_dir.mkdir()
        fake_env = {"PATH": str(empty_dir)}
    else:
        scripts = {
            "refuse": (
                'printf \'{"protocol":1,"bindingId":"%s","retained":false,'
                '"problems":["no status record"]}\\n\' "$3"\nexit 1'
            ),
            "older": "echo \"error: unrecognized subcommand 'retain'\" >&2\nexit 2",
            "fail": 'echo "boom" >&2\nexit 1',
            "hang": "exec sleep 30",
        }
        tools = write_fake_hooklinesinker(tmp_path, scripts[mode])
        fake_env = {"PATH": f"{tools}{os.pathsep}{os.defpath}"}

    original_call = site.call

    def dispatch_call(env: Mapping[str, str], cmd: tuple[str, ...], budget: float) -> JSON:
        if cmd[:3] == ("hooklinesinker", "sessions", "retain"):
            return real_native({**env, **fake_env}, cmd, budget)
        return original_call(env, cmd, budget)

    monkeypatch.setattr(spore_start, "native_command", dispatch_call)
    assert cli.main(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "ready"
    assert out["session"] == site.session
    assert "session was not retained" in out["detail"]
    expected = {
        "refuse": "no status record",
        "older": "retain failed",
        "fail": "retain failed",
        "missing": "not found",
        "hang": "timed out",
    }[mode]
    assert expected in out["detail"]


@pytest.mark.parametrize("reason", ["finished", "dropped", "retired"])
def test_ended_codex_attempt_gets_no_retain_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    with transaction(worker.directory, initialize=False) as db:
        if reason == "finished":
            db.execute(
                "CREATE TABLE IF NOT EXISTS attempt_finishes ("
                "attempt_id TEXT PRIMARY KEY REFERENCES attempt_readiness(attempt_id), "
                "receipt TEXT NOT NULL UNIQUE, report TEXT NOT NULL) STRICT"
            )
            db.execute(
                "INSERT INTO attempt_finishes VALUES (?,?,?)",
                (worker.attempt, uuid4().hex, "{}"),
            )
        elif reason == "dropped":
            db.execute(attempt_drop.SCHEMA)
            db.execute(
                "INSERT INTO attempt_drops VALUES (?,?,?)",
                (worker.attempt, uuid4().hex, "no longer needed"),
            )
        else:
            table = retirement_record.TABLES["codex"]
            db.execute(retirement_record.SCHEMA.format(table=table))
            db.execute(
                f"INSERT INTO {table} VALUES (?,?,?,1,NULL,NULL)",  # noqa: S608
                (worker.attempt, uuid4().hex, worker.sid),
            )

    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "attempt": worker.attempt,
        "state": "ready",
        "detail": "startup reply verified",
        "session": worker.sid,
    }
    assert worker.retained == []
