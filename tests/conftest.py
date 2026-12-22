import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from dispatch_fixture import Worker
from pty_driver import Driver
from slimemold import service_policy
from slimemold.launch_records import AGENT, LAUNCH


@pytest.fixture(autouse=True)
def clear_launch_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(AGENT, raising=False)
    monkeypatch.delenv(LAUNCH, raising=False)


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
