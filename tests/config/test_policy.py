import os
import stat
from pathlib import Path

import pytest

from slimemold.config import service_policy
from slimemold.config.service_policy import ClockPolicy, MarkerFile, pause_decision, read_policy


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


def policy_file(tmp_path: Path, text: str) -> None:
    directory = tmp_path / "slimemold"
    directory.mkdir(mode=0o700)
    (directory / "clock.toml").write_text(text)


@pytest.mark.parametrize("setting", ['"relative"', '"/"', '"/absolute/.."', "true", '"\\u0000"'])
def test_invalid_marker_paths_are_refused(tmp_path: Path, setting: str) -> None:
    policy_file(tmp_path, f'clock_recipients = ["example"]\npause_marker = {setting}')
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


def written(marker_dir: Path, content: bytes = b"{}") -> Path:
    marker = marker_dir / "paused"
    marker.write_bytes(content)
    marker.chmod(0o644)
    return marker


def test_the_marker_is_read_up_to_a_limit_and_says_whether_that_was_all_of_it(
    marker_dir: Path,
) -> None:
    assert service_policy.marker_file(marker_dir / "paused", 8) is None
    marker = written(marker_dir, b"12345678")
    assert service_policy.marker_file(marker, 8) == MarkerFile(b"12345678", True, False)
    assert service_policy.marker_file(marker, 7) == MarkerFile(b"1234567", False, False)


@pytest.mark.parametrize("mode", [0o664, 0o646, 0o666])
def test_a_marker_group_or_others_may_write_is_marked_writable(mode: int, marker_dir: Path) -> None:
    marker = written(marker_dir)
    marker.chmod(mode)
    found = service_policy.marker_file(marker, 8)
    assert found is not None and found.writable


def test_a_marker_the_shared_user_owns_or_may_write_by_other_means_is_marked_writable(
    marker_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = written(marker_dir)
    monkeypatch.setattr(
        service_policy, "access", lambda path, mode: path == marker and mode == os.W_OK
    )
    found = service_policy.marker_file(marker, 8)
    assert found is not None and found.writable
    monkeypatch.setattr(service_policy, "access", lambda path, mode: False)
    owner = marker.stat().st_uid
    monkeypatch.setattr(service_policy, "getuid", lambda: owner)
    monkeypatch.setattr(service_policy, "require_protected_directory", lambda *args: None)
    found = service_policy.marker_file(marker, 8)
    assert found is not None and found.writable


def test_a_marker_replaced_while_it_is_checked_is_not_trusted(
    marker_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = written(marker_dir)

    def replaced(path: Path, mode: int) -> bool:
        if path == marker:
            marker.unlink()
            marker.write_bytes(b"{}")
        return False

    monkeypatch.setattr(service_policy, "access", replaced)
    found = service_policy.marker_file(marker, 8)
    assert found is not None and found.writable

    def removed(path: Path, mode: int) -> bool:
        if path == marker:
            marker.unlink()
        return False

    monkeypatch.setattr(service_policy, "access", removed)
    found = service_policy.marker_file(written(marker_dir), 8)
    assert found is not None and found.writable


def test_a_marker_that_is_no_regular_file_holds_nothing_and_one_the_clock_may_not_read_says_so(
    marker_dir: Path,
) -> None:
    marker = marker_dir / "paused"
    os.mkfifo(marker)
    assert service_policy.marker_file(marker, 8) is None
    marker.unlink()
    marker.symlink_to(written(marker_dir).rename(marker_dir / "elsewhere"))
    assert service_policy.marker_file(marker, 8) is None
    marker.unlink()
    written(marker_dir).chmod(0)
    with pytest.raises(ValueError, match="the clock may not read the pause marker"):
        service_policy.marker_file(marker, 8)


def test_the_open_directory_is_rechecked_before_the_marker_is_read(
    marker_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = written(marker_dir)
    inside = marker_dir.stat().st_ino

    def changed_permissions(fd: int) -> os.stat_result:
        attrs = os.fstat(fd)
        if attrs.st_ino != inside:
            return attrs
        return os.stat_result((attrs.st_mode | stat.S_IWGRP, *tuple(attrs)[1:]))

    monkeypatch.setattr(service_policy, "fstat", changed_permissions)
    with pytest.raises(ValueError, match="is not protected from writes"):
        service_policy.marker_file(marker, 8)


def test_a_policy_may_hold_only_the_pause_marker(tmp_path: Path) -> None:
    policy_file(tmp_path, 'pause_marker = "/var/example/paused"')
    assert read_policy(tmp_path, os.getuid()) == ClockPolicy(None, Path("/var/example/paused"))


@pytest.mark.parametrize("listed", ["[]", '"example"', '["invalid name"]', "[1]"])
def test_a_list_that_is_there_but_unusable_is_refused_beside_a_marker(
    tmp_path: Path, listed: str
) -> None:
    policy_file(tmp_path, f'clock_recipients = {listed}\npause_marker = "/var/example/paused"')
    with pytest.raises(ValueError, match="nonempty clock_recipients"):
        read_policy(tmp_path, os.getuid())


def test_an_empty_policy_is_refused(tmp_path: Path) -> None:
    policy_file(tmp_path, "")
    with pytest.raises(ValueError, match="clock_recipients or pause_marker"):
        read_policy(tmp_path, os.getuid())


def test_restart_callers_requires_a_protected_administrator_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_policy, "access", lambda *_: False)
    anchor = tmp_path / "etc"
    assert service_policy.restart_callers(anchor, os.getuid()) == frozenset()
    directory = anchor / "slimemold"
    directory.mkdir(parents=True, mode=0o700)
    assert service_policy.restart_callers(anchor, os.getuid()) == frozenset()
    grant = directory / "restart.toml"
    grant.write_text('callers = ["alder", "cedar"]\n')
    grant.chmod(0o644)
    assert service_policy.restart_callers(anchor, os.getuid()) == frozenset({"alder", "cedar"})
    with monkeypatch.context() as acl:
        acl.setattr(
            service_policy, "access", lambda path, mode: path == directory and mode == os.W_OK
        )
        with pytest.raises(ValueError, match="protected from the service account"):
            service_policy.restart_callers(anchor, os.getuid())
    grant.chmod(0o666)
    with pytest.raises(ValueError, match="administrator-owned"):
        service_policy.restart_callers(anchor, os.getuid())
    grant.chmod(0o644)
    grant.write_text('callers = ["alder"]\nextra = true\n')
    with pytest.raises(ValueError, match="unknown restart policy keys: extra"):
        service_policy.restart_callers(anchor, os.getuid())
    grant.write_text("not toml = [")
    with pytest.raises(ValueError):
        service_policy.restart_callers(anchor, os.getuid())
    grant.unlink()
    target = tmp_path / "replacement"
    target.write_text('callers = ["alder"]\n')
    grant.symlink_to(target)
    with pytest.raises(OSError):
        service_policy.restart_callers(anchor, os.getuid())


@pytest.mark.parametrize(
    "text",
    [
        "",
        "callers = []",
        'callers = "alder"',
        'callers = ["invalid name"]',
        "callers = [1]",
    ],
)
def test_restart_callers_rejects_invalid_callers_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    monkeypatch.setattr(service_policy, "access", lambda *_: False)
    anchor = tmp_path / "etc"
    directory = anchor / "slimemold"
    directory.mkdir(parents=True, mode=0o700)
    grant = directory / "restart.toml"
    grant.write_text(text)
    grant.chmod(0o644)
    with pytest.raises(ValueError, match="nonempty callers list"):
        service_policy.restart_callers(anchor, os.getuid())
