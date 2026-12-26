import contextlib
import fcntl
import os
import stat
import tempfile
import time
from pathlib import Path

REOPENS = 5


class Replaced(Exception):
    pass


class ReplacedError(ValueError):
    pass


class UnusableFileError(ValueError):
    pass


class SizeLimitError(ValueError):
    def __init__(self, message: str, stat_info: os.stat_result | None = None) -> None:
        super().__init__(message)
        self.stat = stat_info


def read_stat(
    path: Path, limit: int, *, private: bool = False, follow: bool = False
) -> tuple[bytes, os.stat_result] | None:
    # A writer replaces the file by rename, so an open just before it holds an unlinked file.
    for _ in range(REOPENS):
        with contextlib.suppress(Replaced):
            return read_once(path, limit, private=private, follow=follow)
    raise ReplacedError(f"{path.name} was replaced while it was read")


def read_file(
    path: Path, limit: int, *, private: bool = False, follow: bool = False
) -> bytes | None:
    found = read_stat(path, limit, private=private, follow=follow)
    return None if found is None else found[0]


def read_once(
    path: Path, limit: int, *, private: bool, follow: bool
) -> tuple[bytes, os.stat_result] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | (0 if follow else os.O_NOFOLLOW))
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if info.st_nlink == 0:
            raise Replaced
        if not stat.S_ISREG(info.st_mode) or (
            private and (info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1)
        ):
            raise UnusableFileError(f"not a usable {path.name}")
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise SizeLimitError(f"{path.name} exceeds its size limit", info)
    return raw, info


def replace_file(path: Path, contents: str, *, durable: bool = False) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing to replace symlink: {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent)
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
