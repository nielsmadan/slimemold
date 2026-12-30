import json
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Never
from unittest.mock import Mock

import pytest

from slimemold.adapters.antigravity import antigravity_launch as launcher
from slimemold.adapters.antigravity import antigravity_startup as startup
from slimemold.adapters.antigravity.antigravity_origin import (
    ACK_FLAG,
    NS_PER_SECOND,
    ORIGIN_DEADLINE,
    ORIGIN_KEYS,
)
from slimemold.sessions.launcher import StartHeld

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
            "ANTIGRAVITY_HOME": str(site.app),
            "XDG_STATE_HOME": str(site.state),
            "XDG_CONFIG_HOME": "/private/config",
            "AC_ANTIGRAVITY_HOOK_PYTHON": str(site.python),
            "PRATFALL_RUN_LOG": str(
                site.state
                / "slimemold/clock/child-runs"
                / f"{site.role.stem}.{site.role.stem.removeprefix('spore-')}.jsonl"
            ),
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
    assert list(site.app.iterdir()) == [site.app / "catalog"]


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


@pytest.mark.parametrize("with_message", [False, True])
@pytest.mark.parametrize("with_settings", [False, True])
def test_permanent_agent_prepares_agent_file_settings_and_launch_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_message: bool,
    with_settings: bool,
) -> None:
    site = Site(tmp_path, monkeypatch)
    role = site.base / "prompts/lead-a.md"
    role.parent.mkdir(parents=True)
    role.write_text("Permanent agent role\n", encoding="utf-8")
    args = (
        (MODEL, EFFORT, str(role), "--prompt-interactive", MESSAGE)
        if with_message
        else (MODEL, EFFORT, str(role))
    )
    settings = {"enableTerminalSandbox": False} if with_settings else None
    handoff = launcher.prepare_antigravity(
        args,
        account_home=site.base,
        app_home=site.app,
        state_home=site.state,
        fleet_root=site.base / "catalog",
        hooklinesinker=site.hls,
        origin_env={},
        permanent_settings=settings,
    )

    def exec_native(program: str, argv: tuple[str, ...], env: Mapping[str, str]) -> Never:
        assert program == "agy"
        expected = ["agy", "--agent", "lead-a", "--model", MODEL, "--effort", EFFORT]
        if with_settings:
            expected.extend(["--settings", json.dumps(settings)])
        if with_message:
            expected.extend(["--prompt-interactive", MESSAGE])
        assert list(argv) == expected
        agent_md = site.app / ".gemini/config/agents/lead-a.md"
        assert agent_md.is_file()
        assert agent_md.read_text() == (
            "---\n"
            'name: "lead-a"\n'
            "description: Fleet agent lead-a\n"
            "subagent: false\n"
            "tools: [read_file, edit_file, write_file, run_command, search_web, schedule, "
            "send_message, manage_task, generate_image, define_subagent, invoke_subagent, "
            "manage_subagents]\n"
            "---\n\n"
            "Permanent agent role\n"
        )
        record = json.loads(Path(env[startup.STARTUP_FILE]).read_bytes())
        assert record["dispatched"] is False
        assert record["origin"] is None
        assert (record["initial_digest"] is not None) == with_message
        launches = list(
            (site.state / "slimemold/clock/launches").glob("lead-a.*.antigravity.*.json")
        )
        assert len(launches) == 1
        assert env["XDG_CONFIG_HOME"] == str(site.base / ".config")
        assert env["XDG_DATA_HOME"] == str(site.base / ".local/share")
        raise OSError("fixture exec failed")

    monkeypatch.setattr(os, "execvpe", exec_native)
    with pytest.raises(OSError, match="fixture exec failed"):
        launcher.exec_antigravity(handoff, args, env={})
    launches = list((site.state / "slimemold/clock/launches").glob("lead-a.*.antigravity.*.json"))
    assert len(launches) == 1
    assert json.loads(launches[0].read_text())["ended_at"] is not None


def test_permanent_agent_rejects_origin_and_worker_refuses_permanent_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path, monkeypatch)
    role = site.base / "prompts/lead-a.md"
    role.parent.mkdir(parents=True)
    role.write_text("Permanent agent role\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cannot take a dispatch origin"):
        launcher.prepare_antigravity(
            (MODEL, EFFORT, str(role)),
            account_home=site.base,
            app_home=site.app,
            state_home=site.state,
            fleet_root=site.base / "catalog",
            hooklinesinker=site.hls,
            origin_env=site.assignment,
        )
    with pytest.raises(ValueError, match="cannot be used for a dispatched worker"):
        launcher.prepare_antigravity(
            site.arguments,
            account_home=site.base,
            app_home=site.app,
            state_home=site.state,
            fleet_root=site.base / "catalog",
            hooklinesinker=site.hls,
            origin_env=site.assignment,
            permanent_settings={"enableTerminalSandbox": False},
        )
    with pytest.raises(
        ValueError, match="effort 'low' does not match model 'gemini-4-hydrogen-medium'"
    ):
        launcher.prepare_antigravity(
            ("gemini-4-hydrogen-medium", "low", str(role)),
            account_home=site.base,
            app_home=site.app,
            state_home=site.state,
            fleet_root=site.base / "catalog",
            hooklinesinker=site.hls,
            origin_env={},
        )
    with pytest.raises(ValueError, match="without acknowledgement"):
        launcher.prepare_antigravity(
            (MODEL, EFFORT, str(role), ACK_FLAG),
            account_home=site.base,
            app_home=site.app,
            state_home=site.state,
            fleet_root=site.base / "catalog",
            hooklinesinker=site.hls,
            origin_env={},
        )
    bad_role = site.base / "prompts/_bad.md"
    bad_role.write_text("Bad name\n", encoding="utf-8")
    with pytest.raises(ValueError, match="valid permanent Antigravity agent role"):
        launcher.prepare_antigravity(
            (MODEL, EFFORT, str(bad_role)),
            account_home=site.base,
            app_home=site.app,
            state_home=site.state,
            fleet_root=site.base / "catalog",
            hooklinesinker=site.hls,
            origin_env={},
        )


