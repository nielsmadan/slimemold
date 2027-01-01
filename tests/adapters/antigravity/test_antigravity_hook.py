import io
import json
import os
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from adapters.antigravity import test_antigravity_startup as fixtures
from adapters.antigravity.test_antigravity_startup import Case, joined, snapshot
from slimemold.adapters.antigravity import antigravity_hook as hook
from slimemold.adapters.antigravity import antigravity_startup as startup
from slimemold.adapters.antigravity.antigravity_startup import (
    CLAIM_HOLD,
    HOLD,
    HOOK_PYTHON,
    STARTUP_FILE,
)
from slimemold.scheduler.clock_io import JSON
from slimemold.sessions.launcher import StartHeld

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


def test_hook_moves_to_the_interpreter_pinned_at_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    executed = Mock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr(os, "execve", executed)
    monkeypatch.setenv(STARTUP_FILE, "/fixture/slot")
    monkeypatch.setenv(HOOK_PYTHON, "/fixture/v1/bin/python")
    with pytest.raises(KeyboardInterrupt):
        hook.main()
    program, argv, env = executed.call_args.args
    assert program == "/fixture/v1/bin/python"
    assert argv == (program, "-I", "-m", "slimemold.antigravity_hook")
    assert env[STARTUP_FILE] == "/fixture/slot"
    assert HOOK_PYTHON not in env


def test_hook_holds_the_worker_when_the_pinned_runtime_is_gone(
    case: Case, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    initial, slot = case.begin()
    event = case.event(initial)
    monkeypatch.setenv(STARTUP_FILE, str(slot))
    monkeypatch.setenv("HOME", str(case.home))
    monkeypatch.setenv(HOOK_PYTHON, str(case.home / "removed/bin/python"))
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(json.dumps(event).encode())))
    hook.main()
    [step] = json.loads(capsys.readouterr().out)["injectSteps"]
    assert step["systemMessage"]["systemMessage"] == (
        f"{HOLD} Reason: startup runtime is unavailable or not isolated."
    )
    assert not slot.exists()


def test_hook_holds_the_worker_without_callboard(
    case: Case, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    initial, slot = case.begin()
    event = case.event(initial)

    def report(args: tuple[str, ...], env: Mapping[str, str], _: Callable[[], float]) -> JSON:
        if args[0] == "callboard":
            raise FileNotFoundError(args[0])
        return snapshot(event)

    monkeypatch.setattr(hook, "runtime_python", Mock(return_value=Path("/fixture/bin/python")))
    monkeypatch.setattr(hook, "read_report", report)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(event).encode())))
    monkeypatch.setenv(STARTUP_FILE, str(slot))
    monkeypatch.setenv("HOME", str(case.home))
    monkeypatch.setenv("XDG_STATE_HOME", str(case.state))
    hook.main()
    [step] = json.loads(capsys.readouterr().out)["injectSteps"]
    assert step["systemMessage"]["systemMessage"] == (
        f"{CLAIM_HOLD} Reason: Callboard claim was not confirmed."
    )
    assert not slot.exists()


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
    monkeypatch.setattr(hook, "runtime_python", Mock(return_value=Path("/fixture/bin/python")))
    assert hook.run(slot, env) == f"{HOLD} Reason: startup event did not match the handoff."
    assert list(case.home.iterdir()) == []


def test_failed_hook_runtime_does_not_spend_child_slot_but_consumes_root(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    initial, slot = case.begin()
    root = case.event(initial)
    child = {**root, "conversationId": fixtures.LATER}
    env = {"HOME": str(case.home)}
    check = Mock(side_effect=StartHeld("unavailable", "not isolated"))
    report = Mock()
    monkeypatch.setattr(hook, "runtime_python", check)
    monkeypatch.setattr(hook, "read_report", report)
    monkeypatch.setattr(hook, "read_event", lambda: child)
    assert hook.run(slot, env) is None
    check.assert_not_called()
    assert slot.is_file()
    monkeypatch.setattr(hook, "read_event", lambda: root)
    assert hook.run(slot, env) == (
        f"{HOLD} Reason: startup runtime is unavailable or not isolated."
    )
    check.assert_called_once()
    assert list(case.home.iterdir()) == []
    check.side_effect = None
    assert hook.run(slot, env) == f"{HOLD} Reason: startup handoff could not be read."
    report.assert_not_called()


def test_permanent_hook_holds_without_dispatcher_message(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    role = case.home.parent / "prompts/lead-a.md"
    role.parent.mkdir(parents=True, exist_ok=True)
    role.write_text("Permanent role", encoding="utf-8")
    _, slot = startup.prepare_startup(
        startup.StartupPaths(role, case.home, case.fleet, fixtures.HLS),
        None,
        None,
        dispatched=False,
    )
    monkeypatch.setattr(hook, "read_event", lambda: case.event("hi"))
    assert hook.run(slot, {}) == f"{startup.PERMANENT_HOLD} Reason: home is missing."
    monkeypatch.setattr(
        hook, "runtime_python", Mock(side_effect=StartHeld("unavailable", "not isolated"))
    )
    assert hook.run(slot, {"HOME": str(case.home)}) == (
        f"{startup.PERMANENT_HOLD} Reason: startup runtime is unavailable or not isolated."
    )


def test_permanent_hook_caps_whoami_timeout_to_remaining_window(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    role = case.home.parent / "prompts/lead-a.md"
    role.parent.mkdir(parents=True, exist_ok=True)
    role.write_text("Permanent role", encoding="utf-8")
    _, slot = startup.prepare_startup(
        startup.StartupPaths(role, case.home, case.fleet, fixtures.HLS),
        None,
        None,
        dispatched=False,
    )
    event = case.event("hi")
    now = 100.0
    whoami_budgets: list[float] = []

    def fake_monotonic() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def fake_read_report(
        args: tuple[str, ...], _env: Mapping[str, str], remaining: Callable[[], float]
    ) -> JSON:
        nonlocal now
        if args[0] == str(fixtures.HLS):
            return snapshot(event)
        if args[:2] == ("bellhop", "whoami"):
            whoami_budgets.append(remaining())
            now += 4.0
            return {"session": {"agent": None}}
        raise AssertionError(f"unexpected call: {args}")

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(hook, "runtime_python", Mock(return_value=Path("/fixture/bin/python")))
    monkeypatch.setattr(hook, "read_event", lambda: event)
    monkeypatch.setattr(hook, "read_report", fake_read_report)
    monkeypatch.setattr(time, "sleep", fake_sleep)

    assert (
        hook.run(slot, {"HOME": str(case.home), "XDG_STATE_HOME": str(case.state)})
        == f"{startup.PERMANENT_CLAIM_HOLD} Reason: agent name was not confirmed before timeout."
    )
    assert len(whoami_budgets) == 2
    assert whoami_budgets[0] == pytest.approx(5.0)
    assert whoami_budgets[1] == pytest.approx(1.75)
