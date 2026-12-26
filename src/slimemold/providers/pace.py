import hashlib
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from slimemold.diagnostics.alerts import Alert, lock
from slimemold.providers.pace_config import PERCENT, Settings, Subscription, load_settings
from slimemold.reviews import task_list
from slimemold.runtime.files import read_file, replace_file

NAME = "pace.json"
LOCK = "pace.lock"
LEVELS = ("ok", "slow", "stop")
DAY_MINUTES = 24 * 60
WEEK_MINUTES = 7 * DAY_MINUTES
WEEK = WEEK_MINUTES * 60
LIMIT = 1024 * 1024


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


@dataclass(frozen=True)
class Figure:
    used: float
    resets_at: int
    fetched_at: int
    full_until: int | None


@dataclass(frozen=True)
class Entry:
    source: str
    figures: tuple[Figure, ...] = ()
    level: str = "ok"
    unknown_since: int | None = None
    pending: str | None = None


@dataclass(frozen=True)
class Pin:
    level: str
    until: int


@dataclass(frozen=True)
class State:
    entries: dict[str, Entry]
    pins: dict[str, Pin]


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


def figure(results: list[object], sub: Subscription, now: float) -> Figure | None:
    matches = [
        row
        for row in results
        if isinstance(row, dict)
        and row.get("provider") == sub.provider
        and isinstance(account := row.get("account"), dict)
        and account.get("id") == sub.account
    ]
    if len(matches) != 1:
        return None
    row = matches[0]
    data = row.get("data")
    if (
        row.get("scope") != "subscription"
        or not isinstance(data, dict)
        or not isinstance(rows := data.get("windows"), list)
    ):
        return None
    weeks = [w for w in windows(rows, sub.weekly) if w.get("duration_minutes") == WEEK_MINUTES]
    if len(weeks) != 1:
        return None
    try:
        fetched = timestamp(row.get("fetched_at"))
        if fetched > now:
            return None
        used = percent(weeks[0].get("used_percent"))
        raw_reset = weeks[0].get("resets_at")
        reset = fetched + WEEK if raw_reset is None and used == 0 else timestamp(raw_reset)
        return Figure(used, reset, fetched, short_until(rows, sub))
    except (ValueError, OverflowError, OSError):
        return None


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


def day(settings: Settings, now: float, resets_at: int) -> int:
    def date(at: float) -> int:
        local = datetime.fromtimestamp(at, settings.zone)
        return local.date().toordinal() - int(local.time() < settings.day_start)

    return min(7, max(1, date(now) - date(resets_at - WEEK) + 1))


def room_after_next_day(standing: Standing, settings: Settings, now: float) -> float | None:
    if not standing.known or standing.used is None or standing.resets_at is None:
        return None
    tomorrow = min(7, day(settings, now, standing.resets_at) + 1)
    return tomorrow * PERCENT / 7 - standing.used


def level(share: float, used: float, sub: Subscription) -> str:
    if used >= share - sub.stop:
        return "stop"
    return "slow" if used >= share - sub.slow else "ok"


def standing(name: str, entry: Entry, settings: Settings, now: float) -> Standing:
    if not entry.figures:
        return Standing(name, entry.level, False, None, None, None, None, None, None)
    sample = entry.figures[-1]
    reset = sample.resets_at
    full = sample.full_until if sample.full_until is not None and now < sample.full_until else None
    if reset <= now < reset + WEEK:
        reset += WEEK
        used = 0.0
        room = day(settings, now, reset) * PERCENT / 7
        return Standing(name, "ok", True, used, room, reset, sample.fetched_at, full, None)
    if not 0 <= now - sample.fetched_at <= settings.max_age_minutes * 60:
        return Standing(
            name, entry.level, False, sample.used, None, reset, sample.fetched_at, full, None
        )
    used = max(
        figure.used
        for figure in entry.figures
        if 0 <= now - figure.fetched_at <= settings.max_age_minutes * 60
    )
    share = day(settings, now, reset) * PERCENT / 7
    return Standing(
        name,
        level(share, used, settings.subscriptions[name]),
        True,
        used,
        share - used,
        reset,
        sample.fetched_at,
        full,
        None,
    )


