import os
import sqlite3
import subprocess
from pathlib import Path

from slimemold.runtime.leftover_sessions import (
    classify,
    member,
    member_files,
    report,
    snapshot_bindings,
    store_version,
)
from slimemold.runtime.self_exit import processes
from slimemold.spores.attempt_snapshot import Snapshot, read_snapshot, read_version


def inspect(
    directory: Path, store: Path, now: int, *, scratch_dir: Path | None = None
) -> dict[str, object]:
    dispatch = read_snapshot(directory.parent, scratch_dir=scratch_dir, include_jobs=True)
    if dispatch is None:
        return report("partial", {"dispatch_snapshot_unavailable"})
    return inspect_inventory(directory, store, now, dispatch, scratch_dir=scratch_dir)


def inspect_inventory(
    directory: Path, store: Path, now: int, dispatch: Snapshot, *, scratch_dir: Path | None
) -> dict[str, object]:
    try:
        files = member_files(directory)
        if not files:
            raise ValueError("no launch records")
    except (OSError, ValueError):
        return report("unavailable", {"launch_records_unavailable"})
    try:
        members = [member(path) for path in files]
    except (OSError, TypeError, ValueError, RecursionError):
        return report("partial", {"unreadable_launch_record"})
    try:
        source, current = snapshot_bindings(store, scratch_dir=scratch_dir, retry=True)
    except (OSError, TypeError, ValueError, OverflowError, sqlite3.Error):
        return report("unavailable", {"binding_snapshot_unavailable"})
    try:
        table = processes()
        if os.getpid() not in table:
            raise ValueError("incomplete process snapshot")
    except (OSError, ValueError, subprocess.SubprocessError):
        return report("unavailable", {"process_snapshot_unavailable"})
    try:
        stable = source == store_version(store) and files == member_files(directory)
    except (OSError, ValueError):
        stable = False
    if not stable or dispatch["version"] != read_version(directory.parent):
        return report("partial", {"inventory_changed"})
    return classify(members, current, table, now, attempts=dispatch["attempts"])
