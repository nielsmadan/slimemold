import os
import re
import stat
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from itertools import islice
from pathlib import Path

from slimemold.runtime.child_runs import LogKey, log_key
from slimemold.runtime.launch_records import check_directory, launch_roles, start_notes
from slimemold.runtime.leftover_sessions import (
    MEMBER_LIMIT,
    FileVersion,
    Generation,
    consistent_pair,
    member,
    member_files,
    version,
)
from slimemold.runtime.self_exit import Process, processes

SCAN_LIMIT = 2 * MEMBER_LIMIT
PRUNE_LAUNCHES = 200
PRUNE_LOGS = 200
MAX_LAUNCH_MEMBERS = 2


def cohorts(paths: Iterable[Path]) -> list[list[Path]]:
    launches: dict[tuple[str, str], list[Path]] = defaultdict(list)
    for path in paths:
        match path.name.split("."):
            case [agent, launch_id, _, _, "json"]:
                launches[agent, launch_id].append(path)
    return list(launches.values())


def expired(paths: Sequence[Path], before: int) -> frozenset[Generation] | None:
    if not 1 <= len(paths) <= MAX_LAUNCH_MEMBERS:
        return None
    try:
        members = [member(path) for path in paths]
    except (OSError, TypeError, ValueError, RecursionError):
        return None
    harness = members[0].kind.harness
    expected = launch_roles(harness)
    if (
        len(members) != len(expected)
        or {item.kind for item in members} != expected
        or any(item.ended_at is None or item.ended_at >= before for item in members)
        or not consistent_pair(members)
    ):
        return None
    pins = [pin for item in members for pin in item.generations]
    return frozenset(pins) if len({pin.pid for pin in pins}) == len(pins) else None


def unchanged(paths: Sequence[Path], files: Mapping[Path, FileVersion]) -> bool:
    try:
        return all(version(path.lstat()) == files[path] for path in paths)
    except FileNotFoundError:
        return False


def prune_start_notes(clock: Path, retained_agents: set[str], before: int) -> None:
    with (
        suppress(FileNotFoundError),
        start_notes(clock) as directory,
        os.scandir(directory) as entries,
    ):
        removed = 0
        for entry in islice(entries, SCAN_LIMIT):
            if (match := re.fullmatch(r"([0-9a-f]{32})\.txt", entry.name)) is None:
                continue
            if f"spore-{match[1]}" in retained_agents:
                continue
            with suppress(FileNotFoundError):
                info = entry.stat(follow_symlinks=False)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                    or info.st_nlink != 1
                    or info.st_mtime >= before
                ):
                    continue
                current = os.stat(entry.name, dir_fd=directory, follow_symlinks=False)
                if version(current) != version(info):
                    continue
                os.unlink(entry.name, dir_fd=directory)
                removed += 1
                if removed == PRUNE_LAUNCHES:
                    break


def prune(directory: Path, before: int) -> None:
    try:
        files = member_files(directory, limit=SCAN_LIMIT)
    except FileNotFoundError:
        files = {}
    candidates = [
        (paths, pins) for paths in cohorts(files) if (pins := expired(paths, before)) is not None
    ]
    remaining = set(files)
    if candidates:
        table = processes()
        if os.getpid() not in table:
            raise ValueError("incomplete process snapshot")
        if files != member_files(directory, limit=SCAN_LIMIT):
            return
        dead = (paths for paths, pins in candidates if not any(pin.live(table) for pin in pins))
        for paths in islice(dead, PRUNE_LAUNCHES):
            if unchanged(paths, files):
                for path in paths:
                    path.unlink()
                    remaining.remove(path)
    retained_agents = {path.name.partition(".")[0] for path in remaining}
    prune_start_notes(directory.parent, retained_agents, before)


def old_logs(directory: Path, before: int) -> dict[Path, tuple[LogKey, FileVersion]]:
    check_directory(directory)
    found = {}
    with os.scandir(directory) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            key = log_key(entry.name)
            if key is not None and stat.S_ISREG(info.st_mode) and info.st_mtime < before:
                found[Path(entry.path)] = key, version(info)
                if len(found) == SCAN_LIMIT:
                    break
    return found


def launch_files(directory: Path) -> dict[LogKey, list[Path]]:
    try:
        files = member_files(directory, limit=SCAN_LIMIT)
    except FileNotFoundError:
        return {}
    found = {}
    for paths in cohorts(files):
        agent, launch_id, *_ = paths[0].name.split(".")
        found[agent, launch_id] = paths
    return found


def may_be_live(paths: Iterable[Path], table: Mapping[int, Process]) -> bool:
    try:
        return any(pin.live(table) for path in paths for pin in member(path).generations)
    except FileNotFoundError:
        return False
    except (OSError, TypeError, ValueError, RecursionError):
        return True


def prune_child_runs(directory: Path, launches: Path, before: int) -> None:
    try:
        logs = old_logs(directory, before)
    except FileNotFoundError:
        return
    if not logs:
        return
    records = launch_files(launches)
    table = processes()
    if os.getpid() not in table:
        raise ValueError("incomplete process snapshot")
    ended = (
        (path, seen)
        for path, (key, seen) in logs.items()
        if not may_be_live(records.get(key, ()), table)
    )
    for path, seen in islice(ended, PRUNE_LOGS):
        if unchanged((path,), {path: seen}):
            path.unlink()
