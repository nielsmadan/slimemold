import contextlib
import fcntl
import os
import stat
import tempfile
import time
from pathlib import Path

# On Linux the name leads to the replaced file until the rename is over, so a retry has to wait.
REOPEN_PAUSES = (0.0, 0.001, 0.005, 0.02, 0.1)


def read_file(
    path: Path,
    limit: int,
    *,
    private: bool = False,
    follow: bool = False,
    dir_fd: int | None = None,
) -> bytes | None:
    # A writer replaces the file by rename, so an open just before it holds an unlinked file.
    for pause in REOPEN_PAUSES:
        if pause:
            time.sleep(pause)
        with contextlib.suppress(Replaced):
            return read_once(path, limit, private=private, follow=follow, dir_fd=dir_fd)
    raise ValueError(f"{path.name} was replaced while it was read")


class Replaced(Exception):
    pass


def read_once(
    path: Path, limit: int, *, private: bool, follow: bool, dir_fd: int | None = None
) -> bytes | None:
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | (0 if follow else os.O_NOFOLLOW)
        fd = os.open(path, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_nlink == 0:
            raise Replaced
        if not stat.S_ISREG(info.st_mode) or (
            private and (info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1)
        ):
            raise ValueError(f"not a usable {path.name}")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"{path.name} exceeds its size limit")
    return raw


def replace_file(path: Path, contents: str, *, durable: bool = False, prefix: str = "tmp") -> None:
    if path.is_symlink():
        raise ValueError(f"refusing to replace symlink: {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(contents)
            if durable:
                f.flush()
                os.fsync(f.fileno())
        os.replace(temp, path)
        if durable:
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temp).unlink(missing_ok=True)


def acquire_lock(descriptor: int, wait: float, poll: float = 0.05) -> None:
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(remaining, poll))


def installed_in(prefix: Path, origin: Path) -> bool:
    try:
        pinned = prefix.is_absolute() and prefix.resolve(strict=True) == prefix and prefix.is_dir()
        return pinned and origin.resolve(strict=True).is_relative_to(prefix)
    except (OSError, ValueError):
        return False
