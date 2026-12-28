import contextlib
import os
import stat
from pathlib import Path

DEFAULT_MAX_BYTES = 1024 * 1024
DEFAULT_BACKUPS = 3


class RotatingLog:
    def __init__(
        self,
        path: Path,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        backups: int = DEFAULT_BACKUPS,
    ) -> None:
        if max_bytes < 1:
            raise ValueError("max_bytes must be >= 1")
        if backups < 0:
            raise ValueError("backups must be >= 0")
        if not path.name or path.name in {".", ".."}:
            raise ValueError(f"expected a regular log file path: {path}")
        self.path = path
        self.max_bytes = max_bytes
        self.backups = backups
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _backup_name(self, index: int) -> str:
        return f"{self.path.name}.{index}"

    def _open_parent(self) -> int:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        dir_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(dir_fd)
            if info.st_uid != os.getuid():
                raise ValueError(f"log directory not owned by current user: {self.path.parent}")
            if stat.S_IMODE(info.st_mode) & 0o077:
                os.fchmod(dir_fd, 0o700)
        except BaseException:
            os.close(dir_fd)
            raise
        return dir_fd

    def _open_in_dir(self, dir_fd: int) -> int:
        fd = os.open(
            self.path.name,
            os.O_NOFOLLOW | os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NONBLOCK,
            0o600,
            dir_fd=dir_fd,
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"not a regular log file: {self.path}")
            if info.st_uid != os.getuid():
                raise ValueError(f"log file not owned by current user: {self.path}")
            if info.st_nlink != 1:
                raise ValueError(f"log file must have one hard link: {self.path}")
            if stat.S_IMODE(info.st_mode) & 0o077:
                os.fchmod(fd, 0o600)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _rotate(self, dir_fd: int) -> None:
        if self.backups == 0:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self.path.name, dir_fd=dir_fd)
            return
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._backup_name(self.backups), dir_fd=dir_fd)
        for index in range(self.backups, 1, -1):
            with contextlib.suppress(FileNotFoundError):
                os.replace(
                    self._backup_name(index - 1),
                    self._backup_name(index),
                    src_dir_fd=dir_fd,
                    dst_dir_fd=dir_fd,
                )
        with contextlib.suppress(FileNotFoundError):
            os.replace(
                self.path.name,
                self._backup_name(1),
                src_dir_fd=dir_fd,
                dst_dir_fd=dir_fd,
            )

    def write(self, data: bytes) -> None:
        if not data:
            return
        dir_fd = self._open_parent()
        try:
            fd = self._open_in_dir(dir_fd)
            try:
                size = os.fstat(fd).st_size
                needs_rotate = size >= self.max_bytes or (
                    size > 0 and size + len(data) > self.max_bytes
                )
            except BaseException:
                os.close(fd)
                raise
            if needs_rotate:
                os.close(fd)
                self._rotate(dir_fd)
                fd = self._open_in_dir(dir_fd)
            try:
                view = memoryview(data)
                written = 0
                while written < len(data):
                    count = os.write(fd, view[written:])
                    if count <= 0:
                        raise OSError("short write")
                    written += count
            finally:
                os.close(fd)
        finally:
            os.close(dir_fd)

    def write_line(self, line: str) -> None:
        text = line if line.endswith("\n") else f"{line}\n"
        self.write(text.encode("utf-8", errors="replace"))
