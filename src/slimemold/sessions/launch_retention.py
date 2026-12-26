import os
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from itertools import islice
from pathlib import Path

from slimemold.runtime.launch_records import Kind, dispatch_roles
from slimemold.runtime.leftover_sessions import (
    MEMBER_LIMIT,
    FileVersion,
    Generation,
    consistent_pair,
    member,
    member_files,
    version,
)
from slimemold.runtime.self_exit import processes

SCAN_LIMIT = 2 * MEMBER_LIMIT
PRUNE_LAUNCHES = 200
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
    expected = {Kind.ANTIGRAVITY} if harness == "antigravity" else dispatch_roles(harness)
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


def prune(directory: Path, before: int) -> None:
    try:
        files = member_files(directory, limit=SCAN_LIMIT)
    except FileNotFoundError:
        return
    candidates = [
        (paths, pins) for paths in cohorts(files) if (pins := expired(paths, before)) is not None
    ]
    if not candidates:
        return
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
