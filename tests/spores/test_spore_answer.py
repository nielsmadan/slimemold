import json
import subprocess
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from fixtures.dispatch_fixture import Worker
from slimemold.cli import main
from slimemold.spores import attempt_readiness


@pytest.fixture(params=["pi", "codex", "claude"])
def joined(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Worker:
    state = tmp_path / "slimemold" / "clock"
    state.mkdir(parents=True)
    worker = Worker(state, request.param, monkeypatch)
    worker.confirmation = "sent"
    assert worker.check().state == "waiting"
    services = tmp_path / "bin"
    services.mkdir()
    for name, actions in {
        "bellhop": ["whoami", "agents", "sessions"],
        "callboard": ["who"],
        "hooklinesinker": ["sessions"],
    }.items():
        command = services / name
        cases = []
        for action in actions:
            options = ("--session", worker.sid) if (name, action) == ("bellhop", "sessions") else ()
            args = (action, *options, "--json")
            cases.append(f'  "{" ".join(args)}") exec /bin/cat "$0.{action}.json" ;;')
            (services / f"{name}.{action}.json").write_text(json.dumps(worker.call((name, *args))))
        script = ["#!/bin/sh", 'case "$*" in', *cases, "  *) exit 1 ;;", "esac"]
        command.write_text("\n".join(script) + "\n")
        command.chmod(0o700)
    monkeypatch.setenv("PATH", str(services))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    return worker


def test_spore_answer_waits_for_confirmed_delivery(
    joined: Worker, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["spore", "answer", joined.attempt, joined.challenge]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "state": "waiting",
        "detail": "waiting for delivery confirmation",
        "session": joined.sid,
    }
    joined.confirmation = "confirmed"
    assert joined.check().state == "ready"
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "state": "ready",
        "detail": "startup reply verified",
        "session": joined.sid,
    }


@pytest.mark.parametrize("joined", ["pi"], indirect=True)
def test_answer_uses_a_fresh_process_list_after_timeout(
    joined: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    read = Mock(side_effect=[subprocess.TimeoutExpired("/bin/ps", 3), joined.table])
    monkeypatch.setattr(attempt_readiness, "processes", read)
    assert main(["spore", "answer", joined.attempt, joined.challenge]) == 0
    assert json.loads(capsys.readouterr().out)["detail"] == "waiting for delivery confirmation"


@pytest.mark.parametrize("joined", ["pi"], indirect=True)
def test_answer_reports_a_second_timeout_without_recording_an_answer(
    joined: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    read = Mock(side_effect=subprocess.TimeoutExpired("/bin/ps", 3))
    monkeypatch.setattr(attempt_readiness, "processes", read)
    assert main(["spore", "answer", joined.attempt, joined.challenge]) == 1
    assert read.call_count == 2
    assert "process list" in (error := capsys.readouterr().err)
    assert "/bin/ps" in error and "3 seconds" in error
    assert not attempt_readiness.update(joined.directory, joined.attempt, expire=False).answered


@pytest.mark.parametrize("joined", ["pi"], indirect=True)
def test_answer_stops_when_the_first_read_uses_the_remaining_time(
    joined: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def slow(*, timeout: float = 3) -> None:
        monkeypatch.setattr(time, "time", lambda: joined.deadline)
        raise subprocess.TimeoutExpired("/bin/ps", timeout)

    monkeypatch.setattr(time, "time", lambda: joined.deadline - 2)
    read = Mock(side_effect=slow)
    monkeypatch.setattr(attempt_readiness, "processes", read)
    assert main(["spore", "answer", joined.attempt, joined.challenge]) == 1
    assert "2 seconds" in capsys.readouterr().err
    assert read.call_count == 1


@pytest.mark.parametrize("joined", ["pi"], indirect=True)
def test_answer_refuses_a_process_list_the_sandbox_forbids(
    joined: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    read = Mock(side_effect=PermissionError(1, "Operation not permitted", "/bin/ps"))
    monkeypatch.setattr(attempt_readiness, "processes", read)
    assert main(["spore", "answer", joined.attempt, joined.challenge]) == 1
    assert "/bin/ps" in capsys.readouterr().err
    assert read.call_count == 1
    assert not attempt_readiness.update(joined.directory, joined.attempt, expire=False).answered


@pytest.mark.parametrize("joined", ["codex"], indirect=True)
def test_spore_answer_reports_expiration(
    joined: Worker, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: joined.deadline)
    assert joined.check().state == "failed"
    assert main(["spore", "answer", joined.attempt, joined.challenge]) == 1
    assert json.loads(capsys.readouterr().out) == {
        "state": "failed",
        "detail": "startup reply timed out",
        "session": joined.sid,
    }


@pytest.mark.parametrize("joined", ["pi"], indirect=True)
def test_spore_answer_requires_the_callers_session(
    joined: Worker, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["spore", "answer", joined.attempt, joined.challenge]
    response = tmp_path / "bin" / "callboard.who.json"
    original = response.read_text()
    response.write_text("[]")
    assert main(args) == 1
    assert "callboard who returned an invalid response" in capsys.readouterr().err
    response.write_text(json.dumps({**json.loads(original), "you_from": "CALLBOARD_AS"}))
    assert main(args) == 1
    assert "reply did not come from the joined session" in capsys.readouterr().err
    joined.confirmation = "confirmed"
    assert joined.check().state == "waiting"
    response.write_text(original)
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "ready"
