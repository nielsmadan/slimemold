import os
import plistlib
import stat
from dataclasses import dataclass
from os import access
from pathlib import Path
from xml.parsers.expat import ExpatError

from slimemold.service_policy import protected_marker_directory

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
        return None
    args = data.get("ProgramArguments")
    program = data.get("Program", args[0] if isinstance(args, list) and args else None)
    if not isinstance(program, str) or not Path(program).is_absolute():
        return None
    if Path(program).name != "slimemold-clock":
        return None
    env = data.get("EnvironmentVariables", {})
    match env:
        case dict():
            return ClockInstallation(label, env.get("PATH"), env.get(ALERT_COMMAND))
        case _:
            raise ValueError("clock LaunchAgent EnvironmentVariables must be a dictionary")


def read_plist(target: Path, uid: int) -> object:
    directory = protected_marker_directory(target.parent, uid)
    path = directory / target.name

    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=opener) as stream:
        attrs = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(attrs.st_mode)
            or attrs.st_uid == uid
            or attrs.st_mode & 0o022
            or access(path, os.W_OK)
        ):
            raise ValueError("clock LaunchAgent must be an administrator-controlled regular file")
        raw = stream.read(MAX_PLIST_BYTES + 1)
    if len(raw) > MAX_PLIST_BYTES:
        raise ValueError("clock LaunchAgent plist is too large")
    return plistlib.loads(raw)


def discover(home: Path, uid: int) -> ClockInstallation | None:
    found = {}
    for directory in (home / "Library/LaunchAgents", SYSTEM_AGENTS):
        for entry in directory.glob("*slimemold-tick.plist"):
            if entry.stem.rsplit(".", 1)[-1] != "slimemold-tick":
                continue
            try:
                target = entry.resolve(strict=True)
                data = read_plist(target, uid)
            except (OSError, ValueError, plistlib.InvalidFileException, ExpatError):
                continue
            if (clock := from_plist(data, entry.stem)) is not None:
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
