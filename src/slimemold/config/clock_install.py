import os
import plistlib
import stat
from dataclasses import dataclass
from os import access, fstat, lstat
from pathlib import Path
from xml.parsers.expat import ExpatError

from slimemold.config.service_policy import require_protected_directory

ALERT_COMMAND = "SLIMEMOLD_ALERT_COMMAND"
SYSTEM_AGENTS = Path("/Library/LaunchAgents")
MAX_PLIST_BYTES = 64 * 1024


@dataclass(frozen=True)
class ClockInstallation:
    label: str
    path: object = None
    alert_command: object = None


def from_plist(data: object, label: str) -> ClockInstallation | None:
    if not isinstance(data, dict) or data.get("Label") != label:
        raise ValueError("clock LaunchAgent Label must match the plist filename")
    args = data.get("ProgramArguments")
    program = data.get("Program", args[0] if isinstance(args, list) and args else None)
    if not isinstance(program, str) or "\0" in program or not Path(program).is_absolute():
        raise ValueError("clock LaunchAgent must name an absolute program path")
    if Path(program).name != "slimemold-clock":
        return None
    env = data.get("EnvironmentVariables", {})
    match env:
        case dict():
            return ClockInstallation(label, env.get("PATH"), env.get(ALERT_COMMAND))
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
            if entry.suffix == ".plist" and entry.stem.rsplit(".", 1)[-1] == "slimemold-tick"
        )
    except FileNotFoundError:
        return []


def discover(home: Path, uid: int) -> ClockInstallation | None:
    owners = installation_owners(Path(__file__), uid)
    found = {}
    for directory in (home / "Library/LaunchAgents", SYSTEM_AGENTS):
        for entry in candidates(directory):
            try:
                target = entry.resolve(strict=True)
                clock = from_plist(read_plist(target, uid, owners), entry.stem)
            except (OSError, ValueError, plistlib.InvalidFileException, ExpatError) as exc:
                raise ValueError(f"cannot read clock LaunchAgent {entry.name}: {exc}") from exc
            if clock is not None:
                found[target] = clock
    if len(found) > 1:
        raise ValueError("multiple installed clock LaunchAgents match")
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
