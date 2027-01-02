import calendar
import hashlib
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from slimemold.diagnostics.alerts import Alert, lock
from slimemold.providers.pace_config import PERCENT, Settings, Subscription, UseUp, load_settings
from slimemold.reviews import task_list
from slimemold.runtime.files import read_file, replace_file

NAME = "pace.json"
LOCK = "pace.lock"
LEVELS = ("ok", "slow", "stop")
DAY_MINUTES = 24 * 60
WEEK_MINUTES = 7 * DAY_MINUTES
WEEK = WEEK_MINUTES * 60
MIN_MONTH_MINUTES = 28 * DAY_MINUTES
MAX_MONTH_MINUTES = 31 * DAY_MINUTES
LIMIT = 1024 * 1024


_UNSET = object()


@dataclass(frozen=True)
class Standing:
    subscription: str
    level: str
    known: bool
    used: float | None
    room: float | None
    resets_at: int | None
    fetched_at: int | None
    full_until: int | None
    pinned_until: int | None
    window: str | None = None
    surplus: bool = False
    use_up: bool = False
    reserve_until: int | None = None
    complete: bool = field(default=True, compare=False, repr=False)
    current: bool = field(default=True, compare=False, repr=False)
    tomorrow_room: object = field(default=_UNSET, compare=False, repr=False)
    kept_until: int | None = field(default=None, compare=False, repr=False)
    opens_at: int | None = field(default=None, compare=False, repr=False)


PUBLIC_FIELDS = (
    "subscription",
    "level",
    "known",
    "used",
    "room",
    "resets_at",
    "fetched_at",
    "full_until",
    "pinned_until",
    "window",
    "surplus",
    "use_up",
    "reserve_until",
)


@dataclass(frozen=True)
class Figure:
    used: float
    resets_at: int
    fetched_at: int
    full_until: int | None
    started_at: int | None = None


@dataclass(frozen=True)
class Sample:
    weekly: Figure | None = None
    monthly: Figure | None = None


@dataclass(frozen=True)
class WindowStanding:
    window: str
    level: str
    known: bool
    used: float | None
    room: float | None
    resets_at: int | None
    fetched_at: int | None
    full_until: int | None
    start: int | None = None
    tomorrow_room: float | None = None
    assumed: bool = False
    current: bool = False
    use_up: bool = False
    kept_until: int | None = None
    reserve: bool = False


@dataclass(frozen=True)
class Entry:
    source: str
    figures: tuple[Figure, ...] = ()
    level: str = "ok"
    unknown_since: int | None = None
    pending: str | None = None
    monthly_figures: tuple[Figure, ...] = ()


@dataclass(frozen=True)
class Pin:
    level: str
    until: int


@dataclass(frozen=True)
class State:
    entries: dict[str, Entry]
    pins: dict[str, Pin]
    surplus: frozenset[str] = frozenset()


def timestamp(value: object) -> int:
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("invalid timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp needs an offset")
    return int(parsed.timestamp())


