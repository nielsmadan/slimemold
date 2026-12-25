import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from slimemold.bellhop_reason import reasons
from slimemold.files import read_file, replace_file
from slimemold.layout import Agent, valid_name
from slimemold.placement import Seat, place
from slimemold.provider_record import Record, load, lock, save, valid_provider
from slimemold.provider_started import changing
from slimemold.sync import Settings, merge_config, render_agent, schedule_rows, with_reason

NAME = "provider-out.sides.json"
FAILED = "provider-out.failed"
FAILED_LIMIT = 64
VERSION = 1
LIMIT = 4 * 1024 * 1024
LOCK_SECONDS = 2
TRY_EVERY = 30 * 60


@dataclass(frozen=True)
class Side:
    provider: str
    entry: str


@dataclass(frozen=True)
class Sides:
    agent: str
    row: str | None
    sides: tuple[Side, ...]
    held: str
    scheduled: bool

    @property
    def seat(self) -> Seat:
        providers = tuple(side.provider for side in self.sides)
        return Seat(self.agent, providers[0], self.row, providers)

    def on(self, provider: str | None) -> Side | None:
        return next((side for side in self.sides if side.provider == provider), None)


type Counted = Callable[[Sequence[str]], Mapping[str, int]]


@dataclass(frozen=True)
class Returned:
    before: Record
    after: Record


def sides(agent: Agent, settings: Settings) -> Sides:
    return Sides(
        agent.name,
        agent.strength,
        tuple(
            Side(engine.provider, render_agent(agent, settings, engine)) for engine in agent.engines
        ),
        render_agent(agent, settings, None),
        bool(schedule_rows(agent)),
    )


def keep(directory: Path, settings: Settings, agents: Sequence[Agent]) -> None:
    found = [asdict(sides(agent, settings)) for agent in agents]
    text = json.dumps({"version": VERSION, "agents": found}) + "\n"
    replace_file(directory / NAME, text, durable=True)


def decode_side(value: object) -> Side:
    if (
        not isinstance(value, dict)
        or value.keys() != {"provider", "entry"}
        or not valid_provider(value["provider"])
        or not isinstance(value["entry"], str)
    ):
        raise ValueError("unexpected contents")
    return Side(value["provider"], value["entry"])


def decode_agent(value: object) -> Sides:
    if (
        not isinstance(value, dict)
        or value.keys() != {"agent", "row", "sides", "held", "scheduled"}
        or not isinstance(value["agent"], str)
        or not valid_name(value["agent"])
        or not isinstance(value["row"], str | None)
        or not isinstance(value["sides"], list)
        or not value["sides"]
        or not isinstance(value["held"], str)
        or type(value["scheduled"]) is not bool
    ):
        raise ValueError("unexpected contents")
    found = tuple(map(decode_side, value["sides"]))
    return Sides(value["agent"], value["row"], found, value["held"], value["scheduled"])


def kept(directory: Path) -> tuple[Sides, ...]:
    path = directory / NAME
    try:
        raw = read_file(path, LIMIT, private=True)
        if raw is None:
            raise ValueError("it is missing")
        data = json.loads(raw)
        if (
            not isinstance(data, dict)
            or data.get("version") != VERSION
            or not isinstance(data.get("agents"), list)
        ):
            raise ValueError("unexpected contents")
        return tuple(map(decode_agent, data["agents"]))
    except (ValueError, OSError, RecursionError) as exc:
        raise ValueError(
            f"agents whose provider is back cannot be put back from {path} ({exc}); "
            "run `slimemold sync`"
        ) from None


def after_return(
    record: Record, fleet: Sequence[Sides], now: float, messages: Counted
) -> tuple[Record, list[str]]:
    out = record.active(now)
    places = place([found.seat for found in fleet], out, record.moved, changed=True)
    chosen = {
        found.agent: found.on(places.get(found.agent, found.sides[0].provider)) for found in fleet
    }
    waiting = {
        found.agent: [side.provider for side in found.sides]
        for found in fleet
        if chosen[found.agent] is None
    }
    freed = {
        found.agent: found.scheduled
        for found in fleet
        if found.agent in record.waiting and found.agent not in waiting
    }
    counts = messages(list(freed)) if freed else {}
    # A count Bellhop does not give starts only an agent that nothing else would start.
    wanted = {name for name, scheduled in freed.items() if counts.get(name, not scheduled)}
    due = {*record.returned, *wanted} - waiting.keys()
    after = Record(
        out,
        {name: provider for name, provider in places.items() if provider is not None},
        waiting,
        tuple(sorted(due & chosen.keys())),
    )
    said = reasons(after)
    entries = [
        with_reason(found.held, said.get(found.agent))
        if (side := chosen[found.agent]) is None
        else side.entry
        for found in fleet
    ]
    return after, entries


def to_do(record: Record, now: float) -> bool:
    return record.unfinished or record.active(now).keys() != record.out.keys()


def first_failure(directory: Path, now: float) -> bool:
    path = directory / FAILED
    current = str(int(now) // TRY_EVERY).encode()
    if read_file(path, FAILED_LIMIT, private=True) == current:
        return False
    replace_file(path, current.decode())
    return True


def put_back(
    directory: Path, bellhop: Path, clock: Callable[[], float], messages: Counted
) -> Returned | None:
    if not to_do(load(directory), clock()):
        return None
    with lock(directory, LOCK_SECONDS):
        before = load(directory)
        if not to_do(before, clock()):
            return None
        fleet = kept(directory)
        after, entries = after_return(before, fleet, clock(), messages)
        if bellhop.is_symlink():
            raise ValueError(f"refusing to replace symlink: {bellhop}")
        existing = bellhop.read_bytes().decode("utf-8")
        merged = merge_config(existing, entries)
        places = {
            found.agent: None
            if found.agent in after.waiting
            else after.moved.get(found.agent, found.sides[0].provider)
            for found in fleet
        }
        if merged != existing:
            with changing(directory, places, clock):
                replace_file(bellhop, merged)
        save(directory, after)
        return Returned(before, after)
