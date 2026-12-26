import math
import tomllib
from collections.abc import Callable, Collection, Mapping
from datetime import datetime, timedelta
from pathlib import Path

from slimemold.config.sync import load_settings
from slimemold.providers import pace, pace_config, provider_record
from slimemold.providers.pace import Standing
from slimemold.runtime.layout import LEVELS, read_source, required_string, valid_name
from slimemold.spores import spore_start
from slimemold.spores.dispatch import Choice

WITHIN_POINTS = 5


class Deferred(ValueError):
    pass


def load_levels(root: Path) -> dict[str, dict[str, str]]:
    path = root / LEVELS
    if not path.exists(follow_symlinks=False):
        return {}
    try:
        rows = tomllib.loads(read_source(path))
        if not rows:
            raise ValueError("expected at least one level")
        profiles = spore_start.profile_entries(root)
        levels: dict[str, dict[str, str]] = {}
        for level, row in rows.items():
            if not valid_name(level) or not isinstance(row, dict) or not row:
                raise ValueError(f"{level!r}: expected a level with at least one subscription")
            levels[level] = {}
            for subscription in row:
                name = required_string(row, subscription)
                engine = spore_start.parse_profile(profiles, name)
                if engine.provider != subscription:
                    raise ValueError(f"{level}.{subscription}: {name} is on {engine.provider}")
                levels[level][subscription] = name
        return levels
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def shown(when: int, settings: pace_config.Settings | None) -> str:
    if settings is None:
        return provider_record.spoken(when)
    local = datetime.fromtimestamp(when, settings.zone)
    return f"{local.strftime(provider_record.UNTIL)} {settings.zone.key}"


def next_check(
    standings: list[Standing], releases: list[int], now: float, settings: pace_config.Settings
) -> str:
    local = datetime.fromtimestamp(now, settings.zone)
    date = local.date() + timedelta(days=int(local.time() >= settings.day_start))
    start = datetime.combine(date, settings.day_start, settings.zone)
    resets = [s.resets_at for s in standings if s.resets_at is not None and s.resets_at > now]
    return shown(min([int(start.timestamp()), *resets, *releases]), settings)


def held_until(standing: Standing | None, outage: provider_record.Outage | None) -> int:
    full_until = standing.full_until if standing is not None else None
    return max(full_until or 0, outage.until if outage is not None else 0)


def usable(standing: Standing | None) -> bool:
    return (
        standing is None
        or standing.level == "ok"
        or (not standing.known and standing.pinned_until is None)
    )


def choose(  # noqa: PLR0913
    profiles: Mapping[str, str],
    standings: Mapping[str, Standing],
    out: Mapping[str, provider_record.Outage],
    *,
    previous: str | None,
    priority: str,
    now: float,
    settings: pace_config.Settings | None,
) -> Choice:
    holds = {name: held_until(standings.get(name), out.get(name)) for name in profiles}
    available = [name for name, until in holds.items() if until <= now]
    if not available:
        earliest = shown(min(holds.values()), settings)
        raise Deferred(f"all subscriptions are out or full until at least {earliest}")

    if settings is None:
        first = available[0]
        return Choice(profiles[first], first, "first in levels.toml, figure unknown")
    allowed = [name for name in profiles if usable(standings.get(name))]
    ready = [name for name in allowed if holds[name] <= now]
    if not ready and priority != "high":
        retry = next_check(
            [standings[name] for name in available],
            [holds[name] for name in allowed],
            now,
            settings,
        )
        raise Deferred(
            f"all available subscriptions are at slow or stop. Try again at {retry} or use --priority high"
        )

    candidates = ready or available
    rooms = {
        name: standing.room
        for name in candidates
        if (standing := standings.get(name)) is not None
        and standing.known
        and standing.room is not None
    }
    if not rooms:
        first = candidates[0]
        reason = (
            "first in levels.toml, figure unknown" if ready else "high priority, figure unknown"
        )
        return Choice(profiles[first], first, reason)

    best = max(rooms, key=rooms.__getitem__)
    if not ready:
        return Choice(profiles[best], best, f"high priority, most room ({rooms[best]:+.1f} points)")
    close = [name for name, room in rooms.items() if rooms[best] - room <= WITHIN_POINTS]
    if previous is not None and previous in close and len(close) > 1:
        return Choice(profiles[previous], previous, "last choice within 5 points")

    def reset_order(name: str) -> tuple[float, float]:
        reset = standings[name].resets_at
        return (reset if reset is not None and reset > now else math.inf, -rooms[name])

    first = min(close, key=reset_order)
    reason = (
        "earliest reset within 5 points"
        if first != best
        else f"most room ({rooms[best]:+.1f} points)"
    )
    return Choice(profiles[first], first, reason)


def require_level(config: Path, profile: str, now: float) -> bool:
    out = provider_record.load(config).active(now)
    path = config / "config.toml"
    if not out and not path.exists(follow_symlinks=False):
        return False
    root = load_settings(path).agents_dir
    if (root / LEVELS).exists(follow_symlinks=False):
        return True
    if out:
        spore_start.usable_profile(root, profile, out)
    return False


def usable_for_level(
    root: Path, level: str, exclude_harnesses: Collection[str] = ()
) -> dict[str, str]:
    levels = load_levels(root)
    if not levels:
        raise ValueError(f"--level requires {LEVELS}")
    if level not in levels:
        raise ValueError(f"unknown level {level!r} in {LEVELS}")
    entries = levels[level]
    if not exclude_harnesses:
        return dict(entries)
    excluded = frozenset(exclude_harnesses)
    profiles = spore_start.profile_entries(root)
    filtered = {
        subscription: name
        for subscription, name in entries.items()
        if spore_start.parse_profile(profiles, name).harness not in excluded
    }
    if not filtered:
        names = ", ".join(sorted(excluded))
        raise ValueError(f"level {level!r} has no usable profile outside {names}")
    return filtered


def selector(  # noqa: PLR0913
    config: Path,
    directory: Path,
    level: str,
    priority: str,
    now: float,
    *,
    check_profile: Callable[[str], object] | None = None,
    exclude_harnesses: Collection[str] = (),
    account_home: Path | None = None,
) -> Callable[[str | None], Choice]:
    def select(previous: str | None) -> Choice:
        root = load_settings(config / "config.toml", account_home=account_home).agents_dir
        profiles = usable_for_level(root, level, exclude_harnesses)
        settings = pace_config.load_settings(config / pace_config.CONFIG)
        selected = choose(
            profiles,
            pace.standings(directory, settings, now) if settings is not None else {},
            provider_record.load(config).active(now),
            previous=previous,
            priority=priority,
            now=now,
            settings=settings,
        )
        if check_profile is not None:
            check_profile(selected.profile)
        return selected

    return select
