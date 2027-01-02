import os
import re
import shlex
import subprocess
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from fixtures.dispatch_fixture import Worker
from fixtures.pty_driver import Driver
from slimemold.adapters.antigravity.antigravity_startup import HOOK_PYTHON, STARTUP_FILE
from slimemold.commands import poll as _cmd_poll
from slimemold.config import clock_install, clock_service, service_policy
from slimemold.providers import bellhop_reason
from slimemold.reviews import github
from slimemold.runtime.launch_records import AGENT, LAUNCH

REAL_TOOLS = (
    "agy",
    "bellhop",
    "cadet",
    "callboard",
    "claude",
    "codex",
    "gh",
    "hooklinesinker",
    "pi",
    "rl",
    "stagedoor",
)


def assert_uncalled(calls: Path) -> None:
    assert calls.read_text() == "", "the test called a tool installed on this machine"


@pytest.fixture(scope="session")
def refusing_tools(tmp_path_factory: pytest.TempPathFactory) -> Path:
    tools = tmp_path_factory.mktemp("refusing-tools")
    calls = tools / "calls.log"
    for name in REAL_TOOLS:
        script = tools / name
        script.write_text(f'#!/bin/sh\necho {name} "$1" >> {shlex.quote(str(calls))}\nexit 97\n')
        script.chmod(0o755)
    return calls


# Must start before monkeypatch does, so that it ends after a test's patches are undone.
@pytest.fixture(autouse=True)
def no_real_tools(refusing_tools: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    refusing_tools.write_text("")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", f"{refusing_tools.parent}{os.pathsep}{os.environ['PATH']}")
        patch.setenv("HOME", str(tmp_path_factory.getbasetemp() / f"home-{uuid4().hex}"))
        for name in (
            "SLIMEMOLD_ALERT_COMMAND",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_STATE_HOME",
        ):
            patch.delenv(name, raising=False)
        yield
    assert_uncalled(refusing_tools)


@pytest.fixture(autouse=True)
def clear_launch_metadata(no_real_tools: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(AGENT, raising=False)
    monkeypatch.delenv(LAUNCH, raising=False)
    monkeypatch.delenv(HOOK_PYTHON, raising=False)
    monkeypatch.delenv(STARTUP_FILE, raising=False)


@pytest.fixture(autouse=True)
def no_installed_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing_policy() -> service_policy.ClockPolicy:
        raise FileNotFoundError("clock.toml")

    monkeypatch.setattr(service_policy, "installed_policy", missing_policy)
    monkeypatch.setattr(service_policy, "installed_cleanup_monitor", lambda: None)
    monkeypatch.setattr(service_policy, "installed_restart_callers", frozenset)
    missing_root = tmp_path / "uninstalled"
    monkeypatch.setattr(clock_service, "SERVICE_CONFIG", missing_root / "clock-service.toml")
    monkeypatch.setattr(clock_install, "SYSTEM_AGENTS", missing_root / "LaunchAgents")


@pytest.fixture(autouse=True)
def no_review_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_cmd_poll, "review_requests", lambda reviewer, token: github.Requests(()))
    monkeypatch.setattr(
        _cmd_poll, "fetch_workflow_runs", lambda slug, branch, token: github.WorkflowRuns(())
    )
    monkeypatch.setattr(_cmd_poll, "fetch_tag_pass", lambda slug, failed, token, get: None)


@pytest.fixture(autouse=True)
def bellhop_without_reasons() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(bellhop_reason, "supported", lambda: False)
        yield


@pytest.fixture
def driven() -> Iterator[list[Driver]]:
    made: list[Driver] = []
    yield made
    for driver in made:
        driver.close()


@pytest.fixture
def marker_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path.resolve() / "watchdog"
    directory.mkdir()
    ancestors = frozenset(directory.parents)

    def ancestor_permissions(path: Path) -> os.stat_result:
        attrs = os.lstat(path)
        if path in ancestors:
            return os.stat_result(
                (
                    attrs.st_mode & ~0o022,
                    attrs.st_ino,
                    attrs.st_dev,
                    attrs.st_nlink,
                    os.getuid() + 2_000_000,
                    *tuple(attrs)[5:],
                )
            )
        return attrs

    monkeypatch.setattr(service_policy, "lstat", ancestor_permissions)
    monkeypatch.setattr(service_policy, "getuid", lambda: os.getuid() + 1_000_000)
    monkeypatch.setattr(service_policy, "access", lambda path, mode: False)
    return directory


@pytest.fixture(params=["pi", "codex", "claude"])
def worker(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Worker:
    return Worker(tmp_path, request.param, monkeypatch)


_UNREAPED_RE = re.compile(r"subprocess (\d+) is still running")
_POPEN_CREATORS: dict[int, tuple[str, str]] = {}
_CURRENT_TEST = "<none>"
_ORIG_POPEN_INIT: Any = subprocess.Popen.__init__


def _record_popen_init(self: subprocess.Popen[Any], *args: Any, **kwargs: Any) -> None:
    _ORIG_POPEN_INIT(self, *args, **kwargs)
    _POPEN_CREATORS[self.pid] = (_CURRENT_TEST, repr(self.args)[:160])


subprocess.Popen.__init__ = _record_popen_init  # type: ignore[method-assign]


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    global _CURRENT_TEST  # noqa: PLW0603
    _CURRENT_TEST = item.nodeid


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[object]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.failed and (match := _UNREAPED_RE.search(report.longreprtext)):
        pid = int(match.group(1))
        if (creator := _POPEN_CREATORS.get(pid)) is not None:
            report.sections.append(
                ("unreaped subprocess", f"pid {pid} was created in {creator[0]}: {creator[1]}")
            )
    return report
