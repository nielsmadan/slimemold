import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from slimemold.config.sync import (
    Settings,
    has_wake_command,
    managed_agents,
    merge_config,
    render_agent,
    with_reason,
)
from slimemold.providers import pace_move
from slimemold.providers.bellhop_reason import reasons
from slimemold.providers.placement import Seat, place
from slimemold.providers.provider_record import Record, load, lock, save, valid_provider
from slimemold.providers.provider_started import changing
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import Agent, valid_name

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


def sides(agent: Agent, settings: Settings, *, config_path: Path | None = None) -> Sides:
    starts = (
        agent.keepalive
        or agent.wake is not None
        or (agent.restart is not None and not agent.restart_only_idle)
    )
    return Sides(
        agent.name,
        agent.strength,
        tuple(
            Side(engine.provider, render_agent(agent, settings, engine, config_path=config_path))
            for engine in agent.engines
        ),
        render_agent(agent, settings, None, config_path=config_path),
        starts,
    )


def keep(
    directory: Path,
    settings: Settings,
    agents: Sequence[Agent],
    *,
    config_path: Path | None = None,
) -> None:
    found = [asdict(sides(agent, settings, config_path=config_path)) for agent in agents]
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


def kept(directory: Path, *, preview: bool = False) -> tuple[Sides, ...]:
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
        if preview:
            raise ValueError(
                f"cannot preview the nightly move without {path} ({exc}); run `slimemold sync` first"
            ) from None
        raise ValueError(
            f"agents whose provider is back cannot be put back from {path} ({exc}); "
            "run `slimemold sync`"
        ) from None


def after_return(
    record: Record,
    fleet: Sequence[Sides],
    now: float,
    messages: Counted,
    nightly: pace_move.State | None = None,
) -> tuple[Record, list[str]]:
    out = record.active(now)
    seats = [found.seat for found in fleet]
    planned = nightly.for_seats(seats).destinations if nightly else {}
    places = place(
        seats,
        out,
        record.moved,
        changed=record.unfinished or out.keys() != record.out.keys(),
        nightly=planned,
    )
    effective = {**planned, **places}
    chosen = {
        found.agent: found.on(effective.get(found.agent, found.sides[0].provider))
        for found in fleet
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


def needs_render(
    record: Record, now: float, nightly: pace_move.State, tonight: pace_move.Tonight | None
) -> bool:
    return (
        to_do(record, now) or nightly.unfinished or (tonight is not None and tonight.due(nightly))
    )


def first_failure(directory: Path, now: float) -> bool:
    path = directory / FAILED
    current = str(int(now) // TRY_EVERY).encode()
    if read_file(path, FAILED_LIMIT, private=True) == current:
        return False
    replace_file(path, current.decode())
    return True


def put_back(
    directory: Path,
    bellhop: Path,
    clock: Callable[[], float],
    messages: Counted,
    *,
    tonight: pace_move.Tonight | None = None,
) -> Returned | None:
    if not needs_render(load(directory), clock(), pace_move.load(directory), tonight):
        return None
    with lock(directory, LOCK_SECONDS):
        before = load(directory)
        now = clock()
        nightly = pace_move.load(directory)
        if not needs_render(before, now, nightly, tonight):
            return None
        fleet = kept(directory)
        if bellhop.is_symlink():
            raise ValueError(f"refusing to replace symlink: {bellhop}")
        existing = bellhop.read_bytes().decode("utf-8")
        saved_managed = {
            found.agent
            for found in fleet
            if any(has_wake_command(side.entry) for side in found.sides)
            or has_wake_command(found.held)
        }
        current_managed = {
            name
            for name, entry in managed_agents(existing).items()
            if isinstance(entry, dict) and "wake_command" in entry
        }
        if saved_managed != current_managed:
            raise ValueError(
                "saved provider-out entries disagree with bellhop.toml on wake_command; "
                "run slimemold sync"
            )
        if tonight is not None and tonight.due(nightly):
            nightly = tonight.apply(
                directory, [one.seat for one in fleet], nightly, before.active(now), now
            )
        returning = to_do(before, now)
        if not returning and not nightly.unfinished:
            return None
        after, entries = after_return(before, fleet, now, messages, nightly)
        merged = merge_config(existing, entries)
        effective = {**nightly.destinations, **after.moved}
        places = {
            found.agent: None
            if found.agent in after.waiting
            else effective.get(found.agent, found.sides[0].provider)
            for found in fleet
        }
        if merged != existing:
            with changing(directory, places, clock):
                replace_file(bellhop, merged)
        if before != after:
            save(directory, after)
        if nightly.unfinished:
            pace_move.save(directory, replace(nightly, unfinished=False))
        return Returned(before, after) if returning else None
