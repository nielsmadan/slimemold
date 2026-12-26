from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from slimemold.reviews import poll_stalled, work

DAY = 24 * poll_stalled.HOUR
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Overdue:
    key: str
    owner: str
    days: int


def listed(
    config_dir: Path, state: Path, env: Mapping[str, str], now: datetime
) -> tuple[Overdue, ...] | None:
    now_us = (now.astimezone(UTC) - EPOCH) // datetime.resolution
    now_s = now_us // poll_stalled.MICROSECOND
    try:
        switch = config_dir / poll_stalled.CONFIG
        if poll_stalled.settings(switch) is None:
            return ()
        path = state / poll_stalled.NAME
        if not aged_marks(poll_stalled.load(path), now_s):
            return ()
        work_config = config_dir / work.CONFIG
        found, settings = work.read_tasks(work_config, env, now_s)
        if poll_stalled.settings(switch) is None:
            return ()
        if found.value is None or work.settings(work_config) != settings:
            return None
        aged = aged_marks(poll_stalled.load(path), now_s)
        return matching(found.value, aged, now_us)
    except (OSError, ValueError, RecursionError):
        return None


def aged_marks(ledger: poll_stalled.Ledger, now: int) -> set[str]:
    return {revision for revision, mark in ledger.marks.items() if now - mark.at >= DAY}


def matching(found: work.Tasks, aged: set[str], now_us: int) -> tuple[Overdue, ...]:
    counts = Counter((row.owner, row.task.key) for row in found.identified.values())
    matches = [
        (task.updated_us, task.key, task.owner)
        for task in poll_stalled.tasks(found).values()
        if task.in_progress
        and task.key is not None
        and task.owner is not None
        and task.updated_us is not None
        and counts[task.owner, task.key] == 1
        and (revision := task.revision) is not None
        and revision in aged
    ]
    return tuple(
        Overdue(key, owner, (now_us - updated) // (DAY * poll_stalled.MICROSECOND))
        for updated, key, owner in sorted(matches)
    )
