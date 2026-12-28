import os
import stat
from pathlib import Path

import pytest

from slimemold.runtime.log_rotate import RotatingLog


def test_validation_rejects_invalid_limits_and_paths(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        RotatingLog(tmp_path / "a.log", max_bytes=0)
    with pytest.raises(ValueError, match="backups"):
        RotatingLog(tmp_path / "a.log", backups=-1)
    with pytest.raises(ValueError, match="regular log file path"):
        RotatingLog(Path("/"))


def test_creates_private_parent_dir_and_log_file(tmp_path: Path) -> None:
    log_path = tmp_path / "nested" / "logs" / "tick.log"
    log = RotatingLog(log_path, max_bytes=128, backups=2)
    assert stat.S_IMODE(log_path.parent.stat().st_mode) == 0o700

    log.write_line("first")
    assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
    assert log_path.read_text(encoding="utf-8") == "first\n"


def test_empty_write_and_write_line_newlines(tmp_path: Path) -> None:
    log_path = tmp_path / "app.log"
    log = RotatingLog(log_path, max_bytes=20, backups=2)

    log.write(b"")
    assert not log_path.exists()

    log.write_line("alpha")
    log.write_line("beta\n")
    assert log_path.read_bytes() == b"alpha\nbeta\n"


def test_rotates_at_exact_boundary_and_before_overflow(tmp_path: Path) -> None:
    log_path = tmp_path / "boundary.log"
    log = RotatingLog(log_path, max_bytes=10, backups=3)

    log.write(b"12345")
    log.write(b"67890")
    assert log_path.read_bytes() == b"1234567890"
    assert not (tmp_path / "boundary.log.1").exists()

    log.write(b"a")
    assert log_path.read_bytes() == b"a"
    assert (tmp_path / "boundary.log.1").read_bytes() == b"1234567890"

    # Existing size 1 + 9 == 10 fits without rotating; + 2 overflows and rotates first.
    log.write(b"bcdef")
    assert log_path.read_bytes() == b"abcdef"
    log.write(b"12345")
    assert log_path.read_bytes() == b"12345"
    assert (tmp_path / "boundary.log.1").read_bytes() == b"abcdef"
    assert (tmp_path / "boundary.log.2").read_bytes() == b"1234567890"


def test_oversized_single_write_and_backup_cap_preserve_order(tmp_path: Path) -> None:
    log_path = tmp_path / "service.log"
    log = RotatingLog(log_path, max_bytes=5, backups=3)

    log.write(b"0000000")
    assert log_path.read_bytes() == b"0000000"
    assert not (tmp_path / "service.log.1").exists()

    for label in (b"11111", b"22222", b"33333", b"44444"):
        log.write(label)

    assert log_path.read_bytes() == b"44444"
    assert (tmp_path / "service.log.1").read_bytes() == b"33333"
    assert (tmp_path / "service.log.2").read_bytes() == b"22222"
    assert (tmp_path / "service.log.3").read_bytes() == b"11111"
    assert not (tmp_path / "service.log.4").exists()
    assert stat.S_IMODE((tmp_path / "service.log.1").stat().st_mode) == 0o600


def test_zero_backups_truncates_without_creating_backup_files(tmp_path: Path) -> None:
    log_path = tmp_path / "single.log"
    log = RotatingLog(log_path, max_bytes=5, backups=0)

    log.write(b"aaaaa")
    log.write(b"bb")
    assert log_path.read_bytes() == b"bb"
    assert not (tmp_path / "single.log.1").exists()


def test_refuses_symlinks_and_directories(tmp_path: Path) -> None:
    target = tmp_path / "real.log"
    target.write_text("keep\n", encoding="utf-8")
    link = tmp_path / "link.log"
    link.symlink_to(target)

    log = RotatingLog(link, max_bytes=64, backups=1)
    with pytest.raises(OSError):
        log.write_line("injected")
    assert target.read_text(encoding="utf-8") == "keep\n"

    dangling = tmp_path / "dangling.log"
    dangling.symlink_to(tmp_path / "missing.log")
    with pytest.raises(OSError):
        RotatingLog(dangling).write(b"x")
    assert not (tmp_path / "missing.log").exists()

    directory = tmp_path / "dir.log"
    directory.mkdir()
    with pytest.raises(OSError):
        RotatingLog(directory).write(b"x")

    assert target.stat().st_size == len("keep\n")


def test_refuses_fifo_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe.log"
    os.mkfifo(fifo)
    with pytest.raises(OSError):
        RotatingLog(fifo).write(b"x")


def test_tightens_loose_dir_and_file_permissions_and_rejects_hardlinks_and_symlink_dir(
    tmp_path: Path,
) -> None:
    log_dir = tmp_path / "loose-logs"
    log_dir.mkdir(mode=0o755)
    log_dir.chmod(0o755)
    log_path = log_dir / "tick.log"
    log_path.write_text("old\n", encoding="utf-8")
    log_path.chmod(0o644)

    log = RotatingLog(log_path, max_bytes=128, backups=1)
    log.write_line("new")
    assert stat.S_IMODE(log_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
    assert log_path.read_text(encoding="utf-8") == "old\nnew\n"

    # Hard-linked log file is refused.
    (log_dir / "alias.log").hardlink_to(log_path)
    with pytest.raises(ValueError, match="one hard link"):
        log.write_line("nope")

    # Symlink parent directory is refused.
    sym_dir = tmp_path / "sym-logs"
    sym_dir.symlink_to(log_dir)
    with pytest.raises(OSError):
        RotatingLog(sym_dir / "tick.log").write_line("nope")


def test_short_write_raises_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = RotatingLog(tmp_path / "short.log", max_bytes=64, backups=1)
    monkeypatch.setattr(os, "write", lambda _fd, _data: 0)
    with pytest.raises(OSError, match="short write"):
        log.write(b"hello")
