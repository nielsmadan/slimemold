import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from slimemold.fleet_cycle.cycle_record import ID, count, plain, read, write
from slimemold.runtime.layout import valid_name
from slimemold.scheduler.journal import Journal, issued
from slimemold.scheduler.schedule import Cron, Job, Slot, recovery_deadline

NAME = "restart.json"
VERSION = 1
CONTINUES_FOR = 60 * 60
WHAT = "restart record"
REMEDY = "Move it away to begin a new restart."
ANY_MINUTE = Cron.parse("* * * * *")
LocalTime = Callable[[float], datetime]


@dataclass(frozen=True)
class Round:
    id: str
    written_at: int
    everyone: bool
    begun: Mapping[str, tuple[int, ...]] = field(default_factory=dict)


def slot_at(agent: str, minute: int, localtime: LocalTime = datetime.fromtimestamp) -> Slot:
    return Slot(Job(agent, "restart", ANY_MINUTE), minute, localtime)


def decode(text: str) -> Round:
    data = json.loads(text)
    if not isinstance(data, dict) or "version" not in data:
        raise ValueError("unexpected restart record")
    if type(data["version"]) is not int or data["version"] != VERSION:
        raise ValueError(f"written by another version of this command ({plain(data['version'])})")
    if data.keys() != {"version", "id", "written_at", "everyone", "begun"}:
        raise ValueError("unexpected restart record")
    begun = data["begun"]
    if (
        not isinstance(data["id"], str)
        or not re.fullmatch(ID, data["id"])
        or not count(data["written_at"])
        or type(data["everyone"]) is not bool
        or not isinstance(begun, dict)
        or not all(
            valid_name(agent)
            and isinstance(minutes, list)
            and minutes
            and all(count(minute) for minute in minutes)
            for agent, minutes in begun.items()
        )
    ):
        raise ValueError("unexpected restart record")
    return Round(
        data["id"],
        data["written_at"],
        data["everyone"],
        {agent: tuple(minutes) for agent, minutes in begun.items()},
    )


def load(directory: Path) -> Round | None:
    return read(directory / NAME, decode, WHAT, REMEDY)


def save(directory: Path, current: Round) -> None:
    document = {
        "version": VERSION,
        "id": current.id,
        "written_at": current.written_at,
        "everyone": current.everyone,
        "begun": dict(current.begun),
    }
    write(directory / NAME, json.dumps(document, sort_keys=True) + "\n", WHAT)


def slots_of(
    current: Round, agent: str, localtime: LocalTime = datetime.fromtimestamp
) -> list[Slot]:
    return [slot_at(agent, minute, localtime) for minute in current.begun.get(agent, ())]


def unanswered(current: Round, agent: str, journal: Journal) -> list[Slot]:
    return [
        slot
        for slot in slots_of(current, agent)
        if not journal.fired(slot) and issued(journal.pending(slot))
    ]


def restarted(current: Round, agent: str, journal: Journal) -> bool:
    return any(journal.fired(slot) for slot in slots_of(current, agent))


def unfinished(current: Round, journal: Journal, now: float) -> list[Slot]:
    return [
        slot
        for agent in sorted(current.begun)
        for slot in unanswered(current, agent, journal)
        if now < recovery_deadline(slot.minute)
    ]


def continues(found: Round | None, now: float, *, everyone: bool) -> bool:
    return (
        found is not None
        and 0 <= now - found.written_at < CONTINUES_FOR
        and (found.everyone or not everyone)
    )


def joined(
    found: Round | None, journal: Journal, now: float, new_id: str, *, everyone: bool
) -> Round:
    if found is not None and continues(found, now, everyone=everyone):
        return found
    begun: dict[str, tuple[int, ...]] = {}
    for slot in [] if found is None else unfinished(found, journal, now):
        begun[slot.job.agent] = (*begun.get(slot.job.agent, ()), slot.minute)
    return Round(new_id, int(now), everyone, begun)


def with_begun(current: Round, slot: Slot, journal: Journal, now: float) -> Round:
    agent = slot.job.agent
    minutes = {open_.minute for open_ in unanswered(current, agent, journal)} | {slot.minute}
    begun = {**current.begun, agent: tuple(sorted(minutes))}
    return replace(current, written_at=int(now), begun=begun)


def without(current: Round, agent: str) -> Round:
    begun = {name: minutes for name, minutes in current.begun.items() if name != agent}
    return replace(current, begun=begun)


def open_slots(directory: Path, now: float) -> list[Slot]:
    found = load(directory)
    return [] if found is None else unfinished(found, Journal(directory), now)


def under_way(directory: Path, agent: str, now: float) -> bool:
    try:
        return any(slot.job.agent == agent for slot in open_slots(directory, now))
    except (OSError, ValueError):
        return False
