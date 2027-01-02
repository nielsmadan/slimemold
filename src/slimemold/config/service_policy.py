import os
import pwd
import stat
import sys
import tomllib
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from os import access, fstat, getuid, lstat
from pathlib import Path
from typing import Literal

from slimemold.runtime.layout import valid_name

POLICY_ERRORS = (OSError, ValueError)
MAX_DIRECTORY_LINKS = 40
# Extended Darwin access(2) modes from sys/unistd.h.
_DARWIN_WRITE_OK = 1 << 10
_DARWIN_DELETE_OK = 1 << 12
_DARWIN_APPEND_OK = 1 << 13
_DARWIN_RMFILE_OK = 1 << 14
_DARWIN_WPERM_OK = 1 << 20
_DARWIN_CHOWN_OK = 1 << 21


@dataclass(frozen=True)
class ClockPolicy:
    administrator_list: frozenset[str] | None
    pause_marker: Path | None = None


@dataclass(frozen=True)
class StartDecision:
    decision: Literal["allowed", "paused", "unavailable"]
    reason: str


def service_home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def service_user() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def _same_home(home: str, harness_home: str) -> bool:
    left, right = Path(home), Path(harness_home)
    if left == right:
        return True
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def account_home(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    home = source.get("HOME")
    harness_home = source.get("ANTIGRAVITY_HOME")
    if home and harness_home and _same_home(home, harness_home):
        return service_home()
    return Path(home) if home else Path.home()


def start_state_dir(config: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    srv_home = service_home()
    default_cfg = (srv_home / ".config/slimemold/config.toml").resolve()
    if config is None or config.resolve() == default_cfg:
        return (srv_home / ".local/state/slimemold/clock").absolute()
    source = os.environ if env is None else env
    home = account_home(source)
    state_home = Path(source.get("XDG_STATE_HOME") or home / ".local/state")
    return (state_home / "slimemold/clock").absolute()


def expand_account_home(
    value: str,
    home: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    if value == "~" or value.startswith("~/"):
        resolved = account_home(env) if home is None else home
        return resolved / value[1:].lstrip("/")
    return Path(value).expanduser()


def policy_document(anchor: Path, owner: int, filename: str) -> dict[str, object]:
    directory = anchor / "slimemold"
    for parent in (anchor, directory):
        attrs = parent.lstat()
        if not stat.S_ISDIR(attrs.st_mode) or attrs.st_uid != owner or attrs.st_mode & 0o022:
            raise ValueError("clock policy directory must be protected by the administrator")

    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(directory / filename, "rb", opener=opener) as stream:
        attrs = os.fstat(stream.fileno())
        if attrs.st_uid != owner or attrs.st_mode & 0o022 or not stat.S_ISREG(attrs.st_mode):
            raise ValueError("clock policy must be an administrator-owned regular file")
        return tomllib.load(stream)


def cleanup_writable(path: Path) -> bool:
    if access(path, os.W_OK):
        return True
    if sys.platform != "darwin":
        return False
    rights: tuple[int, ...] = (
        _DARWIN_WRITE_OK,
        _DARWIN_DELETE_OK,
        _DARWIN_APPEND_OK,
        _DARWIN_WPERM_OK,
        _DARWIN_CHOWN_OK,
    )
    if path.is_dir():
        rights = (*rights, _DARWIN_RMFILE_OK)
    return any(access(path, right) for right in rights)


def cleanup_monitor(anchor: Path, owner: int) -> str | None:
    try:
        data = policy_document(anchor, owner, "resource-cleanup.toml")
    except FileNotFoundError:
        return None
    path = anchor / "slimemold/resource-cleanup.toml"
    if any(cleanup_writable(component) for component in (path, *path.parents)):
        raise ValueError("the resource cleanup grant must be protected from the service account")
    name = data.get("monitor")
    if data.keys() != {"monitor"} or not isinstance(name, str) or not valid_name(name):
        raise ValueError("resource cleanup policy requires a single monitor name")
    return name


def installed_cleanup_monitor() -> str | None:
    return cleanup_monitor(Path("/etc").resolve(strict=True), 0)


def restart_callers(anchor: Path, owner: int) -> frozenset[str]:
    try:
        data = policy_document(anchor, owner, "restart.toml")
    except FileNotFoundError:
        return frozenset()
    path = anchor / "slimemold/restart.toml"
    if any(cleanup_writable(component) for component in (path, *path.parents)):
        raise ValueError("the restart grant must be protected from the service account")
    unknown = data.keys() - {"callers"}
    if unknown:
        raise ValueError(f"unknown restart policy keys: {', '.join(sorted(unknown))}")
    names = name_list(data.get("callers"))
    if names is None:
        raise ValueError("restart policy requires a nonempty callers list")
    return names


def installed_restart_callers() -> frozenset[str]:
    return restart_callers(Path("/etc").resolve(strict=True), 0)


def read_policy(anchor: Path, owner: int) -> ClockPolicy:
    data = policy_document(anchor, owner, "clock.toml")
    unknown = data.keys() - {"clock_recipients", "pause_marker"}
    if unknown:
        raise ValueError(f"unknown clock policy keys: {', '.join(sorted(unknown))}")
    if not data:
        raise ValueError("clock policy requires clock_recipients or pause_marker")
    listed = recipient_names(data["clock_recipients"]) if "clock_recipients" in data else None
    marker = marker_path(data["pause_marker"]) if "pause_marker" in data else None
    return ClockPolicy(listed, marker)


def name_list(value: object) -> frozenset[str] | None:
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(s, str) and valid_name(s) for s in value)
    ):
        return None
    return frozenset(value)


def recipient_names(value: object) -> frozenset[str]:
    names = name_list(value)
    if names is None:
        raise ValueError("clock policy requires a nonempty clock_recipients list")
    return names


def marker_path(value: object) -> Path:
    if isinstance(value, str) and "\0" not in value and not value.endswith(("/", "/.")):
        path = Path(value)
        if path.is_absolute() and path.name and ".." not in path.parts:
            return path
    raise ValueError("pause_marker must be an absolute file path without '..'")


def installed_policy() -> ClockPolicy:
    return read_policy(Path("/etc").resolve(strict=True), 0)


def require_protected_directory(directory: Path, attrs: os.stat_result, uid: int) -> None:
    if not stat.S_ISDIR(attrs.st_mode):
        raise ValueError(f"{directory} is not a directory")
    if attrs.st_uid == uid or attrs.st_mode & 0o022 or access(directory, os.W_OK):
        raise ValueError(f"{directory} is not protected from writes by the shared user or others")


def protected_marker_directory(directory: Path, uid: int) -> Path:
    root = Path(directory.anchor)
    current = root
    require_protected_directory(current, lstat(current), uid)
    pending = deque(directory.parts[1:])
    links = 0
    while pending:
        name = pending.popleft()
        if name == "..":
            current = current.parent
            continue
        candidate = current / name
        attrs = lstat(candidate)
        if not stat.S_ISLNK(attrs.st_mode):
            require_protected_directory(candidate, attrs, uid)
            current = candidate
            continue
        links += 1
        if links > MAX_DIRECTORY_LINKS:
            raise ValueError(f"too many directory symlinks for {directory}")
        target = candidate.readlink()
        if target.is_absolute():
            current = root
            pending.extendleft(reversed(target.parts[1:]))
        else:
            pending.extendleft(reversed(target.parts))
    return current


def pause_decision(marker: Path | None) -> StartDecision:
    if marker is None:
        return StartDecision("allowed", "pause marker not configured")
    try:
        directory, fd = marker_directory(marker)
    except POLICY_ERRORS as exc:
        return StartDecision("unavailable", f"cannot trust pause marker directory: {exc}")
    try:
        require_protected_directory(directory, fstat(fd), getuid())
        return marker_status(fd, marker.name)
    except POLICY_ERRORS as exc:
        return StartDecision("unavailable", f"cannot check pause marker: {exc}")
    finally:
        os.close(fd)


def marker_directory(marker: Path) -> tuple[Path, int]:
    directory = protected_marker_directory(marker.parent, getuid())
    return directory, os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


@dataclass(frozen=True)
class MarkerFile:
    raw: bytes
    whole: bool
    writable: bool


def still_there(marker: Path, opened: os.stat_result) -> bool:
    try:
        found = lstat(marker)
    except OSError:
        return False
    return (found.st_dev, found.st_ino) == (opened.st_dev, opened.st_ino)


def marker_file(marker: Path, limit: int) -> MarkerFile | None:
    uid = getuid()
    directory, held = marker_directory(marker)
    try:
        require_protected_directory(directory, fstat(held), uid)
        fd = os.open(marker.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=held)
    except PermissionError:
        raise ValueError("the clock may not read the pause marker") from None
    except OSError:
        return None
    finally:
        os.close(held)
    try:
        attrs = fstat(fd)
        if not stat.S_ISREG(attrs.st_mode):
            return None
        raw = os.read(fd, limit + 1)
        writable = (
            attrs.st_uid == uid
            or bool(attrs.st_mode & 0o022)
            or access(marker, os.W_OK)
            or not still_there(marker, attrs)
        )
    finally:
        os.close(fd)
    return MarkerFile(raw[:limit], len(raw) <= limit, writable)


def marker_status(directory: int, name: str) -> StartDecision:
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return StartDecision("allowed", "pause marker absent")
    return StartDecision("paused", "pause marker present")


def installed_start_decision() -> StartDecision:
    try:
        policy = installed_policy()
    except POLICY_ERRORS as exc:
        return StartDecision("unavailable", f"cannot read clock policy: {exc}")
    return pause_decision(policy.pause_marker)