def test_permanent_agent_starts_when_launch_record_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    site = Site(tmp_path, monkeypatch)
    role = site.base / "prompts/lead-a.md"
    role.parent.mkdir(parents=True)
    role.write_text("Permanent agent role\n", encoding="utf-8")
    args = (MODEL, EFFORT, str(role))
    handoff = launcher.prepare_antigravity(
        args,
        account_home=site.base,
        app_home=site.app,
        state_home=site.state,
        fleet_root=site.base / "catalog",
        hooklinesinker=site.hls,
        origin_env={},
    )
    monkeypatch.setattr(launcher, "started", Mock(side_effect=OSError("disk full")))
    monkeypatch.setattr(os, "execvpe", Mock(side_effect=OSError("fixture exec failed")))
    with pytest.raises(OSError, match="fixture exec failed"):
        launcher.exec_antigravity(handoff, args, env={})
    assert "could not record launch: disk full" in capsys.readouterr().err


def test_permanent_agent_quotes_numeric_name_in_agent_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path, monkeypatch)
    role = site.base / "prompts/123.md"
    role.parent.mkdir(parents=True)
    role.write_text("Numeric role\n", encoding="utf-8")
    args = (MODEL, EFFORT, str(role))
    handoff = launcher.prepare_antigravity(
        args,
        account_home=site.base,
        app_home=site.app,
        state_home=site.state,
        fleet_root=site.base / "catalog",
        hooklinesinker=site.hls,
        origin_env={},
    )
    monkeypatch.setattr(os, "execvpe", Mock(side_effect=OSError("fixture exec failed")))
    with pytest.raises(OSError, match="fixture exec failed"):
        launcher.exec_antigravity(handoff, args, env={})
    text = (site.app / ".gemini/config/agents/123.md").read_text()
    assert text.startswith('---\nname: "123"\n')


@pytest.mark.parametrize("permanent", [False, True])
def test_paths_below_the_fleet_root_work_from_the_antigravity_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, permanent: bool
) -> None:
    site = Site(tmp_path, monkeypatch)
    notes = site.base / "catalog/state/notes.md"
    notes.parent.mkdir(parents=True)
    notes.write_text("fixture notes")
    if permanent:
        role = site.base / "prompts/lead-a.md"
        role.parent.mkdir()
        role.write_text("Permanent agent role")
        args: tuple[str, ...] = (MODEL, EFFORT, str(role))
    else:
        args = site.arguments
    shell = Mock(side_effect=OSError("fixture exec failed"))
    monkeypatch.setattr(os, "execvpe", shell)
    for _ in range(2):
        handoff = site.prepare(args, {} if permanent else site.assignment)
        with pytest.raises(OSError, match="fixture exec failed"):
            launcher.exec_antigravity(handoff, args, env={})
        home = Path(shell.call_args.args[2]["HOME"])
        assert (home / "catalog/state/notes.md").read_text() == "fixture notes"


@pytest.mark.parametrize("taken", ["folder", "file", "other link", "broken link"])
def test_whatever_is_in_the_place_of_the_link_stays(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], taken: str
) -> None:
    root, app, other = tmp_path / "catalog", tmp_path / "native", tmp_path / "other"
    for folder in (root, app, other):
        folder.mkdir()
    place = app / "catalog"
    match taken:
        case "folder":
            place.mkdir()
        case "file":
            place.write_text("kept")
        case "other link":
            place.symlink_to(other)
        case _:
            place.symlink_to(tmp_path / "gone")

    def situation() -> tuple[int, int, int, str | bytes | list[str]]:
        info = place.lstat()
        body: str | bytes | list[str]
        if stat.S_ISLNK(info.st_mode):
            body = os.readlink(place)
        elif stat.S_ISREG(info.st_mode):
            body = place.read_bytes()
        else:
            body = sorted(os.listdir(place))
        return (info.st_dev, info.st_ino, info.st_mode, body)

    before = situation()
    launcher.link_fleet_root(app, root)
    assert situation() == before
    assert f"no link {place} to {root}: something else is in its place" in capsys.readouterr().err


def test_a_home_that_takes_no_link_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher.link_fleet_root(tmp_path / "missing", tmp_path / "catalog")
    assert "No such file or directory" in capsys.readouterr().err
