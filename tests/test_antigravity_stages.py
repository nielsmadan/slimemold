import os
import struct
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Never
from unittest.mock import Mock

import pytest

from slimemold import antigravity_launch as launcher
from slimemold import antigravity_stages as stages
from slimemold import origin_observer as observer
from slimemold.antigravity_origin import ACK_FLAG, ORIGIN_DEADLINE, ORIGIN_KEYS
from slimemold.launcher import StartHeld

ATTEMPT = "a" * 32
MESSAGE = 'literal; $(exit 4)\nsecond line -- "quoted"'
PREFIX = ("/fixture/inject", "--", "")


class Executed(Exception):
    pass


class Site:
    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base = base.resolve()
        self.python = self.base / "runtime/bin/python"
        self.source = self.base / "wrapper.py"
        self.source.touch()
        app = self.base / "native home"
        app.mkdir(mode=0o700)
        hooklinesinker = self.base / "hooklinesinker"
        hooklinesinker.touch(mode=0o700)
        self.role = self.base / "spores/revision" / f"spore-{ATTEMPT}.md"
        self.role.parent.mkdir(parents=True)
        self.role.write_text("Fixture role")
        state = self.base / "state"
        destination = state / "slimemold/clock/attempt-origins" / f"{ATTEMPT}.json"
        destination.parent.mkdir(mode=0o700, parents=True)
        self.env = dict(
            zip(ORIGIN_KEYS, (ATTEMPT, ATTEMPT, self.role.stem, str(destination)), strict=True)
        ) | {ORIGIN_DEADLINE: "4000000000"}
        self.args: tuple[str, ...] = (
            "example-fast",
            "medium",
            str(self.role),
            ACK_FLAG,
            "--",
            MESSAGE,
        )
        self.paths = stages.Installation(
            account_home=self.base,
            app_home=app,
            config_home=self.base / "config",
            data_home=self.base / "data",
            state_home=state,
            fleet_root=self.base / "catalog",
            hooklinesinker=hooklinesinker,
        )
        self.installation = Mock(return_value=self.paths)
        self.injector = Mock(return_value=(PREFIX, {"INJECTOR": "environment"}))
        self.child_env = Mock(return_value={"CHILD": "environment"})
        self.policy = Mock()
        self.command: tuple[str, ...] = ()
        self.injector_env: Mapping[str, str] = {}
        monkeypatch.setattr(stages, "runtime_python", Mock(return_value=self.python))
        monkeypatch.setattr(launcher, "runtime_python", Mock(return_value=self.python))
        monkeypatch.setattr(launcher, "check_start", self.policy)
        monkeypatch.setattr(os, "execve", self.execve)

    def execve(self, program: str, argv: tuple[str, ...], env: Mapping[str, str]) -> Never:
        assert program == argv[0]
        self.command, self.injector_env = argv, env
        raise Executed

    def run(self, params: Sequence[str], env: Mapping[str, str] | None = None) -> None:
        stages.run_antigravity(
            params,
            self.env if env is None else env,
            source=self.source,
            installation=self.installation,
            injector=self.injector,
            child_env=self.child_env,
        )

    def prepare(self, env: Mapping[str, str] | None = None) -> tuple[str, ...]:
        with pytest.raises(Executed):
            self.run((stages.PREPARE_MARKER, *self.args), env)
        assert self.command[: len(PREFIX)] == PREFIX
        return self.command[len(PREFIX) :]


def procargs(command: Sequence[str]) -> bytes:
    fields = b"".join(os.fsencode(value) + b"\0" for value in command)
    return struct.pack("=i", len(command)) + b"/fixture/python\0\0" + fields


@pytest.mark.parametrize(
    ("terminal", "expected"),
    [
        ({"TMUX": "/fixture/tmux,1,0", "TMUX_PANE": "%2"}, ("/fixture/tmux,1,0", "%2")),
        ({"TMUX": "/fixture/tmux,1,0"}, ("", "")),
        ({"TMUX_PANE": "%2"}, ("", "")),
        ({"TMUX": "", "TMUX_PANE": "%2"}, ("", "")),
        ({}, ("", "")),
    ],
)
def test_prepare_stage_builds_the_observed_vector_and_injected_stage_reads_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal: dict[str, str],
    expected: tuple[str, str],
) -> None:
    site = Site(tmp_path, monkeypatch)
    command = site.prepare({**site.env, **terminal})

    site.policy.assert_called_once_with(site.python, site.base)
    site.injector.assert_called_once_with(site.paths)
    assert site.injector_env == {"INJECTOR": "environment"}
    handoff = command[14]
    assert command == (
        str(site.python),
        "-I",
        "-B",
        str(site.source),
        "--fleet-core-injected",
        "antigravity",
        str(site.base / "runtime"),
        *expected,
        str(site.base),
        str(site.base / "native home"),
        str(site.base / "config"),
        str(site.base / "data"),
        str(site.base / "state"),
        handoff,
        *site.args,
    )
    observed = observer.injected_arguments(procargs(command))
    launch = ("fleet-antigravity", *site.args[:3], "--", MESSAGE)
    assert observer.matches_injected_stage(observed, site.source, launch)

    exec_native = Mock(side_effect=Executed)
    monkeypatch.setattr(stages, "exec_antigravity", exec_native)
    with pytest.raises(Executed):
        site.run(command[4:])

    exec_native.assert_called_once_with(handoff, site.args, env={"CHILD": "environment"})
    site.child_env.assert_called_once_with(
        stages.InjectedStage(
            python=site.python,
            account_home=site.base,
            app_home=site.base / "native home",
            config_home=site.base / "config",
            data_home=site.base / "data",
            terminal_env=dict(zip(("TMUX", "TMUX_PANE"), expected, strict=True))
            if all(expected)
            else {},
        )
    )
    site.installation.assert_called_once_with()
    site.injector.assert_called_once()


