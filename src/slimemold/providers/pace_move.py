import json
import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from pathlib import Path

from slimemold.providers import pace, pace_config
from slimemold.providers.pace_placement import DEFAULT_OUT_AT, Move, move
from slimemold.providers.placement import Seat
from slimemold.providers.provider_record import LIMIT, Outage, Record, lock, valid_provider
from slimemold.providers.provider_record import load as load_outages
from slimemold.runtime.events import STDOUT, Sink, stamp
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name
from slimemold.scheduler.clock_io import CLOCK
from slimemold.scheduler.schedule import Slot

NAME = "pace-move.json"
VERSION = 1


@dataclass(frozen=True)
class Away:
    home: str
    provider: str
    since: str
    room_after_next_day: float
    back: float

    def line(self, name: str) -> str:
        return (
            f"{name} ({self.home} -> {self.provider}, {self.room_after_next_day:+.1f} points "
            f"after the next day's share on {self.since}, back at {self.back:g})"
        )


@dataclass(frozen=True)
class State:
    night: str = ""
    decided: bool = False
    places: Mapping[str, Away] = field(default_factory=dict)
    unfinished: bool = False
    held: Mapping[str, int] = field(default_factory=dict)
    served: Mapping[str, int] = field(default_factory=dict)
    asked: Mapping[str, int] = field(default_factory=dict)

    @property
    def destinations(self) -> dict[str, str]:
        return {name: away.provider for name, away in self.places.items()}

    def for_seats(self, seats: Sequence[Seat]) -> "State":
        places = {
            seat.agent: away
            for seat in seats
            if (away := self.places.get(seat.agent)) is not None
            and seat.row is not None
            and seat.own == away.home
            and away.provider in seat.providers
        }
        return replace(self, places=places)

    def report(self) -> dict[str, object]:
        if not self.places and not self.unfinished:
            return {}
        return {
            "nightly": {
                "night": self.night,
                "decided": self.decided,
                "unfinished": self.unfinished,
                "places": {name: asdict(away) for name, away in self.places.items()},
            }
        }

    def summary(self) -> str | None:
        if not self.places:
            return None
        groups: dict[Away, list[str]] = {}
        for name, away in sorted(self.places.items()):
            groups.setdefault(away, []).append(name)
        agents = ", ".join(away.line(", ".join(names)) for away, names in groups.items())
        label = "Nightly move pending" if self.unfinished else "Nightly move"
        return f"{label}: {agents}."


def decode_away(data: object) -> Away:
    if not isinstance(data, dict):
        raise TypeError("invalid nightly place")
    away = Away(**data)
    if (
        not valid_provider(away.home)
        or not valid_provider(away.provider)
        or away.home == away.provider
        or date.fromisoformat(away.since).isoformat() != away.since
        or not math.isfinite(away.room_after_next_day)
        or not math.isfinite(away.back)
    ):
        raise ValueError("invalid nightly place")
    return away


def load(directory: Path) -> State:
    path = directory / NAME
    try:
        raw = read_file(path, LIMIT, private=True)
        if raw is None:
            return State()
        data = json.loads(raw)
        if data.pop("version") != VERSION:
            raise ValueError("unexpected version")
        places = {name: decode_away(row) for name, row in data.pop("places").items()}
        state = State(places=places, **data)
        if (
            type(state.unfinished) is not bool
            or type(state.decided) is not bool
            or not all(map(valid_name, places))
            or (state.night and date.fromisoformat(state.night).isoformat() != state.night)
            or not all(valid_provider(p) and type(t) is int for p, t in state.held.items())
            or not all(valid_provider(p) and type(t) is int for p, t in state.served.items())
            or not all(valid_name(a) and type(t) is int for a, t in state.asked.items())
        ):
            raise ValueError("unexpected contents")
        return state
    except (
        ValueError,
        OSError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
        OverflowError,
    ):
        raise ValueError(
            f"{path} is unreadable. Correct it or remove it and run slimemold sync."
        ) from None


def save(directory: Path, state: State) -> None:
    if state == State():
        (directory / NAME).unlink(missing_ok=True)
        return
    text = json.dumps({"version": VERSION, **asdict(state)}, sort_keys=True) + "\n"
    replace_file(directory / NAME, text, durable=True)


def enabled(directory: Path) -> bool:
    settings = pace_config.load_settings(directory / pace_config.CONFIG)
    return settings is not None and settings.move is not None


def full(
    items: Mapping[str, pace.Standing], now: float, *, out_at: float = DEFAULT_OUT_AT
) -> dict[str, int]:
    return {
        name: item.resets_at
        for name, item in items.items()
        if item.known
        and item.used is not None
        and item.used >= (pace_config.PERCENT if item.use_up else out_at)
        and item.resets_at is not None
        and item.resets_at > now
    }


