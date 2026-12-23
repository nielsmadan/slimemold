import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Never
from unittest.mock import Mock

import pytest

from slimemold import antigravity_launch as launcher
from slimemold import antigravity_startup as startup
from slimemold.antigravity_origin import ACK_FLAG, NS_PER_SECOND, ORIGIN_DEADLINE, ORIGIN_KEYS
from slimemold.launcher import StartHeld

ATTEMPT = "a" * 32
MODEL = "example-fast"
EFFORT = "medium"
MESSAGE = "literal; $(exit 4)\nsecond line"


class Site:
    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base = base.resolve()
        self.python = self.base / "runtime/bin/python"
        self.app = self.base / "native"
        self.app.mkdir(mode=0o700)
        self.state = self.base / "state"
        self.hls = self.base / "hooklinesinker"
        self.hls.touch(mode=0o700)
        self.role = self.base / "spores/revision" / f"spore-{ATTEMPT}.md"
        self.role.parent.mkdir(parents=True)
        self.role.write_text("Fixture role")
        self.destination = self.state / "slimemold/clock/attempt-origins" / f"{ATTEMPT}.json"
        self.destination.parent.mkdir(mode=0o700, parents=True)
        self.assignment = dict(
            zip(ORIGIN_KEYS, (ATTEMPT, ATTEMPT, self.role.stem, str(self.destination)), strict=True)
        )
        self.runtime = Mock(return_value=self.python)
        self.policy = Mock()
        monkeypatch.setattr(launcher, "runtime_python", self.runtime)
        monkeypatch.setattr(launcher, "check_start", self.policy)
        self.arguments = (MODEL, EFFORT, str(self.role), "--", MESSAGE)

    def prepare(self, args: tuple[str, ...], origin_env: Mapping[str, str]) -> str:
        return launcher.prepare_antigravity(
            args,
            account_home=self.base,
            app_home=self.app,
            state_home=self.state,
            fleet_root=self.base / "catalog",
            hooklinesinker=self.hls,
            origin_env=origin_env,
        )


@pytest.mark.parametrize("managed", [False, True])
def test_prepare_and_exec_isolate_original_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: bool
) -> None:
    site = Site(tmp_path, monkeypatch)
    handoff = site.prepare(site.arguments, site.assignment if managed else {})
    site.policy.assert_called_once_with(site.python, site.base)
    injected = {
        "HOME": "/bad-home",
        "XDG_STATE_HOME": "/bad-state",
        "XDG_CONFIG_HOME": "/private/config",
        "AC_ANTIGRAVITY_HOOK_PYTHON": str(site.python),
        ORIGIN_DEADLINE: "1",
        "ANTIGRAVITY_CONVERSATION_ID": "stale-conversation",
        **dict.fromkeys(ORIGIN_KEYS, "injected"),
        startup.STARTUP_FILE: "/wrong-slot",
    }

    def exec_native(program: str, args: tuple[str, ...], env: Mapping[str, str]) -> Never:
        assert program == "agy"
        assert env == {
            "HOME": str(site.app),
            "XDG_STATE_HOME": str(site.state),
            "XDG_CONFIG_HOME": "/private/config",
            "AC_ANTIGRAVITY_HOOK_PYTHON": str(site.python),
            startup.STARTUP_FILE: env[startup.STARTUP_FILE],
        }
        assert args[:-1] == ("agy", "--model", MODEL, "--effort", EFFORT, "--prompt-interactive")
        assert args[-1].endswith(MESSAGE)
        record = json.loads(Path(env[startup.STARTUP_FILE]).read_bytes())
        assert record["role_path"] == str(site.role)
        assert record["hooklinesinker"] == str(site.hls)
        assert record["origin"] == (
            {"file": str(site.destination), "directory_id": json.loads(handoff)["origin_id"]}
            if managed
            else None
        )
        raise OSError("fixture exec failed")

    monkeypatch.setattr(os, "execvpe", exec_native)
    with pytest.raises(OSError, match="fixture exec failed"):
        launcher.exec_antigravity(handoff, site.arguments, env=injected)
    assert site.policy.call_count == 1
    assert list(site.app.iterdir()) == []


@pytest.mark.parametrize("case", ["runtime", "args", "directory", "home", "expired"])
def test_injected_stage_refuses_changed_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    site = Site(tmp_path, monkeypatch)
    args: tuple[str, ...] = site.arguments
    assignment = site.assignment
    if case == "expired":
        args = (*args[:3], ACK_FLAG, *args[3:])
        assignment = {**assignment, ORIGIN_DEADLINE: "2000000000"}
    handoff = site.prepare(args, assignment)
    match case:
        case "runtime":
            site.runtime.return_value = site.base / "different/bin/python"
        case "args":
            args = (*args[:-1], "replacement task")
        case "directory":
            site.destination.parent.rename(site.destination.parent.with_name("prior-directory"))
            site.destination.parent.mkdir(mode=0o700)
        case "home":
            site.app.rename(site.app.with_name("prior-home"))
            site.app.mkdir(mode=0o700)
        case "expired":
            monkeypatch.setattr("time.time_ns", lambda: 2_000_000_000_000_000_000)
    with pytest.raises(ValueError, match=r"changed|deadline expired"):
        launcher.exec_antigravity(handoff, args, env={})
    assert list(site.app.iterdir()) == []


def test_policy_hold_precedes_prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site = Site(tmp_path, monkeypatch)
    site.policy.side_effect = StartHeld("paused", "fixture hold")
    with pytest.raises(StartHeld, match="fixture hold") as exc:
        site.prepare((), site.assignment)
    assert exc.value.exit_code == 75
    assert list(site.app.iterdir()) == []


@pytest.mark.parametrize(
    "tail",
    [("--resume", "original"), ("--", ""), ("--", "bad\0message"), (ACK_FLAG, "--", MESSAGE)],
)
def test_launch_rejects_non_dispatch_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tail: tuple[str, ...]
) -> None:
    site = Site(tmp_path, monkeypatch)
    with pytest.raises(
        ValueError, match=r"dispatched Antigravity role|requires its assigned origin"
    ):
        site.prepare((*site.arguments[:3], *tail), {})


def test_original_monotonic_cap_includes_injection_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path, monkeypatch)
    wall, monotonic = 100, 100
    monkeypatch.setattr("time.time_ns", lambda: wall * NS_PER_SECOND)
    monkeypatch.setattr("time.monotonic_ns", lambda: monotonic * NS_PER_SECOND)
    args = (*site.arguments[:3], ACK_FLAG, *site.arguments[3:])
    handoff = site.prepare(args, {**site.assignment, ORIGIN_DEADLINE: "105"})
    wall, monotonic = 90, 106
    monkeypatch.setattr(
        launcher, "prepare_startup", Mock(side_effect=AssertionError("deadline extended"))
    )
    with pytest.raises(ValueError, match="deadline expired"):
        launcher.exec_antigravity(handoff, args, env={})
    assert list(site.app.iterdir()) == []


def test_ack_deadline_cannot_be_supplied_without_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path, monkeypatch)
    with pytest.raises(
        ValueError, match="acknowledgement requires its assigned origin and deadline"
    ):
        site.prepare(site.arguments, {**site.assignment, ORIGIN_DEADLINE: "2000000000"})
    assert list(site.app.iterdir()) == []


def test_account_home_cannot_be_the_native_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path, monkeypatch)
    site.base.chmod(0o700)
    site.app = site.base
    with pytest.raises(ValueError, match="separate from the account home"):
        site.prepare(site.arguments, site.assignment)
