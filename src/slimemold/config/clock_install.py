import os
import plistlib
import stat
from collections import deque
from dataclasses import dataclass
from os import access, fstat, lstat
from pathlib import Path
from xml.parsers.expat import ExpatError

from slimemold.config import service_policy
from slimemold.config.service_policy import require_protected_directory

ALERT_COMMAND = "SLIMEMOLD_ALERT_COMMAND"
SYSTEM_AGENTS = Path("/Library/LaunchAgents")
MAX_PLIST_BYTES = 64 * 1024
LABEL_ENDINGS = ("slimemold-tick", "slimemold-clock")


class MultipleClockAgentsError(ValueError):
    pass


@dataclass(frozen=True)
class ClockInstallation:
    label: str
    path: object = None
    alert_command: object = None
    supervised: bool = False
    service_config: Path | None = None


def _absolute_config_path(value: object) -> Path:
    if not isinstance(value, str) or not value or "\0" in value or not Path(value).is_absolute():
        raise ValueError("clock LaunchAgent --config must name an absolute path")
    return Path(value)


def _supervised_config(args: list[object]) -> Path | None:
    config: Path | None = None
    index = 3
    while index < len(args):
        arg = args[index]
        if not isinstance(arg, str) or "\0" in arg:
            raise ValueError("clock LaunchAgent ProgramArguments must be strings")
        if arg == "--":
            break
        if arg == "--config":
            if index + 1 >= len(args):
                raise ValueError("clock LaunchAgent --config must name an absolute path")
            config = _absolute_config_path(args[index + 1])
            index += 2
            continue
        if arg.startswith("--config="):
            config = _absolute_config_path(arg.removeprefix("--config="))
        index += 1
    return config


def from_plist(data: object, label: str) -> ClockInstallation | None:
    if not isinstance(data, dict) or data.get("Label") != label:
        raise ValueError("clock LaunchAgent Label must match the plist filename")
    args = data.get("ProgramArguments")
    program = data.get("Program", args[0] if isinstance(args, list) and args else None)
    if not isinstance(program, str) or "\0" in program or not Path(program).is_absolute():
        raise ValueError("clock LaunchAgent must name an absolute program path")
    name = Path(program).name
    if name == "slimemold-clock":
        supervised = False
        service_config: Path | None = None
    elif name == "slimemold" and isinstance(args, list) and args[1:3] == ["clock", "run"]:
        supervised = True
        service_config = _supervised_config(args)
    else:
        return None
    env = data.get("EnvironmentVariables", {})
    match env:
        case dict():
            return ClockInstallation(
                label,
                env.get("PATH"),
                env.get(ALERT_COMMAND),
                supervised=supervised,
                service_config=service_config,
            )
        case _:
            raise ValueError("clock LaunchAgent EnvironmentVariables must be a dictionary")


def require_installation_parents(path: Path, uid: int, owners: frozenset[int]) -> None:
    for directory in path.parents:
        attrs = lstat(directory)
        if attrs.st_uid not in owners:
            raise ValueError(f"{directory} is not owned by root or the installation owner")
        require_protected_directory(directory, attrs, uid)


def require_installation_file(
    path: Path, attrs: os.stat_result, uid: int, owners: frozenset[int]
) -> None:
    if (
        not stat.S_ISREG(attrs.st_mode)
        or attrs.st_uid not in owners
        or attrs.st_uid == uid
        or attrs.st_mode & 0o022
        or access(path, os.W_OK)
    ):
        raise ValueError(
            "expected a protected regular file owned by root or the installation owner"
        )


def installation_owners(source: Path, uid: int) -> frozenset[int]:
    try:
        target = source.resolve(strict=True)
        attrs = lstat(target)
        owners = frozenset({0, attrs.st_uid})
        require_installation_parents(target, uid, owners)
        require_installation_file(target, attrs, uid, owners)
    except (OSError, ValueError):
        return frozenset({0})
    return owners


def _check_installation_dir(
    directory: Path, attrs: os.stat_result, uid: int, owners: frozenset[int]
) -> None:
    if attrs.st_uid not in owners:
        raise ValueError(f"{directory} is not owned by root or the installation owner")
    require_protected_directory(directory, attrs, uid)


def _require_installation_dir(directory: Path, uid: int, owners: frozenset[int]) -> os.stat_result:
    attrs = lstat(directory)
    _check_installation_dir(directory, attrs, uid, owners)
    return attrs


def protected_parent_directory(
    directory: Path, uid: int, owners: frozenset[int]
) -> tuple[Path, os.stat_result]:
    if not directory.is_absolute():
        raise ValueError(f"{directory}: expected an absolute path")
    root = Path(directory.anchor)
    current = root
    current_attrs = _require_installation_dir(current, uid, owners)
    pending = deque(directory.parts[1:])
    links = 0
    while pending:
        name = pending.popleft()
        if name == ".":
            continue
        if name == "..":
            current = current.parent
            current_attrs = _require_installation_dir(current, uid, owners)
            continue
        candidate = current / name
        attrs = lstat(candidate)
        if not stat.S_ISLNK(attrs.st_mode):
            _check_installation_dir(candidate, attrs, uid, owners)
            current, current_attrs = candidate, attrs
            continue
        if attrs.st_uid not in owners or attrs.st_uid == uid:
            raise ValueError(f"{candidate} is not owned by root or the installation owner")
        links += 1
        if links > service_policy.MAX_DIRECTORY_LINKS:
            raise ValueError(f"too many directory symlinks for {directory}")
        target = candidate.readlink()
        if target.is_absolute():
            current = root
            current_attrs = _require_installation_dir(current, uid, owners)
            pending.extendleft(reversed(target.parts[1:]))
        else:
            pending.extendleft(reversed(target.parts))
    return current, current_attrs


