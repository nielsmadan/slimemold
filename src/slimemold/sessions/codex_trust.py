import errno
import fcntl
import json
import os
import stat
import tempfile
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.files import acquire_lock

CONFIG_NAME = "config.toml"
LOCK_NAME = ".codex-trust.lock"
_LOCK_WAIT_SECONDS = 15.0
_NEW_FILE_MODE = 0o600
_MAX_PUBLISH_ATTEMPTS = 3


@dataclass(frozen=True)
class _ConfigSnapshot:
    text: str | None
    raw: bytes | None
    projects: frozenset[str]
    mode: int
    identity: tuple[int, int, int, int] | None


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


def _read_raw_with_stat(path: Path) -> tuple[bytes, int, tuple[int, int, int, int]] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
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
        identity = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
    return raw, mode, identity


def _read_config(path: Path) -> _ConfigSnapshot:
    loaded = _read_raw_with_stat(path)
    if loaded is None:
        return _ConfigSnapshot(None, None, frozenset(), _NEW_FILE_MODE, None)
    raw, mode, identity = loaded
    try:
        text = raw.decode("utf-8")
        data = tomllib.loads(text)
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError(f"{path}: invalid TOML") from None
    projects = data.get("projects")
    if projects is None:
        return _ConfigSnapshot(text, raw, frozenset(), mode, identity)
    if isinstance(projects, dict):
        return _ConfigSnapshot(text, raw, frozenset(projects.keys()), mode, identity)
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


def _publish_config(
    path: Path,
    contents: str,
    snapshot: _ConfigSnapshot,
    *,
    before_publish: Callable[[], None] | None = None,
) -> bool:
    if path.is_symlink():
        raise ValueError(f"{path}: refusing to replace symlink")
    fd, temp = tempfile.mkstemp(prefix=".config.toml.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), snapshot.mode)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        if before_publish is not None:
            before_publish()
        if snapshot.text is None:
            try:
                os.link(temp, path)
            except FileExistsError:
                return False
        else:
            current = _read_raw_with_stat(path)
            if current != (snapshot.raw, snapshot.mode, snapshot.identity):
                return False
            os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return True
    finally:
        Path(temp).unlink(missing_ok=True)


def ensure_codex_trusted_clone_roots(
    codex_home: Path,
    roots: Sequence[Path],
    *,
    _before_publish: Callable[[], None] | None = None,
) -> None:
    if not roots:
        return
    clone_paths = discover_clone_roots(roots)
    if not clone_paths:
        return
    config_path = codex_home / CONFIG_NAME
    existing = _read_config(config_path).projects
    if all(path in existing for path in clone_paths):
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
            for _ in range(_MAX_PUBLISH_ATTEMPTS):
                snapshot = _read_config(config_path)
                missing = [path for path in clone_paths if path not in snapshot.projects]
                if not missing:
                    return
                updated = _append_entries(snapshot.text, missing)
                try:
                    tomllib.loads(updated)
                except (ValueError, RecursionError):
                    raise ValueError(
                        f"{config_path}: cannot append [projects] entries; if [projects] is "
                        "defined as an inline table (projects = { ... }), convert it to a "
                        "standard [projects] table"
                    ) from None
                if _publish_config(config_path, updated, snapshot, before_publish=_before_publish):
                    return
            raise ValueError(
                f"{config_path}: changed concurrently during update; refusing to overwrite"
            )
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)
