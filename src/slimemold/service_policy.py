import os
import pwd
import stat
import tomllib
from pathlib import Path

from slimemold.layout import valid_name


def service_home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def read_policy(anchor: Path, owner: int) -> frozenset[str]:
    directory = anchor / "slimemold"
    for parent in (anchor, directory):
        attrs = parent.lstat()
        if not stat.S_ISDIR(attrs.st_mode) or attrs.st_uid != owner or attrs.st_mode & 0o022:
            raise ValueError("clock policy directory must be protected by the administrator")

    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(directory / "clock.toml", "rb", opener=opener) as stream:
        attrs = os.fstat(stream.fileno())
        if attrs.st_uid != owner or attrs.st_mode & 0o022 or not stat.S_ISREG(attrs.st_mode):
            raise ValueError("clock policy must be an administrator-owned regular file")
        data = tomllib.load(stream)
    recipients = data.get("clock_recipients")
    if (
        set(data) != {"clock_recipients"}
        or not isinstance(recipients, list)
        or not recipients
        or not all(isinstance(s, str) and valid_name(s) for s in recipients)
    ):
        raise ValueError("clock policy requires a nonempty clock_recipients list")
    return frozenset(recipients)


def installed_recipients() -> frozenset[str]:
    return read_policy(Path("/etc").resolve(), 0)