def test_injected_stage_execs_the_native_command_from_its_own_vector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path, monkeypatch)
    env = {key: value for key, value in site.env.items() if key != ORIGIN_DEADLINE}
    site.args = (*site.args[:3], *site.args[4:])
    command = site.prepare(env)
    exec_native = Mock(side_effect=Executed)
    monkeypatch.setattr(os, "execvpe", exec_native)
    with pytest.raises(Executed):
        site.run(command[4:])
    program, argv, child = exec_native.call_args.args
    assert program == "agy"
    assert argv[-1].endswith(MESSAGE)
    assert child["CHILD"] == "environment"
    assert child["HOME"] == str(site.base / "native home")


def test_policy_hold_never_reaches_the_injector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path, monkeypatch)
    site.policy.side_effect = StartHeld("paused", "fixture hold")
    with pytest.raises(StartHeld, match="fixture hold"):
        site.run((stages.PREPARE_MARKER, *site.args))
    site.injector.assert_not_called()
    assert site.command == ()


@pytest.mark.parametrize("marker", ["--fleet-core-prepare", "--fleet-core-injected"])
def test_private_marker_among_public_arguments_is_refused_before_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    site = Site(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="dispatched Antigravity role"):
        site.run((stages.PREPARE_MARKER, marker, *site.args))
    site.injector.assert_not_called()


@pytest.mark.parametrize(
    "field", ["account_home", "app_home", "config_home", "data_home", "state_home"]
)
def test_relative_installation_path_is_refused_before_the_policy_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    site = Site(tmp_path, monkeypatch)
    site.installation.return_value = replace(site.paths, **{field: Path("relative")})
    with pytest.raises(ValueError, match="absolute Antigravity installation paths"):
        site.run((stages.PREPARE_MARKER, *site.args))
    site.policy.assert_not_called()
    site.injector.assert_not_called()


@pytest.mark.parametrize(
    "params",
    [
        (),
        ("example-fast", "medium"),
        ("--fleet-injected", "antigravity"),
        ("--fleet-core-other",),
    ],
)
def test_unknown_stage_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, params: tuple[str, ...]
) -> None:
    site = Site(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="private Antigravity launch stage"):
        site.run(params)
    site.installation.assert_not_called()
    site.child_env.assert_not_called()


@pytest.mark.parametrize(
    ("index", "value", "message"),
    [
        (None, None, "invalid Antigravity injected stage"),
        (1, "codex", "invalid Antigravity injected stage"),
        (2, "/other/runtime", "invalid Antigravity injected stage"),
        (5, "account", "absolute Antigravity injected stage paths"),
        (6, "app", "absolute Antigravity injected stage paths"),
        (7, "config", "absolute Antigravity injected stage paths"),
        (8, "", "absolute Antigravity injected stage paths"),
        (9, "state", "absolute Antigravity injected stage paths"),
    ],
)
def test_invalid_injected_stage_is_refused_before_the_child_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    index: int | None,
    value: str | None,
    message: str,
) -> None:
    site = Site(tmp_path, monkeypatch)
    params = list(site.prepare()[4:])
    if index is None or value is None:
        params = params[:10]
    else:
        params[index] = value
    monkeypatch.setattr(stages, "exec_antigravity", Mock(side_effect=Executed))
    with pytest.raises(ValueError, match=message):
        site.run(params)
    site.child_env.assert_not_called()


@pytest.mark.parametrize("source", ["relative", "link"])
def test_unresolved_wrapper_source_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    site = Site(tmp_path, monkeypatch)
    link = site.base / "alias.py"
    link.symlink_to(site.source)
    site.source = link if source == "link" else Path("pyproject.toml")
    with pytest.raises(ValueError, match="resolved Antigravity wrapper source"):
        site.run((stages.PREPARE_MARKER, *site.args))
    site.installation.assert_not_called()
