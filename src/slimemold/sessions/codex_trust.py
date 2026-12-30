import errno
import fcntl
import json
import os
import stat
import tempfile
import tomllib
from collections.abc import Sequence
from pathlib import Path

from slimemold.runtime.files import acquire_lock

CONFIG_NAME = "config.toml"
LOCK_NAME = ".codex-trust.lock"
_LOCK_WAIT_SECONDS = 15.0
_NEW_FILE_MODE = 0o600


def discover_clone_roots(roots: Sequence[Path]) -> tuple[str, ...]:
    discovered: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                child = Path(entry.path)
                if (child / ".git").exists():
                    discovered.add(str(child.resolve()))
    return tuple(sorted(discovered))


def _read_config(path: Path) -> tuple[str | None, set[str], int]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, set(), _NEW_FILE_MODE
    except OSError as error:
        if error.errno == errno.ELOOP or path.is_symlink():
            raise ValueError(f"{path}: refusing to use symlink") from None
        raise
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{path}: expected a regular file")
        raw = stream.read()
        mode = stat.S_IMODE(info.st_mode)
    try:
        text = raw.decode("utf-8")
        data = tomllib.loads(text)
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError(f"{path}: invalid TOML") from None
    projects = data.get("projects")
    if projects is None:
        return text, set(), mode
    if isinstance(projects, dict):
        return text, set(projects.keys()), mode
    raise ValueError(f"{path}: expected [projects] to be a table")


def _toml_key(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


def _append_entries(existing: str | None, missing: Sequence[str]) -> str:
    block = "\n".join(
        f'[projects.{_toml_key(path)}]\ntrust_level = "trusted"\n' for path in missing
    )
    if not existing:
        return block
    if existing.endswith("\n\n"):
        separator = ""
    elif existing.endswith("\n"):
        separator = "\n"
    else:
        separator = "\n\n"
    return f"{existing}{separator}{block}"


def _write_config(path: Path, contents: str, mode: int) -> None:
    if path.is_symlink():
        raise ValueError(f"{path}: refusing to replace symlink")
    fd, temp = tempfile.mkstemp(prefix=".config.toml.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        if path.is_symlink():
            raise ValueError(f"{path}: refusing to replace symlink")
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temp).unlink(missing_ok=True)


def ensure_codex_trusted_clone_roots(codex_home: Path, roots: Sequence[Path]) -> None:
    if not roots:
        return
    clone_paths = discover_clone_roots(roots)
    if not clone_paths:
        return
    config_path = codex_home / CONFIG_NAME
    _, existing_projects, _ = _read_config(config_path)
    if all(path in existing_projects for path in clone_paths):
        return
    lock_path = codex_home / LOCK_NAME
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, _NEW_FILE_MODE)
    except OSError as error:
        if error.errno == errno.ELOOP or lock_path.is_symlink():
            raise ValueError(f"{lock_path}: refusing to use symlink") from None
        raise
    try:
        acquire_lock(lock_fd, _LOCK_WAIT_SECONDS)
        try:
            existing_text, locked_projects, mode = _read_config(config_path)
            missing = [path for path in clone_paths if path not in locked_projects]
            if not missing:
                return
            updated = _append_entries(existing_text, missing)
            try:
                tomllib.loads(updated)
            except (ValueError, RecursionError):
                raise ValueError(f"{config_path}: could not append [projects] entries") from None
            _write_config(config_path, updated, mode)
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)
