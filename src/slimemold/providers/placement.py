from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class Seat:
    agent: str
    own: str
    row: str | None = None
    providers: tuple[str, ...] = ()


def fewest(open_: Sequence[str], *counts: Mapping[str, int]) -> str:
    return min(open_, key=lambda provider: [count.get(provider, 0) for count in counts])


def shares(
    rows: Mapping[str, Sequence[Seat]], open_: Sequence[str], kept: Mapping[str, str]
) -> dict[str, Counter[str]]:
    total: Counter[str] = Counter()
    found = {}
    for row, seats in rows.items():
        here = Counter(kept[seat.agent] for seat in seats if seat.agent in kept)
        each, extra = divmod(len(seats), len(open_))
        # The odd ones go where fewest are, so that single agents of many rows do not pile up.
        larger = sorted(open_, key=lambda provider: (total[provider], -here[provider]))[:extra]
        found[row] = Counter({provider: each + (provider in larger) for provider in open_})
        total.update(found[row])
    return found


def within(
    rows: Mapping[str, Sequence[Seat]], limits: Mapping[str, Counter[str]], kept: Mapping[str, str]
) -> dict[str, str]:
    found = {}
    for row, seats in rows.items():
        left = limits[row].copy()
        for seat in seats:
            provider = kept.get(seat.agent)
            if provider is not None and left[provider] > 0:
                left[provider] -= 1
                found[seat.agent] = provider
        free = list(left.elements())
        for seat in seats:
            if seat.agent not in found:
                found[seat.agent] = free.pop(0)
    return found


def joined(
    rows: Mapping[str, Sequence[Seat]], open_: Sequence[str], kept: Mapping[str, str]
) -> dict[str, str]:
    found = dict(kept)
    for seats in rows.values():
        for seat in seats:
            if seat.agent not in found:
                here = Counter(found[one.agent] for one in seats if one.agent in found)
                found[seat.agent] = fewest(open_, here, Counter(found.values()))
    return found


def place(
    seats: Sequence[Seat],
    out: Collection[str],
    previous: Mapping[str, str],
    *,
    changed: bool,
    nightly: Mapping[str, str] | None = None,
) -> dict[str, str | None]:
    planned = nightly or {}
    displaced = sorted(
        (seat for seat in seats if planned.get(seat.agent, seat.own) in out),
        key=lambda seat: seat.agent,
    )
    rows: dict[str, list[Seat]] = {}
    for seat in displaced:
        if seat.row is not None:
            rows.setdefault(seat.row, []).append(seat)
    known = next((seat.providers for seat in displaced if seat.row is not None), ())
    open_ = sorted(provider for provider in known if provider not in out)
    if not open_:
        return dict.fromkeys(seat.agent for seat in displaced)
    kept = {
        seat.agent: previous[seat.agent]
        for seat in displaced
        if seat.row is not None and previous.get(seat.agent) in open_
    }
    ordered = dict(sorted(rows.items()))
    found = (
        within(ordered, shares(ordered, open_, kept), kept)
        if changed
        else joined(ordered, open_, kept)
    )
    return {seat.agent: found.get(seat.agent) for seat in displaced}
