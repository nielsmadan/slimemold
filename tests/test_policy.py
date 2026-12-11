import os
import stat
from pathlib import Path

import pytest

from slimemold import service_policy
from slimemold.service_policy import ClockPolicy, pause_decision, read_policy


def test_installed_policy_checks_file_and_directory_before_accepting_recipients(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "slimemold"
    directory.mkdir(mode=0o700)
    path = directory / "clock.toml"
    path.write_text('clock_recipients=["example"]')
    assert read_policy(tmp_path, os.getuid()) == ClockPolicy(frozenset({"example"}))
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


@pytest.mark.parametrize("setting", ['"relative"', '"/"', '"/absolute/.."', "true", '"\\u0000"'])
def test_invalid_marker_paths_are_refused(tmp_path: Path, setting: str) -> None:
    directory = tmp_path / "slimemold"
    directory.mkdir(mode=0o700)
    (directory / "clock.toml").write_text(
        f'clock_recipients = ["example"]\npause_marker = {setting}'
    )
    with pytest.raises(ValueError, match="absolute file path"):
        read_policy(tmp_path, os.getuid())


def test_unknown_policy_keys_are_refused(tmp_path: Path) -> None:
    directory = tmp_path / "slimemold"
    directory.mkdir(mode=0o700)
    (directory / "clock.toml").write_text('clock_recipients = ["example"]\nmarker = "/ignored"')
    with pytest.raises(ValueError, match="unknown clock policy keys: marker"):
        read_policy(tmp_path, os.getuid())


def test_a_marker_need_not_be_a_readable_regular_file(marker_dir: Path) -> None:
    marker = marker_dir / "paused"
    os.mkfifo(marker, mode=0)
    outcome = pause_decision(marker)
    assert (outcome.decision, outcome.reason) == ("paused", "pause marker present")


def test_a_nondirectory_marker_parent_holds_work(marker_dir: Path) -> None:
    (marker_dir / "file").touch()
    outcome = pause_decision(marker_dir / "file/paused")
    assert outcome.decision == "unavailable"
    assert "is not a directory" in outcome.reason


def test_a_marker_under_a_shared_writable_ancestor_holds_work(marker_dir: Path) -> None:
    unsafe = marker_dir / "unsafe"
    protected = unsafe / "protected"
    protected.mkdir(parents=True)
    unsafe.chmod(0o777)
    outcome = pause_decision(protected / "paused")
    assert outcome.decision == "unavailable"
    assert f"{unsafe} is not protected" in outcome.reason


def test_a_directory_owned_by_the_shared_user_is_not_trusted_even_if_read_only(
    marker_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_policy, "getuid", os.getuid)
    marker_dir.chmod(0o500)
    try:
        outcome = pause_decision(marker_dir / "paused")
    finally:
        marker_dir.chmod(0o755)
    assert outcome.decision == "unavailable"
    assert f"{marker_dir} is not protected from writes" in outcome.reason


def test_a_directory_writable_by_acl_is_unavailable(
    marker_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        service_policy, "access", lambda path, mode: path == marker_dir and mode == os.W_OK
    )
    decision = pause_decision(marker_dir / "paused")
    assert decision.decision == "unavailable"
    assert f"{marker_dir} is not protected from writes" in decision.reason


def test_the_open_directory_is_rechecked_before_trusting_an_absent_marker(
    marker_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def changed_permissions(fd: int) -> os.stat_result:
        attrs = os.fstat(fd)
        assert attrs.st_ino == marker_dir.stat().st_ino
        return os.stat_result((attrs.st_mode | stat.S_IWGRP, *tuple(attrs)[1:]))

    monkeypatch.setattr(service_policy, "fstat", changed_permissions)
    decision = pause_decision(marker_dir / "paused")
    assert decision.decision == "unavailable"
    assert "cannot check pause marker" in decision.reason


def test_a_trusted_system_alias_can_route_to_the_marker_directory(marker_dir: Path) -> None:
    alias = marker_dir.parent / "alias"
    alias.symlink_to(marker_dir.name, target_is_directory=True)
    marker = marker_dir / "paused"
    marker.touch()
    result = pause_decision(alias / marker.name)
    assert result.decision == "paused"


def test_a_directory_alias_loop_holds_work(marker_dir: Path) -> None:
    alias = marker_dir / "loop"
    alias.symlink_to(alias, target_is_directory=True)
    result = pause_decision(alias / "paused")
    assert result.decision == "unavailable"
    assert "too many directory symlinks" in result.reason
