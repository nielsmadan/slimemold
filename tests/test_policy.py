import os
from pathlib import Path

import pytest

from slimemold.service_policy import read_policy


def test_installed_policy_checks_file_and_directory_before_accepting_recipients(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "slimemold"
    directory.mkdir(mode=0o700)
    path = directory / "clock.toml"
    path.write_text('clock_recipients=["example"]')
    assert read_policy(tmp_path, os.getuid()) == frozenset({"example"})
    with pytest.raises(ValueError, match="protected"):
        read_policy(tmp_path, os.getuid() + 1)
    directory.chmod(0o777)
    with pytest.raises(ValueError, match="directory"):
        read_policy(tmp_path, os.getuid())
    directory.chmod(0o700)
    path.chmod(0o666)
    with pytest.raises(ValueError, match="regular file"):
        read_policy(tmp_path, os.getuid())
    path.chmod(0o600)
    path.write_text('clock_recipients=["invalid name"]')
    with pytest.raises(ValueError, match="clock_recipients"):
        read_policy(tmp_path, os.getuid())
    path.rename(directory / "other")
    path.symlink_to(directory / "other")
    with pytest.raises(OSError):
        read_policy(tmp_path, os.getuid())
