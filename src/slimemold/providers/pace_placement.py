import math
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from slimemold.providers.placement import Seat
from slimemold.runtime.layout import daily_time, valid_name

PERCENT = 100
DEFAULT_OUT_AT = 99


@dataclass(frozen=True)
class Move:
    at: time = time(3, 50)
    latest: time = time(5)
    leave: float = 0
    back: float = 5
    stay: frozenset[str] = frozenset()
    out_at: float = DEFAULT_OUT_AT

    def night(self, local: datetime) -> str | None:
        now = local.time()
        if self.at < self.latest:
            return local.date().isoformat() if self.at <= now < self.latest else None
        if now >= self.at:
            return local.date().isoformat()
        return (local.date() - timedelta(days=1)).isoformat() if now < self.latest else None


def parse_move(data: object) -> Move:
    if not isinstance(data, dict) or data.keys() - {
        "at",
        "latest",
        "leave",
        "back",
        "stay",
        "out_at",
    }:
        raise ValueError("move: expected a table of at, latest, leave, back, stay and out_at")
    at = time.fromisoformat(daily_time(data, "at") or "03:50")
    latest = time.fromisoformat(daily_time(data, "latest") or "05:00")
    if at == latest:
        raise ValueError("move: at and latest must differ")
    leave, back = data.get("leave", 0), data.get("back", 5)
    if not all(type(value) in (float, int) and math.isfinite(value) for value in (leave, back)):
        raise ValueError("move: leave and back must be finite numbers")
    if back <= max(0, leave):
        raise ValueError("move: back must be positive and above leave")
    out_at = data.get("out_at", DEFAULT_OUT_AT)
    if type(out_at) not in (float, int) or not math.isfinite(out_at) or not 0 < out_at <= PERCENT:
        raise ValueError("move: out_at must be above 0 and up to 100")
    stay = data.get("stay", [])
    if not isinstance(stay, list) or not all(isinstance(s, str) and valid_name(s) for s in stay):
        raise ValueError("move: stay must be a list of agent names")
    return Move(at, latest, leave, back, frozenset(stay), out_at)


def spread(
    moving: Sequence[Seat], room: Mapping[str, float], kept: Mapping[str, str]
) -> dict[str, str]:
    providers = {p for seat in moving for p in seat.providers if p in room and p != seat.own}
    counts = Counter(kept.values())
    total = len(moving) + sum(counts[p] for p in providers)
    weight = sum(room[p] for p in providers)
    share = {p: total * room[p] / weight for p in providers}
    places = dict(kept)
    for seat in moving:
        choices = sorted(p for p in seat.providers if p in providers and p != seat.own)
        provider = max(choices, key=lambda p: share[p] - counts[p])
        places[seat.agent] = provider
        counts[provider] += 1
    return places


def move(  # noqa: PLR0913
    seats: Sequence[Seat],
    room: Mapping[str, float | None],
    previous: Mapping[str, str],
    limits: Move = Move(),
    *,
    out: Collection[str] = (),
    use_up: Collection[str] = (),
) -> dict[str, str]:
    """Return only the agents away from home, using room after the coming day's share."""
    open_ = {
        p: value
        for p, value in room.items()
        if value is not None and value > max(0, limits.leave) and p not in out
    }
    kept = {
        seat.agent: provider
        for seat in seats
        if (provider := previous.get(seat.agent, seat.own)) in seat.providers
        and provider != seat.own
    }
    moving: list[Seat] = []
    for seat in sorted(seats, key=lambda one: one.agent):
        name, own = seat.agent, seat.own
        if seat.row is None:
            continue
        if name in limits.stay:
            if own not in out:
                kept.pop(name, None)
            continue
        current = kept.get(name, own)
        home, here = room.get(own), room.get(current)
        if home is None or here is None or (name in kept and current in out):
            continue
        if current in use_up and current not in out:
            continue
        if name in kept and home >= limits.back and own not in out:
            del kept[name]
        elif (name in kept and here > max(0, limits.leave)) or (
            name not in kept and home > limits.leave
        ):
            continue
        elif open_.keys() & (set(seat.providers) - {own}):
            kept.pop(name, None)
            moving.append(seat)
    return spread(moving, open_, kept)