def percent(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < math.inf:
        raise ValueError("invalid percentage")
    return float(min(value, PERCENT))


def shift_month(epoch: int, months: int) -> int:
    at = datetime.fromtimestamp(epoch, UTC)
    total = at.year * 12 + (at.month - 1) + months
    year, month = divmod(total, 12)
    month += 1
    last_day = calendar.monthrange(year, month)[1]
    return int(at.replace(year=year, month=month, day=min(at.day, last_day)).timestamp())


def windows(rows: list[object], key: str) -> list[dict[str, object]]:
    prefix = key.removesuffix("*")
    return [
        row
        for row in rows
        if isinstance(row, dict)
        and isinstance(name := row.get("key"), str)
        and (name.startswith(prefix) if key.endswith("*") else name == key)
    ]


def short_until(rows: list[object], sub: Subscription) -> int | None:
    if sub.short is None:
        return None
    matches = [
        row
        for row in windows(rows, sub.short)
        if (type(duration := row.get("duration_minutes")) is int and 0 < duration < DAY_MINUTES)
        or (duration is None and not sub.short.endswith("*"))
    ]
    if len(matches) != 1:
        return None
    try:
        if percent(matches[0].get("used_percent")) >= sub.short_limit:
            return timestamp(matches[0].get("resets_at"))
    except (ValueError, OverflowError, OSError):
        return None
    return None


def window_figure(
    rows: list[object],
    key: str,
    fetched: int,
    full: int | None,
    *,
    monthly: bool,
) -> Figure | None:
    if monthly:
        matches = [
            w
            for w in windows(rows, key)
            if (duration := w.get("duration_minutes")) is None
            or (type(duration) is int and MIN_MONTH_MINUTES <= duration <= MAX_MONTH_MINUTES)
        ]
    else:
        matches = [w for w in windows(rows, key) if w.get("duration_minutes") == WEEK_MINUTES]
    if len(matches) != 1:
        return None
    try:
        used = percent(matches[0].get("used_percent"))
        raw_reset = matches[0].get("resets_at")
        if raw_reset is None and used == 0:
            reset = shift_month(fetched, 1) if monthly else fetched + WEEK
            return Figure(used, reset, fetched, full, started_at=fetched if monthly else None)
        return Figure(used, timestamp(raw_reset), fetched, full)
    except (ValueError, OverflowError, OSError):
        return None


def figure(results: list[object], sub: Subscription, now: float) -> Sample:
    matches = [
        row
        for row in results
        if isinstance(row, dict)
        and row.get("provider") == sub.provider
        and isinstance(account := row.get("account"), dict)
        and account.get("id") == sub.account
    ]
    if len(matches) != 1:
        return Sample()
    row = matches[0]
    data = row.get("data")
    if (
        row.get("scope") != "subscription"
        or not isinstance(data, dict)
        or not isinstance(rows := data.get("windows"), list)
    ):
        return Sample()
    try:
        fetched = timestamp(row.get("fetched_at"))
    except (ValueError, OverflowError, OSError):
        return Sample()
    if fetched > now:
        return Sample()
    full = short_until(rows, sub)
    weekly = (
        window_figure(rows, sub.weekly, fetched, full, monthly=False)
        if sub.weekly is not None
        else None
    )
    monthly = (
        window_figure(rows, sub.monthly, fetched, full, monthly=True)
        if sub.monthly is not None
        else None
    )
    return Sample(weekly, monthly)


def results(settings: Settings, env: Mapping[str, str]) -> list[object]:
    try:
        raw = task_list.output(settings.command, env)
        doc = json.loads(raw.decode(), parse_constant=task_list.invalid_number)
    except (ValueError, OSError, RecursionError):
        return []
    if (
        isinstance(doc, dict)
        and type(doc.get("version")) is int
        and doc["version"] == 1
        and doc.get("kind") == "usage_limits"
        and doc.get("diagnostic") is None
        and isinstance(rows := doc.get("results"), list)
    ):
        return rows
    return []


def pacing_date(settings: Settings, at: float) -> int:
    local = datetime.fromtimestamp(at, settings.zone)
    return local.date().toordinal() - int(local.time() < settings.day_start)


def day(settings: Settings, now: float, resets_at: int) -> int:
    return min(7, max(1, pacing_date(settings, now) - pacing_date(settings, resets_at - WEEK) + 1))


def month_day(
    settings: Settings, now: float, resets_at: int, *, start: int | None = None
) -> tuple[int, int]:
    begin = shift_month(resets_at, -1) if start is None else start
    total = (
        datetime.fromtimestamp(resets_at, UTC).date() - datetime.fromtimestamp(begin, UTC).date()
    ).days
    current = min(total, max(1, pacing_date(settings, now) - pacing_date(settings, begin) + 1))
    return current, total


def window_share(
    kind: str, settings: Settings, now: float, resets_at: int, *, start: int | None = None
) -> float:
    if kind == "monthly":
        current, total = month_day(settings, now, resets_at, start=start)
        return current * PERCENT / total
    return day(settings, now, resets_at) * PERCENT / 7


def next_day_share(
    kind: str,
    settings: Settings,
    now: float,
    resets_at: int,
    *,
    start: int | None = None,
) -> float:
    if kind == "monthly":
        current, total = month_day(settings, now, resets_at, start=start)
        return min(total, current + 1) * PERCENT / total
    return min(7, day(settings, now, resets_at) + 1) * PERCENT / 7


def room_after_next_day(standing: Standing, settings: Settings, now: float) -> float | None:
    if standing.tomorrow_room is not _UNSET:
        return standing.tomorrow_room if isinstance(standing.tomorrow_room, float) else None
    if not standing.known or standing.used is None or standing.resets_at is None:
        return None
    kind = "monthly" if standing.window == "monthly" else "weekly"
    return next_day_share(kind, settings, now, standing.resets_at) - standing.used


def level(share: float, used: float, sub: Subscription) -> str:
    if used >= share - sub.stop:
        return "stop"
    return "slow" if used >= share - sub.slow else "ok"


def window_level(
    usual: str, used: float, rule: UseUp | None, seconds_left: float
) -> tuple[str, bool]:
    if rule is None or not 0 < seconds_left <= rule.hours * 3600:
        return usual, False
    return "ok" if used < PERCENT - rule.leave else "stop", True


def window_standing(
    kind: str,
    name: str,
    entry: Entry,
    settings: Settings,
    now: float,
) -> WindowStanding:
    figures = entry.monthly_figures if kind == "monthly" else entry.figures
    if not figures:
        return WindowStanding(kind, entry.level, False, None, None, None, None, None)
    sample = figures[-1]
    reset = sample.resets_at
    full = sample.full_until if sample.full_until is not None and now < sample.full_until else None
    if kind == "monthly":
        next_reset = shift_month(reset, 1)
        bridge_end = min(next_reset - 1, reset + settings.max_age_minutes * 60)
        if reset <= now <= bridge_end:
            room = window_share(kind, settings, now, next_reset, start=reset)
            tomorrow = next_day_share(kind, settings, now, next_reset, start=reset)
            return WindowStanding(
                kind,
                "ok",
                True,
                0.0,
                room,
                next_reset,
                sample.fetched_at,
                full,
                start=reset,
                tomorrow_room=tomorrow,
                assumed=True,
            )
        if now >= reset:
            return WindowStanding(
                kind, entry.level, False, sample.used, None, reset, sample.fetched_at, full
            )
    elif reset <= now < reset + WEEK:
        next_reset = reset + WEEK
        room = window_share(kind, settings, now, next_reset)
        tomorrow = next_day_share(kind, settings, now, next_reset)
        return WindowStanding(
            kind,
            "ok",
            True,
            0.0,
            room,
            next_reset,
            sample.fetched_at,
            full,
            tomorrow_room=tomorrow,
        )
    if not 0 <= now - sample.fetched_at <= settings.max_age_minutes * 60:
        return WindowStanding(
            kind, entry.level, False, sample.used, None, reset, sample.fetched_at, full
        )
    used = max(
        item.used for item in figures if 0 <= now - item.fetched_at <= settings.max_age_minutes * 60
    )
    start = sample.started_at if kind == "monthly" else None
    share = window_share(kind, settings, now, reset, start=start)
    tomorrow = next_day_share(kind, settings, now, reset, start=start) - used
    sub = settings.subscriptions[name]
    usual = level(share, used, sub)
    level_, last_hours = window_level(usual, used, settings.use_up, reset - now)
    reserve = sub.reserve is not None and not last_hours and used >= PERCENT - sub.reserve
    return WindowStanding(
        kind,
        level_,
        True,
        used,
        share - used,
        reset,
        sample.fetched_at,
        full,
        start=start,
        tomorrow_room=tomorrow,
        current=True,
        use_up=last_hours and level_ == "ok",
        kept_until=reset if (last_hours and level_ == "stop") or reserve else None,
        reserve=reserve,
    )


def single_standing(name: str, one: WindowStanding) -> Standing:
    return Standing(
        name,
        one.level,
        one.known,
        one.used,
        one.room,
        one.resets_at,
        one.fetched_at,
        one.full_until,
        None,
        one.window if one.fetched_at is not None else None,
        use_up=one.use_up,
        complete=one.known,
        current=one.current,
        tomorrow_room=one.tomorrow_room,
    )


def combine_standings(
    name: str, entry: Entry, weekly: WindowStanding, monthly: WindowStanding
) -> Standing:
    full = max((f for f in (weekly.full_until, monthly.full_until) if f is not None), default=None)
    if not weekly.known or not monthly.known:
        known = weekly if weekly.known else (monthly if monthly.known else None)
        if known is not None and (
            known.level != "ok" or (known.used is not None and known.used >= PERCENT)
        ):
            return Standing(
                name,
                known.level,
                True,
                known.used,
                known.room,
                known.resets_at,
                known.fetched_at,
                full,
                None,
                known.window,
                complete=False,
                tomorrow_room=None,
            )
        unknowns = [item for item in (weekly, monthly) if not item.known]
        if any(item.fetched_at is None for item in unknowns):
            return Standing(
                name,
                entry.level,
                False,
                None,
                None,
                None,
                None,
                full,
                None,
                None,
                complete=False,
                tomorrow_room=None,
            )
        stale = min(unknowns, key=lambda item: item.fetched_at or 0)
        return Standing(
            name,
            entry.level,
            False,
            stale.used,
            None,
            stale.resets_at,
            stale.fetched_at,
            full,
            None,
            stale.window,
            complete=False,
            tomorrow_room=None,
        )
    if (
        weekly.used is None
        or monthly.used is None
        or weekly.room is None
        or monthly.room is None
        or weekly.resets_at is None
        or monthly.resets_at is None
    ):
        return Standing(
            name,
            entry.level,
            False,
            None,
            None,
            None,
            None,
            full,
            None,
            None,
            complete=False,
            tomorrow_room=None,
        )
    weekly_full = weekly.used >= PERCENT
    monthly_full = monthly.used >= PERCENT
    if weekly_full and monthly_full:
        chosen = monthly if monthly.resets_at >= weekly.resets_at else weekly
    elif monthly_full:
        chosen = monthly
    elif weekly_full:
        chosen = weekly
    else:
        stricter = LEVELS.index(monthly.level) - LEVELS.index(weekly.level)
        tighter = monthly.room < weekly.room
        chosen = monthly if stricter > 0 or (stricter == 0 and tighter) else weekly
    strictest = max(weekly.level, monthly.level, key=LEVELS.index)
    tomorrow = (
        min(weekly.tomorrow_room, monthly.tomorrow_room)
        if weekly.tomorrow_room is not None and monthly.tomorrow_room is not None
        else None
    )
    return Standing(
        name,
        strictest,
        True,
        chosen.used,
        chosen.room,
        chosen.resets_at,
        chosen.fetched_at,
        full,
        None,
        chosen.window,
        use_up=chosen.use_up,
        complete=True,
        current=weekly.current and monthly.current,
        tomorrow_room=tomorrow,
    )


def window_standings(
    name: str, entry: Entry, settings: Settings, now: float
) -> tuple[WindowStanding | None, WindowStanding | None]:
    sub = settings.subscriptions[name]
    weekly = (
        window_standing("weekly", name, entry, settings, now) if sub.weekly is not None else None
    )
    monthly = (
        window_standing("monthly", name, entry, settings, now) if sub.monthly is not None else None
    )
    return weekly, monthly


def standing(name: str, entry: Entry, settings: Settings, now: float) -> Standing:
    weekly, monthly = window_standings(name, entry, settings, now)
    if weekly is None:
        if monthly is None:
            return Standing(
                name,
                entry.level,
                False,
                None,
                None,
                None,
                None,
                None,
                None,
                complete=False,
                current=False,
                tomorrow_room=None,
            )
        return single_standing(name, monthly)
    if monthly is None:
        return single_standing(name, weekly)
    return combine_standings(name, entry, weekly, monthly)


def source(sub: Subscription) -> str:
    parts: list[object] = [sub.provider, sub.account, sub.weekly, sub.short, sub.short_limit]
    if sub.monthly is not None:
        parts.append(sub.monthly)
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def entry_for(state: State, name: str, sub: Subscription) -> Entry | None:
    entry = state.entries.get(name)
    return entry if entry is not None and entry.source == source(sub) else None


def recent(
    previous: tuple[Figure, ...], sample: Figure | None, cutoff: float
) -> tuple[Figure, ...]:
    if sample is None:
        return previous
    if not previous or previous[-1].resets_at != sample.resets_at:
        return (sample,)
    if sample.fetched_at < previous[-1].fetched_at:
        return previous
    if sample.fetched_at == previous[-1].fetched_at:
        sample = replace(sample, used=max(sample.used, previous[-1].used))
    # A newer reading at least as high outlasts the older one.
    higher = tuple(
        item for item in previous if item.fetched_at >= cutoff and item.used > sample.used
    )
    return (*higher, sample)


def update(
    name: str, previous: Entry | None, sample: Sample, settings: Settings, now: float
) -> Entry:
    old = previous or Entry(source(settings.subscriptions[name]))
    cutoff = now - settings.max_age_minutes * 60
    entry = replace(
        old,
        figures=recent(old.figures, sample.weekly, cutoff),
        monthly_figures=recent(old.monthly_figures, sample.monthly, cutoff),
    )
    current = standing(name, entry, settings, now)
    level_ = current.level if current.known else entry.level
    unverified = [
        item
        for item in window_standings(name, entry, settings, now)
        if item is not None and (not item.known or item.assumed)
    ]
    if not unverified:
        return replace(entry, level=level_, unknown_since=None, pending=None)
    fetched = (
        None
        if any(item.fetched_at is None for item in unverified)
        else min(item.fetched_at for item in unverified if item.fetched_at is not None)
    )
    since = fetched if fetched is not None else old.unknown_since
    pending = uuid4().hex if old.unknown_since is None else old.pending
    return replace(
        entry,
        level=level_,
        unknown_since=int(now) if since is None else since,
        pending=pending,
    )


def validate_figures(figures: tuple[Figure, ...]) -> None:
    for item in figures:
        percent(item.used)
        if (
            type(item.fetched_at) is not int
            or type(item.resets_at) is not int
            or (item.full_until is not None and type(item.full_until) is not int)
            or (item.started_at is not None and type(item.started_at) is not int)
        ):
            raise ValueError("invalid pace timestamps")
        reset_at = datetime.fromtimestamp(item.resets_at, UTC)
        if item.started_at is not None:
            start_at = datetime.fromtimestamp(item.started_at, UTC)
            if start_at.date() >= reset_at.date():
                raise ValueError("invalid pace start")


def encode_figure(item: Figure) -> dict[str, Any]:
    row: dict[str, Any] = {
        "used": item.used,
        "resets_at": item.resets_at,
        "fetched_at": item.fetched_at,
        "full_until": item.full_until,
    }
    if item.started_at is not None:
        row["started_at"] = item.started_at
    return row


def decode_entry(data: dict[str, Any]) -> Entry:
    figures = tuple(Figure(**row) for row in data["figures"])
    monthly_raw = data.get("monthly_figures", ())
    monthly_figures = tuple(Figure(**row) for row in monthly_raw)
    entry = Entry(**{**data, "figures": figures, "monthly_figures": monthly_figures})
    if (
        not isinstance(entry.source, str)
        or entry.level not in LEVELS
        or (entry.unknown_since is not None and type(entry.unknown_since) is not int)
    ):
        raise ValueError("invalid pace entry")
    if entry.pending is not None and not isinstance(entry.pending, str):
        raise ValueError("invalid pace alert")
    validate_figures(figures)
    validate_figures(monthly_figures)
    return entry


def encode_entry(entry: Entry) -> dict[str, Any]:
    row: dict[str, Any] = {
        "source": entry.source,
        "figures": [encode_figure(item) for item in entry.figures],
        "level": entry.level,
        "unknown_since": entry.unknown_since,
        "pending": entry.pending,
    }
    if entry.monthly_figures:
        row["monthly_figures"] = [encode_figure(item) for item in entry.monthly_figures]
    return row


def decode_pin(data: dict[str, Any]) -> Pin:
    pin = Pin(**data)
    if pin.level not in LEVELS or type(pin.until) is not int:
        raise ValueError("invalid pace pin")
    datetime.fromtimestamp(pin.until, UTC)
    return pin


def decode_surplus(value: object) -> frozenset[str]:
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise ValueError("invalid pace surplus")
    return frozenset(value)


def load(directory: Path) -> State:
    raw = read_file(directory / NAME, LIMIT, private=True)
    if raw is None:
        return State({}, {})
    try:
        doc = json.loads(raw)
        if type(doc["version"]) is not int or doc["version"] != 1:
            raise ValueError
        raw_surplus = doc.get("surplus")
        surplus = decode_surplus(raw_surplus) if raw_surplus is not None else frozenset()
        return State(
            {name: decode_entry(row) for name, row in doc["entries"].items()},
            {name: decode_pin(row) for name, row in doc["pins"].items()},
            surplus,
        )
    except (ValueError, TypeError, RecursionError, KeyError, AttributeError, OverflowError) as exc:
        raise ValueError("unreadable pace state") from exc


def save(directory: Path, state: State) -> None:
    payload: dict[str, Any] = {
        "version": 1,
        "entries": {name: encode_entry(entry) for name, entry in state.entries.items()},
        "pins": {name: asdict(pin) for name, pin in state.pins.items()},
    }
    if state.surplus:
        payload["surplus"] = sorted(state.surplus)
    replace_file(directory / NAME, json.dumps(payload) + "\n")


def has_surplus(
    current: Standing,
    sub: Subscription,
    *,
    was_surplus: bool,
) -> bool:
    if (
        sub.surplus is None
        or current.level != "ok"
        or not current.known
        or not current.complete
        or not current.current
        or current.room is None
        or current.full_until is not None
        or current.kept_until is not None
    ):
        return False
    if current.room >= sub.surplus:
        return True
    end = sub.surplus if sub.surplus_end is None else sub.surplus_end
    return was_surplus and current.room >= end


@dataclass(frozen=True)
class Rest:
    kept_until: int | None
    reserve_until: int | None


def old_rest(last: WindowStanding) -> tuple[int | None, bool]:
    return (None, False) if last.reserve else (last.kept_until, False)


def rest_until(name: str, entry: Entry, settings: Settings, now: float) -> Rest:
    any_age = replace(settings, max_age_minutes=MAX_MONTH_MINUTES)
    pairs = zip(
        window_standings(name, entry, settings, now),
        window_standings(name, entry, any_age, now),
        strict=True,
    )
    rests = [
        (fresh.kept_until, fresh.reserve) if fresh.known else old_rest(last)
        for fresh, last in pairs
        if fresh is not None and last is not None
    ]
    kept = [until for until, _ in rests if until is not None]
    reserve = [until for until, at_reserve in rests if at_reserve and until is not None]
    return Rest(max(kept, default=None), max(reserve, default=None))


def use_up_start(name: str, entry: Entry, settings: Settings, now: float) -> int | None:
    if settings.use_up is None:
        return None
    any_age = replace(settings, max_age_minutes=MAX_MONTH_MINUTES)
    starts = [
        math.ceil(w.resets_at - settings.use_up.hours * 3600)
        for w in window_standings(name, entry, any_age, now)
        if w is not None and w.resets_at is not None
    ]
    return min(
        (
            at
            for at in starts
            if at > now
            and standing(name, entry, any_age, at).level == "ok"
            and rest_until(name, entry, any_age, at).kept_until is None
        ),
        default=None,
    )


def with_old_figure(current: Standing, entry: Entry, settings: Settings, now: float) -> Standing:
    any_age = replace(settings, max_age_minutes=MAX_MONTH_MINUTES)
    last = standing(current.subscription, entry, any_age, now)
    if not last.use_up:
        return current
    return replace(
        current,
        use_up=True,
        used=last.used,
        resets_at=last.resets_at,
        fetched_at=last.fetched_at,
        window=last.window,
    )


def with_use_up(current: Standing, entry: Entry, settings: Settings, now: float) -> Standing:
    name = current.subscription
    found = current if current.known else with_old_figure(current, entry, settings, now)
    rest = rest_until(name, entry, settings, now)
    return replace(
        found,
        use_up=found.use_up and rest.kept_until is None,
        kept_until=rest.kept_until,
        reserve_until=rest.reserve_until,
        opens_at=use_up_start(name, entry, settings, now),
    )


def standings_for(state: State, settings: Settings, now: float) -> dict[str, Standing]:
    found = {}
    for name, sub in settings.subscriptions.items():
        entry = entry_for(state, name, sub)
        figures = entry or Entry(source(sub))
        current = with_use_up(standing(name, figures, settings, now), figures, settings, now)
        pin = state.pins.get(name)
        if pin is not None and now < pin.until:
            current = replace(
                current,
                level=pin.level,
                pinned_until=pin.until,
                use_up=False,
                kept_until=None,
                reserve_until=None,
                opens_at=None,
            )
        was_surplus = entry is not None and name in state.surplus
        if has_surplus(current, sub, was_surplus=was_surplus):
            current = replace(current, surplus=True)
        found[name] = current
    return found


def standings(directory: Path, settings: Settings, now: float) -> dict[str, Standing]:
    try:
        state = load(directory)
    except (ValueError, OSError):
        state = State({}, {})
    return standings_for(state, settings, now)


def subscriptions(
    directory: Path, settings: Settings | None, now: float
) -> list[dict[str, object]] | None:
    if settings is None:
        return None
    return [
        {field_name: getattr(item, field_name) for field_name in PUBLIC_FIELDS}
        for item in standings(directory, settings, now).values()
    ]


def refresh(
    directory: Path,
    settings: Settings,
    env: Mapping[str, str],
    clock: Callable[[], float],
    *,
    report: Callable[[ValueError], None] | None = None,
) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock(directory / LOCK):
        try:
            before = load(directory)
        except ValueError as exc:
            if report is not None:
                report(exc)
            before = State({}, {})
        rows = results(settings, env)
        now = clock()
        prior_surplus = frozenset(
            name
            for name, sub in settings.subscriptions.items()
            if name in before.surplus and entry_for(before, name, sub) is not None
        )
        entries = {
            name: update(name, entry_for(before, name, sub), figure(rows, sub, now), settings, now)
            for name, sub in settings.subscriptions.items()
        }
        pins = {name: pin for name, pin in before.pins.items() if now < pin.until}
        current = standings_for(State(entries, pins, prior_surplus), settings, now)
        surplus = frozenset(name for name, item in current.items() if item.surplus)
        save(directory, State(entries, pins, surplus))


def set_pin(directory: Path, name: str, pin: Pin | None) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock(directory / LOCK, wait=task_list.SECONDS):
        state = load(directory)
        if pin is None:
            state.pins.pop(name, None)
        else:
            state.pins[name] = pin
        save(directory, state)


def pending(config: Path, directory: Path, now: float) -> list[Alert]:
    settings = load_settings(config)
    if settings is None:
        return []
    state = load(directory)
    return [
        Alert(
            f"slimemold-pace-{entry.pending}",
            f"The usage figure for {name} is unknown. See slimemold pace.",
            0,
        )
        for name, sub in settings.subscriptions.items()
        if (entry := entry_for(state, name, sub)) is not None
        and entry.pending is not None
        and entry.unknown_since is not None
        and now - entry.unknown_since >= settings.alert_after_minutes * 60
        and any(
            item is not None and (not item.known or item.assumed)
            for item in window_standings(name, entry, settings, now)
        )
    ]


def delivered(directory: Path, alert: Alert) -> None:
    with lock(directory / LOCK):
        state = load(directory)
        entries = {
            name: replace(entry, pending=None)
            if alert.key == f"slimemold-pace-{entry.pending}"
            else entry
            for name, entry in state.entries.items()
        }
        save(directory, replace(state, entries=entries))
