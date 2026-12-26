import os
import stat
from pathlib import Path

STORE = ".slimemold-rules"


def regular_bytes(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{path}: expected a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(fd)


def link_target(name: str) -> Path:
    return Path(STORE, "current", name)


def installed_bytes(directory: Path, name: str) -> bytes | None:
    path = directory / name
    if path.is_symlink():
        target = link_target(name)
        if path.readlink() != target:
            raise ValueError(f"{name}: refusing unrelated symlink")
        path = directory / target
    return regular_bytes(path)
