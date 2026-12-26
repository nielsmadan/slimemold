import json
import os
import select
import stat
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

from slimemold.runtime.leftover_sessions import companion, database_file
from slimemold.scheduler.clock_io import JSON
from slimemold.spores.dispatch import NAME

REPORT_LIMIT = 1024 * 1024


def store_identity(directory: Path) -> tuple[int, int] | None:
    uid = os.getuid()
    for path in (directory, *directory.parents):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid not in (0, uid)
            or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)
            or (path == directory and (info.st_uid != uid or info.st_mode & 0o022))
        ):
            raise ValueError("dispatch state directory is not owner-controlled")
    path = directory / NAME
    source = database_file(path)
    sidecars = [database_file(companion(path, suffix)) for suffix in ("-wal", "-shm", "-journal")]
    if source is None and any(sidecars):
        raise ValueError("dispatch database is missing but has sidecars")
    return (source.device, source.inode) if source is not None else None


def read_report(
    args: tuple[str, ...],
    env: Mapping[str, str],
    remaining: Callable[[], float],
    *,
    allow_error: Callable[[JSON], bool] | None = None,
) -> JSON:
    data = bytearray()
    with subprocess.Popen(
        args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as command:
        try:
            if command.stdout is None:
                raise ValueError("native session report has no output pipe")
            while select.select([command.stdout], [], [], remaining())[0]:
                chunk = os.read(command.stdout.fileno(), min(65536, REPORT_LIMIT + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > REPORT_LIMIT:
                    raise ValueError("native session report is too large")
            else:
                raise TimeoutError("native session report timed out")
            code = command.wait(timeout=remaining())
            if code and (code != 1 or allow_error is None):
                raise ValueError("native session report failed")
        finally:
            if command.poll() is None:
                command.kill()
    reply = json.loads(data)
    if not isinstance(reply, dict):
        raise TypeError("invalid native session report")
    if code and allow_error is not None and not allow_error(reply):
        raise ValueError("native session report failed")
    return reply


def report_environment(env: Mapping[str, str]) -> dict[str, str]:
    return {
        key: env[key]
        for key in ("HOME", "PATH", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME")
        if key in env
    }
