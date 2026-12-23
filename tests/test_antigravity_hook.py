import io
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import test_antigravity_startup as fixtures
from slimemold import antigravity_hook as hook
from slimemold.antigravity_startup import HOLD, STARTUP_FILE
from slimemold.clock_io import JSON
from test_antigravity_startup import Case, joined, snapshot

case = fixtures.case


def test_hook_ignores_unmanaged_native_events(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(STARTUP_FILE, raising=False)
    runtime = Mock()
    monkeypatch.setattr(hook, "runtime_python", runtime)
    hook.main()
    assert capsys.readouterr().out == ""
    runtime.assert_not_called()


def test_hook_outputs_role_and_filters_child_commands(
    case: Case, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    initial, slot = case.begin()
    event = case.event(initial)
    calls: list[tuple[tuple[str, ...], Mapping[str, str]]] = []

    def report(
        args: tuple[str, ...], env: Mapping[str, str], remaining: Callable[[], float]
    ) -> JSON:
        calls.append((args, env))
        assert 0 < remaining() <= 5
        return snapshot(event) if args[1] == "sessions" else joined()

    monkeypatch.setattr(hook, "runtime_python", Mock(return_value=Path("/fixture/bin/python")))
    monkeypatch.setattr(hook, "read_report", report)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(event).encode())))
    monkeypatch.setenv(STARTUP_FILE, str(slot))
    monkeypatch.setenv("HOME", str(case.home))
    monkeypatch.setenv("XDG_STATE_HOME", str(case.state))
    monkeypatch.setenv("FIXTURE_CREDENTIAL", "not for hook commands")
    hook.main()
    output = json.loads(capsys.readouterr().out)
    message = output["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Synthetic startup role" in message and f"{case.role.stem} joined" in message
    assert [args[1] for args, _ in calls] == ["sessions", "join"]
    assert [env["XDG_STATE_HOME"] for _, env in calls] == [str(case.state)] * 2
    assert all("FIXTURE_CREDENTIAL" not in env for _, env in calls)
    assert calls[1][1]["ANTIGRAVITY_CONVERSATION_ID"] == event["conversationId"]


def test_malformed_hook_input_consumes_assignment(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, slot = case.begin()
    env = {"HOME": str(case.home)}
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(b"{")))
    assert hook.run(slot, env) == HOLD
    assert list(case.home.iterdir()) == []
