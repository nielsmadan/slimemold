import json
import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

import pytest

from dispatch_fixture import Worker
from slimemold import (
    attempt_drop,
    attempt_readiness,
    attempt_retain,
    attempt_snapshot,
    cli,
    retirement_record,
    spore_start,
)
from slimemold.clock_io import JSON, ServiceError
from slimemold.dispatch import transaction
from test_managed_origin_start import Site, runtime

_ = runtime


def prepare_worker(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> None:
    with transaction(worker.directory, initialize=False) as db:
        attempt_readiness.load_exchange(db, worker.attempt, worker.deadline)
    monkeypatch.setattr(cli, "clock_state_dir", lambda _: worker.directory)
    monkeypatch.setattr(cli, "calling_agent", lambda: "lead")
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)


def write_fake_hooklinesinker(directory: Path, body: str) -> Path:
    tools = directory / "fake-tools"
    tools.mkdir(exist_ok=True)
    script = tools / "hooklinesinker"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    return tools


def test_codex_retains_once_at_ready_and_skips_claude_and_pi(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_worker(worker, monkeypatch)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "waiting"
    assert worker.retained == []

    assert worker.answer().state == "ready"
    assert cli.main(["spore", "start", worker.receipt]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first == {
        "attempt": worker.attempt,
        "state": "ready",
        "detail": "startup reply verified",
        "session": worker.sid,
    }
    expected = [worker.binding_id] if worker.harness == "codex" else []
    assert worker.retained == expected

    assert cli.main(["spore", "start", worker.receipt]) == 0
    assert json.loads(capsys.readouterr().out) == first
    assert worker.retained == expected


@pytest.mark.parametrize("harness", ["claude", "pi"])
def test_claude_and_pi_make_no_hooklinesinker_call_for_retention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    harness: str,
) -> None:
    worker = Worker(tmp_path, harness, monkeypatch)
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    calls: list[tuple[str, ...]] = []

    def record(args: tuple[str, ...]) -> JSON:
        calls.append(args)
        return worker.call(args)

    monkeypatch.setattr(attempt_readiness, "session_command", record)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "ready"
    assert not any(cmd[:3] == ("hooklinesinker", "sessions", "retain") for cmd in calls)
    assert worker.retained == []

    calls.clear()
    assert cli.main(["spore", "start", worker.receipt]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "ready"
    assert calls == []


def test_antigravity_retains_once_at_ready(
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
    first = json.loads(capsys.readouterr().out)
    assert first == {
        "attempt": attempt,
        "state": "ready",
        "detail": "original session answered the startup check",
        "session": site.session,
    }
    assert site.retained == [site.binding_id]

    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == first
    assert site.retained == [site.binding_id]


def test_codex_refused_retain_leaves_ready_reports_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    refuse = True
    retain_calls = 0

    def call(args: tuple[str, ...]) -> JSON:
        nonlocal retain_calls
        if args[:3] == ("hooklinesinker", "sessions", "retain"):
            retain_calls += 1
            if refuse:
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
    assert "session was not retained" in first["detail"]
    assert "ledger holds an unreadable record" in first["detail"]
    assert retain_calls == 1

    refuse = False
    assert cli.main(["spore", "start", worker.receipt]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second == {
        "attempt": worker.attempt,
        "state": "ready",
        "detail": "startup reply verified",
        "session": worker.sid,
    }
    assert retain_calls == 2

    assert cli.main(["spore", "start", worker.receipt]) == 0
    assert json.loads(capsys.readouterr().out) == second
    assert retain_calls == 2


def test_antigravity_refused_retain_leaves_ready_reports_and_retries(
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
    retain_calls = 0
    original_call = site.call

    def flaky_call(env: Mapping[str, str], cmd: tuple[str, ...], budget: float) -> JSON:
        nonlocal retain_calls
        if cmd[:3] == ("hooklinesinker", "sessions", "retain"):
            retain_calls += 1
            if refuse:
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
    assert "session was not retained" in first["detail"]
    assert "shares its process" in first["detail"]
    assert retain_calls == 1

    refuse = False
    assert cli.main(args) == 0
    second = json.loads(capsys.readouterr().out)
    assert second == {
        "attempt": attempt,
        "state": "ready",
        "detail": "original session answered the startup check",
        "session": site.session,
    }
    assert retain_calls == 2

    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == second
    assert retain_calls == 2


@pytest.mark.parametrize("mode", ["refuse", "older", "fail", "missing", "hang"])
def test_codex_subprocess_faults_leave_readiness_intact(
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
    monkeypatch.setattr(attempt_readiness, "RETAIN_TIMEOUT", 0.2)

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
            return real_session_command(args, env=env)
        return worker.call(args)

    monkeypatch.setattr(attempt_readiness, "session_command", dispatch_call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "ready"
    assert out["session"] == worker.sid
    assert "session was not retained" in out["detail"]
    expected_fragment = {
        "refuse": "no status record",
        "older": "does not support sessions retain",
        "fail": "boom",
        "missing": "not found",
        "hang": "timed out",
    }[mode]
    assert expected_fragment in out["detail"]


@pytest.mark.parametrize("mode", ["refuse", "older", "fail", "missing", "hang"])
def test_antigravity_subprocess_faults_leave_readiness_intact(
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
    monkeypatch.setattr(attempt_readiness, "RETAIN_TIMEOUT", 0.2)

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
    expected_fragment = {
        "refuse": "no status record",
        "older": "does not support sessions retain",
        "fail": "boom",
        "missing": "not found",
        "hang": "timed out",
    }[mode]
    assert expected_fragment in out["detail"]


@pytest.mark.parametrize("bad_binding", [None, "", "-flag", "bad id", "\n", 42])
def test_invalid_binding_id_is_never_passed_to_retain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_binding: object,
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    if bad_binding is None:
        del worker.report["bindingId"]
    else:
        worker.report["bindingId"] = bad_binding

    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "ready"
    assert "no bindingId" in out["detail"]
    assert worker.retained == []


def test_mismatched_binding_in_retain_response_is_not_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    mismatch = True

    def call(args: tuple[str, ...]) -> JSON:
        if args[:3] == ("hooklinesinker", "sessions", "retain") and mismatch:
            return {"protocol": 1, "bindingId": "other", "retained": True, "problems": []}
        return worker.call(args)

    monkeypatch.setattr(attempt_readiness, "session_command", call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "ready"
    assert "incomplete hooklinesinker retain response" in out["detail"]
    with transaction(worker.directory, initialize=False, read_only=True) as db:
        assert not attempt_retain.retained(db, worker.attempt)

    mismatch = False
    assert cli.main(["spore", "start", worker.receipt]) == 0
    retry = json.loads(capsys.readouterr().out)
    assert retry["detail"] == "startup reply verified"
    assert worker.retained == [worker.binding_id]


@pytest.mark.parametrize("problems", [[], [{}], [None], ["   "], [""]])
def test_refusal_with_empty_or_malformed_problems_falls_back_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    problems: list[object],
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    def call(args: tuple[str, ...]) -> JSON:
        if args[:3] == ("hooklinesinker", "sessions", "retain"):
            return {
                "protocol": 1,
                "bindingId": args[3],
                "retained": False,
                "problems": problems,
            }
        return worker.call(args)

    monkeypatch.setattr(attempt_readiness, "session_command", call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "ready"
    assert "session was not retained (refused by hooklinesinker)" in out["detail"]


def test_codex_lookup_hang_uses_retain_timeout_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real_session_command = attempt_readiness.session_command
    worker = Worker(tmp_path, "codex", monkeypatch)
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    fail_once = True

    def first_call(args: tuple[str, ...]) -> JSON:
        nonlocal fail_once
        if args[:3] == ("hooklinesinker", "sessions", "retain") and fail_once:
            fail_once = False
            raise ServiceError("temporary")
        return worker.call(args)

    monkeypatch.setattr(attempt_readiness, "session_command", first_call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    capsys.readouterr()

    tools = write_fake_hooklinesinker(tmp_path, "exec sleep 30")
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.defpath}")
    monkeypatch.setattr(attempt_readiness, "RETAIN_TIMEOUT", 0.2)
    monkeypatch.setattr(attempt_readiness, "session_command", real_session_command)

    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "ready"
    assert "timed out" in out["detail"]


def test_record_retention_store_error_still_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    def locked(_directory: Path, _attempt: str, _binding: str) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(attempt_retain, "record_retention", locked)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "attempt": worker.attempt,
        "state": "ready",
        "detail": "startup reply verified",
        "session": worker.sid,
    }
    assert worker.retained == [worker.binding_id]


def test_store_with_retentions_remains_readable_by_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    assert cli.main(["spore", "start", worker.receipt]) == 0
    capsys.readouterr()
    assert worker.retained == [worker.binding_id]

    snap = attempt_snapshot.read_snapshot(worker.directory)
    assert snap is not None
    assert any(item["attempt"] == worker.attempt for item in snap["attempts"])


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


def test_failed_codex_attempt_gets_no_retain_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    prepare_worker(worker, monkeypatch)
    attempt_readiness.record_start_failure(worker.directory, worker.attempt, "failed")
    assert cli.main(["spore", "start", worker.receipt]) == 1
    assert json.loads(capsys.readouterr().out)["state"] == "failed"
    assert worker.retained == []


def test_service_error_during_retain_leaves_ready_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    fail_first = True

    def call(args: tuple[str, ...]) -> JSON:
        nonlocal fail_first
        if args[:3] == ("hooklinesinker", "sessions", "retain") and fail_first:
            fail_first = False
            raise ServiceError("hooklinesinker failed")
        return worker.call(args)

    monkeypatch.setattr(attempt_readiness, "session_command", call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["state"] == "ready"
    assert "hooklinesinker failed" in first["detail"]

    assert cli.main(["spore", "start", worker.receipt]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["detail"] == "startup reply verified"
    assert worker.retained == [worker.binding_id]