def source(sub: Subscription) -> str:
    identity = json.dumps([sub.provider, sub.account, sub.weekly, sub.short, sub.short_limit])
    return hashlib.sha256(identity.encode()).hexdigest()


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
        figure for figure in previous if figure.fetched_at >= cutoff and figure.used > sample.used
    )
    return (*higher, sample)


def update(
    name: str, previous: Entry | None, sample: Figure | None, settings: Settings, now: float
) -> Entry:
    old = previous or Entry(source(settings.subscriptions[name]))
    entry = replace(old, figures=recent(old.figures, sample, now - settings.max_age_minutes * 60))
    current = standing(name, entry, settings, now)
    if current.known:
        return replace(entry, level=current.level, unknown_since=None, pending=None)
    since = current.fetched_at if current.fetched_at is not None else old.unknown_since
    pending = uuid4().hex if old.unknown_since is None else old.pending
    return replace(entry, unknown_since=int(now) if since is None else since, pending=pending)


def decode_entry(data: dict[str, Any]) -> Entry:
    figures = tuple(Figure(**row) for row in data["figures"])
    entry = Entry(**{**data, "figures": figures})
    if (
        not isinstance(entry.source, str)
        or entry.level not in LEVELS
        or (entry.unknown_since is not None and type(entry.unknown_since) is not int)
    ):
        raise ValueError("invalid pace entry")
    if entry.pending is not None and not isinstance(entry.pending, str):
        raise ValueError("invalid pace alert")
    for sample in figures:
        percent(sample.used)
        if (
            type(sample.fetched_at) is not int
            or type(sample.resets_at) is not int
            or (sample.full_until is not None and type(sample.full_until) is not int)
        ):
            raise ValueError("invalid pace timestamps")
        datetime.fromtimestamp(sample.resets_at, UTC)
    return entry


def decode_pin(data: dict[str, Any]) -> Pin:
    pin = Pin(**data)
    if pin.level not in LEVELS or type(pin.until) is not int:
        raise ValueError("invalid pace pin")
    datetime.fromtimestamp(pin.until, UTC)
    return pin


def load(directory: Path) -> State:
    raw = read_file(directory / NAME, LIMIT, private=True)
    if raw is None:
        return State({}, {})
    try:
        doc = json.loads(raw)
        if type(doc["version"]) is not int or doc["version"] != 1:
            raise ValueError
        return State(
            {name: decode_entry(row) for name, row in doc["entries"].items()},
            {name: decode_pin(row) for name, row in doc["pins"].items()},
        )
    except (ValueError, TypeError, RecursionError, KeyError, AttributeError, OverflowError) as exc:
        raise ValueError("unreadable pace state") from exc


def save(directory: Path, state: State) -> None:
    replace_file(directory / NAME, json.dumps({"version": 1, **asdict(state)}) + "\n")


def standings(directory: Path, settings: Settings, now: float) -> dict[str, Standing]:
    try:
        state = load(directory)
    except (ValueError, OSError):
        state = State({}, {})
    found = {}
    for name, sub in settings.subscriptions.items():
        current = standing(name, entry_for(state, name, sub) or Entry(source(sub)), settings, now)
        pin = state.pins.get(name)
        if pin is not None and now < pin.until:
            current = replace(current, level=pin.level, pinned_until=pin.until)
        found[name] = current
    return found


def subscriptions(
    directory: Path, settings: Settings | None, now: float
) -> list[dict[str, object]] | None:
    if settings is None:
        return None
    return [asdict(item) for item in standings(directory, settings, now).values()]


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
        entries = {
            name: update(name, entry_for(before, name, sub), figure(rows, sub, now), settings, now)
            for name, sub in settings.subscriptions.items()
        }
        pins = {name: pin for name, pin in before.pins.items() if now < pin.until}
        save(directory, State(entries, pins))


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
        and not standing(name, entry, settings, now).known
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