def uncovered(
    full: Mapping[str, int],
    items: Mapping[str, pace.Standing],
    recorded: Mapping[str, int],
) -> dict[str, int]:
    return {
        name: reset
        for name, reset in full.items()
        if (item := items.get(name)) is None
        or item.complete
        or (prior := recorded.get(name)) is None
        or reset > prior
    }


def hold_until(directory: Path, state_dir: Path, provider: str, now: float) -> int | None:
    settings = pace_config.load_settings(directory / pace_config.CONFIG)
    if settings is None or settings.move is None:
        return None
    items = pace.standings(state_dir, settings, now)
    prior = load_outages(directory).out.get(provider)
    recorded = {provider: prior.until} if prior and prior.by == CLOCK else {}
    if (item := items.get(provider)) is not None and item.known:
        found = full(items, now, out_at=settings.move.out_at)
        if provider in found:
            return uncovered(found, items, recorded).get(provider, recorded.get(provider))
        if item.complete:
            return None
    return recorded.get(provider)


def unserved(record: Record, state: State, now: float) -> dict[str, Outage]:
    return {
        name: outage
        for name, outage in record.active(now).items()
        if outage.by == CLOCK and state.served.get(name) != outage.since
    }


def clear_changed(directory: Path, known: Collection[str], full: Mapping[str, int]) -> None:
    def kept(state: State) -> dict[str, int]:
        return {
            p: reset for p, reset in state.held.items() if p not in known or full.get(p) == reset
        }

    before = load(directory)
    if before.held == kept(before):
        return
    with lock(directory):
        before = load(directory)
        if before.held != (held := kept(before)):
            save(directory, replace(before, held=held))


def note_asked(directory: Path, slot: Slot) -> None:
    with lock(directory):
        state = load(directory)
        save(directory, replace(state, asked={**state.asked, slot.job.agent: slot.minute}))


def note_served(directory: Path, starts: Mapping[str, int]) -> None:
    with lock(directory):
        state = load(directory)
        save(directory, replace(state, served={**state.served, **starts}))


@dataclass(frozen=True)
class Tonight:
    night: str
    rule: Move
    room: Mapping[str, float | None]
    sink: Sink = STDOUT
    use_up: frozenset[str] = frozenset()

    def due(self, state: State) -> bool:
        return self.night > state.night or (self.night == state.night and not state.decided)

    def decide(
        self, seats: Sequence[Seat], state: State, out: Collection[str]
    ) -> tuple[State, dict[str, object]]:
        previous = state.for_seats(seats)
        destinations = move(
            seats, self.room, previous.destinations, self.rule, out=out, use_up=self.use_up
        )
        places = {}
        changes = {}
        for seat in seats:
            name, home = seat.agent, seat.own
            old = previous.places.get(name)
            before = old.provider if old else home
            after = destinations.get(name, home)
            if before != after:
                changes[name] = {"from": before, "to": after}
            if after == home:
                continue
            if old:
                places[name] = replace(old, provider=after, back=self.rule.back)
            elif (points := self.room.get(home)) is not None:
                places[name] = Away(home, after, self.night, points, self.rule.back)
        decided = all(points is not None for points in self.room.values())
        found = replace(
            state,
            night=self.night,
            decided=decided,
            places=places,
            unfinished=state.unfinished or bool(changes),
        )
        return found, {
            "night": self.night,
            "decided": decided,
            "room_after_next_day": self.room,
            "out": sorted(out),
            "changes": changes,
        }

    def apply(
        self, directory: Path, seats: Sequence[Seat], state: State, out: Collection[str], now: float
    ) -> State:
        found, event = self.decide(seats, state, out)
        if found == state:
            return state
        save(directory, found)
        self.sink.write(stamp({"event": "pace-move", **event}, now))
        return found


def tonight(
    settings: pace_config.Settings | None,
    directory: Path,
    now: float,
    sink: Sink = STDOUT,
    *,
    preview: bool = False,
) -> Tonight | None:
    if settings is None or settings.move is None:
        return None
    local = datetime.fromtimestamp(now, settings.zone)
    night = settings.move.night(local)
    if night is None and not preview:
        return None
    items = pace.standings(directory, settings, now)
    room = {name: pace.room_after_next_day(item, settings, now) for name, item in items.items()}
    use_up = frozenset(name for name, item in items.items() if item.use_up)
    return Tonight(night or local.date().isoformat(), settings.move, room, sink, use_up)