def read_installation_file(
    path: Path,
    uid: int,
    owners: frozenset[int],
    *,
    limit: int,
    single_link: bool = False,
) -> bytes:
    if not path.name or path.name in {".", ".."}:
        raise ValueError(f"{path}: expected a regular file path")
    parent, parent_attrs = protected_parent_directory(path.parent, uid, owners)
    folder = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        opened_parent = fstat(folder)
        if (opened_parent.st_dev, opened_parent.st_ino) != (
            parent_attrs.st_dev,
            parent_attrs.st_ino,
        ):
            raise ValueError(f"{path.parent}: directory changed while opening file")
        _check_installation_dir(parent, opened_parent, uid, owners)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        try:
            stream = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
    except OSError as error:
        raise OSError(error.errno, error.strerror, str(path)) from None
    finally:
        os.close(folder)
    with stream:
        info = fstat(stream.fileno())
        require_installation_file(parent / path.name, info, uid, owners)
        if single_link and info.st_nlink != 1:
            raise ValueError(f"{path}: expected a regular file with one hard link")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"{path}: file exceeds size limit")
    return raw


def read_plist(target: Path, uid: int, owners: frozenset[int]) -> object:
    require_installation_parents(target, uid, owners)

    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(target, "rb", opener=opener) as stream:
        require_installation_file(target, fstat(stream.fileno()), uid, owners)
        raw = stream.read(MAX_PLIST_BYTES + 1)
    if len(raw) > MAX_PLIST_BYTES:
        raise ValueError("clock LaunchAgent plist is too large")
    return plistlib.loads(raw)


def candidates(directory: Path) -> list[Path]:
    try:
        return sorted(
            entry
            for entry in directory.iterdir()
            if entry.suffix == ".plist" and entry.stem.rsplit(".", 1)[-1] in LABEL_ENDINGS
        )
    except FileNotFoundError:
        return []


def _read_candidate(
    entry: Path, uid: int, owners: frozenset[int]
) -> tuple[Path, ClockInstallation | None]:
    try:
        target = entry.resolve(strict=True)
        clock = from_plist(read_plist(target, uid, owners), entry.stem)
    except (OSError, ValueError, plistlib.InvalidFileException, ExpatError) as exc:
        raise ValueError(f"cannot read clock LaunchAgent {entry.name}: {exc}") from exc
    return target, clock


def discover(home: Path, uid: int) -> ClockInstallation | None:
    owners = installation_owners(Path(__file__), uid)
    found: dict[Path, ClockInstallation] = {}
    for directory in (home / "Library/LaunchAgents", SYSTEM_AGENTS):
        for entry in candidates(directory):
            target, clock = _read_candidate(entry, uid, owners)
            if clock is not None:
                found[target] = clock
    if len(found) > 1:
        raise MultipleClockAgentsError("multiple installed clock LaunchAgents match")
    return next(iter(found.values()), None)


def discover_label(label: str, home: Path, uid: int) -> ClockInstallation | None:
    if (
        not label
        or "\0" in label
        or "/" in label
        or "\\" in label
        or ".." in label
        or label.startswith(".")
        or Path(f"{label}.plist").name != f"{label}.plist"
    ):
        raise ValueError(f"invalid clock LaunchAgent label: {label!r}")
    owners = installation_owners(Path(__file__), uid)
    found: dict[Path, ClockInstallation] = {}
    filename = f"{label}.plist"
    for directory in (home / "Library/LaunchAgents", SYSTEM_AGENTS):
        entry = directory / filename
        try:
            entry.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f"cannot read clock LaunchAgent {entry.name}: {exc}") from exc
        target, clock = _read_candidate(entry, uid, owners)
        if clock is not None:
            found[target] = clock
    if len(found) > 1:
        raise MultipleClockAgentsError(f"multiple installed clock LaunchAgents match {label}")
    return next(iter(found.values()), None)


def launchd_label(explicit: str | None, home: Path, uid: int) -> str:
    if explicit is not None:
        return explicit
    clock = discover(home, uid)
    if clock is None:
        raise ValueError("clock LaunchAgent not configured; pass --launchd-label")
    return clock.label


def service_path(value: object) -> str:
    if value is None:
        return os.defpath
    if (
        not isinstance(value, str)
        or "\0" in value
        or not all(Path(part).is_absolute() for part in value.split(os.pathsep))
    ):
        raise ValueError("clock LaunchAgent PATH must contain only absolute directories")
    return value
