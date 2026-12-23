from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from slimemold import poll_stalled, work

DAY = 24 * poll_stalled.HOUR


@dataclass(frozen=True)
class Overdue:
    key: str
    owner: str
    days: int


def listed(
    config_dir: Path, state: Path, env: Mapping[str, str], now: int
) -> tuple[Overdue, ...] | None:
    try:
        switch = config_dir / poll_stalled.CONFIG
        if poll_stalled.settings(switch) is None:
            return ()
        path = state / poll_stalled.NAME
        if not aged_marks(poll_stalled.load(path), now):
            return ()
        work_config = config_dir / work.CONFIG
        found, settings = work.read_tasks(work_config, env, now)
        if poll_stalled.settings(switch) is None:
            return ()
        if found.value is None or work.settings(work_config) != settings:
            return None
        aged = aged_marks(poll_stalled.load(path), now)
        return matching(found.value, aged, now)
    except (OSError, ValueError, RecursionError):
        return None


def aged_marks(ledger: poll_stalled.Ledger, now: int) -> dict[str, int]:
    return {revision: mark.at for revision, mark in ledger.marks.items() if now - mark.at >= DAY}


def matching(found: work.Tasks, aged: Mapping[str, int], now: int) -> tuple[Overdue, ...]:
    counts = Counter((row.owner, row.task.key) for row in found.identified.values())
    matches = [
        (aged[revision], task.key, task.owner)
        for task in poll_stalled.tasks(found).values()
        if task.in_progress
        and task.key is not None
        and task.owner is not None
        and counts[task.owner, task.key] == 1
        and (revision := task.revision) is not None
        and revision in aged
    ]
    return tuple(Overdue(key, owner, (now - at) // DAY) for at, key, owner in sorted(matches))
