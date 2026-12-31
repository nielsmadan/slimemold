import json
import os
import re
import shutil
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from slimemold.runtime.bounded_run import Deadline, remaining
from slimemold.spores.spore_checkout import identity, opened_directory

HOLDING = ".slimemold-cleanup-"
REMOVING = f"{HOLDING}removing"
HOLDING_NAME = re.compile(rf"{re.escape(HOLDING)}[0-9a-f]{{32}}")
MARKER_BYTES = 4096
BLOCK_BYTES = 512
OWNER_ACCESS = 0o700
SHALLOW_LEVELS = 2

type Identity = tuple[int, int]


class Unsafe(ValueError):
    pass


@dataclass(frozen=True)
class Measured:
    allocated_bytes: int
    entries: int
    newest: float
    newest_file: float
    shallow_newest: float
    changed: float
    nested_git: bool
    foreign_mount: bool
    foreign_owner: bool


def real_directory(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise Unsafe("not a real directory")
    if path.resolve(strict=True) != path:
        raise Unsafe("the path leads through a symlink")
    return info


def measure(path: Path, *, deadline: Deadline | None = None) -> Measured:
    root = path.lstat()
    owner = os.getuid()
    seen: set[Identity] = set()
    allocated = root.st_blocks * BLOCK_BYTES
    newest = shallow = root.st_mtime
    # Moving the tree changes the root's own change time, so that one does not count.
    changed, newest_file, count = 0.0, 0.0, 1
    nested_git = foreign_mount = False
    foreign_owner = root.st_uid != owner
    pending = [(str(path), 1)] if stat.S_ISDIR(root.st_mode) else []
    while pending:
        folder, level = pending.pop()
        remaining(deadline, 1.0)
        with os.scandir(folder) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if info.st_dev != root.st_dev:
                    foreign_mount = True
                    continue
                foreign_owner = foreign_owner or info.st_uid != owner
                count += 1
                newest = max(newest, info.st_mtime)
                changed = max(changed, info.st_ctime)
                if level <= SHALLOW_LEVELS:
                    shallow = max(shallow, info.st_mtime)
                if entry.name == ".git" and level > 1:
                    nested_git = True
                directory = stat.S_ISDIR(info.st_mode)
                if not directory:
                    newest_file = max(newest_file, info.st_mtime)
                if not directory and info.st_nlink > 1:
                    if identity(info) in seen:
                        continue
                    seen.add(identity(info))
                allocated += info.st_blocks * BLOCK_BYTES
                if directory:
                    pending.append((entry.path, level + 1))
    return Measured(
        allocated,
        count,
        newest,
        newest_file,
        shallow,
        changed,
        nested_git,
        foreign_mount,
        foreign_owner,
    )


def _open_up(parent: int, name: str, device: int) -> None:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        return
    if info.st_dev != device:
        raise Unsafe("the tree crosses into another filesystem")
    mode = stat.S_IMODE(info.st_mode)
    if mode & stat.S_IRUSR == 0:
        os.chmod(name, mode | OWNER_ACCESS, dir_fd=parent, follow_symlinks=False)
    with opened_directory(name, parent=parent) as fd:
        if identity(os.fstat(fd)) != identity(info):
            raise Unsafe("the tree changed while it was removed")
        if mode & OWNER_ACCESS != OWNER_ACCESS:
            os.fchmod(fd, mode | OWNER_ACCESS)
        for child in os.listdir(fd):
            _open_up(fd, child, device)


FAILURES = (OSError, Unsafe, RecursionError, NotImplementedError)


@dataclass
class Held:
    parent: int
    folder: int
    name: str
    holding: str
    expected: Identity

    def _mark(self) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        with open(os.open(REMOVING, flags, 0o600, dir_fd=self.folder), "w") as marker:
            json.dump([self.name, *self.expected], marker)
            marker.flush()
            os.fsync(marker.fileno())
        os.fsync(self.folder)

    def remove(self) -> None:
        try:
            _open_up(self.folder, self.name, self.expected[0])
            self._mark()
        except BaseException as exc:
            with suppress(OSError):
                os.unlink(REMOVING, dir_fd=self.folder)
            self.put_back()
            if isinstance(exc, FAILURES):
                raise Unsafe(f"removal could not begin: {type(exc).__name__}") from None
            raise
        # From here on the tree may be incomplete, and a later run may finish the job.
        try:
            shutil.rmtree(self.name, dir_fd=self.folder)
            os.unlink(REMOVING, dir_fd=self.folder)
        except FAILURES as exc:
            raise Unsafe(f"removal stopped under {self.holding}: {type(exc).__name__}") from None

    def put_back(self) -> None:
        with suppress(FileNotFoundError):
            os.stat(self.name, dir_fd=self.parent, follow_symlinks=False)
            raise Unsafe(f"a new entry took the old place; the tree is kept under {self.holding}")
        os.rename(self.name, self.name, src_dir_fd=self.folder, dst_dir_fd=self.parent)


@dataclass(frozen=True)
class Leftover:
    name: str | None
    identity: Identity | None
    began: float | None


def is_holding(name: str) -> bool:
    return HOLDING_NAME.fullmatch(name) is not None


def _marker(folder: int) -> tuple[str, Identity, float]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    fd = os.open(REMOVING, flags, dir_fd=folder)
    try:
        info = os.fstat(fd)
        raw = os.read(fd, MARKER_BYTES + 1) if stat.S_ISREG(info.st_mode) else b""
    finally:
        os.close(fd)
    if info.st_uid == os.getuid() and len(raw) <= MARKER_BYTES:
        with suppress(ValueError):
            match json.loads(raw):
                case [str(name), int(device), int(inode)]:
                    return name, (device, inode), info.st_mtime
    raise Unsafe("the marker is not one of ours")


def _leftover(holding: Path) -> Leftover:
    with opened_directory(holding) as folder:
        names = set(os.listdir(folder))
        if not names:
            return Leftover(None, None, time.time())
        marker = _marker(folder) if REMOVING in names else None
        names.discard(REMOVING)
        if not names and marker is not None:
            return Leftover(*marker)
        if len(names) != 1:
            raise Unsafe("more than one entry")
        [name] = names
        found = identity(os.stat(name, dir_fd=folder, follow_symlinks=False))
    if marker is not None and marker[:2] != (name, found):
        raise Unsafe("the marker names another tree")
    began = None if marker is None else marker[2]
    if is_holding(name):
        # A later run had taken this one up and was cut off as well.
        inner = _leftover(holding / name)
        if inner.began is None:
            raise Unsafe("nothing shows that the inner removal had begun")
        return inner if began is None else Leftover(inner.name, inner.identity, began)
    return Leftover(name, found, began)


def leftover(holding: Path) -> Leftover:
    try:
        return _leftover(holding)
    except (OSError, Unsafe, RecursionError):
        return Leftover(None, None, None)


@contextmanager
def held(path: Path, expected: Identity) -> Iterator[Held]:
    if not shutil.rmtree.avoids_symlink_attacks:
        raise Unsafe("safe deletion is unavailable on this system")
    holding = f"{HOLDING}{uuid4().hex}"
    if path.parent.resolve(strict=True) != path.parent:
        raise Unsafe("the path leads through a symlink")
    with opened_directory(path.parent) as parent:
        if identity(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) != expected:
            raise Unsafe("the directory changed before removal")
        os.mkdir(holding, mode=0o700, dir_fd=parent)
        try:
            with opened_directory(holding, parent=parent) as folder:
                os.rename(path.name, path.name, src_dir_fd=parent, dst_dir_fd=folder)
                moved = os.stat(path.name, dir_fd=folder, follow_symlinks=False)
                item = Held(parent, folder, path.name, holding, expected)
                if identity(moved) != expected:
                    item.put_back()
                    raise Unsafe("another directory took the place of the checked one")
                yield item
        finally:
            with suppress(OSError):
                os.rmdir(holding, dir_fd=parent)
