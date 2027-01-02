import math
import tomllib
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache
from pathlib import Path

from slimemold.config import service_policy
from slimemold.config.launcher_file import LauncherFile, NonoWorker, SporeSandbox
from slimemold.config.sync import Settings, load_settings
from slimemold.providers import pace, pace_config, provider_record
from slimemold.providers.pace import Standing
from slimemold.runtime.layout import LEVELS, read_source, required_string, valid_name
from slimemold.spores import spore_policy, spore_sandbox, spore_start
from slimemold.spores.dispatch import Choice

WITHIN_POINTS = 5
HOUR_MINUTES = 60


class Deferred(ValueError):
    pass


def _validate_sandbox_profiles(
    settings: Settings, launcher: LauncherFile | None, profiles: Mapping[str, object] | None
) -> Mapping[str, object] | None:
    if launcher is None or (sandbox := launcher.spore_sandbox) is None or not sandbox.profiles:
        return profiles
    path = settings.agents_dir / spore_start.PROFILES
    if profiles is None:
        if not path.exists(follow_symlinks=False):
            if any(isinstance(worker, NonoWorker) for worker in sandbox.profiles.values()):
                raise ValueError(f"spore_sandbox.profiles: nono needs the profiles in {path}")
            return None
        try:
            profiles = spore_start.profile_entries(settings.agents_dir)
        except ValueError as exc:
            raise ValueError(f"{path}: {exc}") from exc
    for name, worker in sandbox.profiles.items():
        if name not in profiles:
            if isinstance(worker, NonoWorker):
                raise ValueError(f"spore_sandbox.profiles.{name}: {path} has no such profile")
            continue
        try:
            engine = spore_start.parse_profile(profiles, name).engine
        except ValueError as exc:
            raise ValueError(f"{path}: {exc}") from exc
        spore_sandbox.require_supported_worker(name, worker, engine.harness, sandbox.root)
        spore_sandbox.withheld_secrets(launcher, name, worker, engine.harness)
    return profiles


def validate(settings: Settings, account: Path) -> None:
    root = settings.agents_dir
    projects = spore_policy.load_projects(root)
    profiles: Mapping[str, object] | None = None
    if projects is not None:
        spore_policy.validate_projects(settings, account, projects)
        path = root / spore_start.PROFILES
        if path.exists(follow_symlinks=False):
            try:
                profiles = spore_start.profile_entries(root)
                for name in profiles:
                    spore_start.parse_profile(profiles, name)
            except ValueError as exc:
                raise ValueError(f"{path}: {exc}") from exc
    _, launcher = spore_sandbox.config_file(settings.launcher_file, account)
    profiles = _validate_sandbox_profiles(settings, launcher, profiles)
    if profiles is None and (root / LEVELS).exists(follow_symlinks=False):
        profiles = spore_start.profile_entries(root)
    levels = load_levels(root, profiles)
    if profiles is not None and any(
        spore_start.parse_profile(profiles, name).engine.harness == "opencode"
        for level in levels.values()
        for name in level.values()
    ):
        spore_start.require_worker_home(settings, launcher, "opencode")


def load_levels(
    root: Path, profiles: Mapping[str, object] | None = None
) -> dict[str, dict[str, str]]:
    path = root / LEVELS
    if not path.exists(follow_symlinks=False):
        return {}
    try:
        rows = tomllib.loads(read_source(path))
        if not rows:
            raise ValueError("expected at least one level")
        if profiles is None:
            profiles = spore_start.profile_entries(root)
        levels: dict[str, dict[str, str]] = {}
        for level, row in rows.items():
            if not valid_name(level) or not isinstance(row, dict) or not row:
                raise ValueError(f"{level!r}: expected a level with at least one subscription")
            levels[level] = {}
            for subscription in row:
                name = required_string(row, subscription)
                engine = spore_start.parse_profile(profiles, name).engine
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
    opens = [s.opens_at for s in standings if s.opens_at is not None]
    return shown(min([int(start.timestamp()), *resets, *releases, *opens]), settings)


def held_until(standing: Standing | None, outage: provider_record.Outage | None) -> int:
    full_until = standing.full_until if standing is not None else None
    kept_until = standing.kept_until if standing is not None else None
    return max(full_until or 0, kept_until or 0, outage.until if outage is not None else 0)


def usable(standing: Standing | None) -> bool:
    return (
        standing is None
        or standing.level == "ok"
        or (not standing.known and standing.pinned_until is None)
    )


def wait(until: int, now: float) -> str:
    minutes = math.ceil((until - now) / 60)
    return f"{minutes} min" if minutes < HOUR_MINUTES else f"{round(minutes / HOUR_MINUTES)} h"


def kept_notes(
    profiles: Collection[str],
    standings: Mapping[str, Standing],
    now: float,
    settings: pace_config.Settings | None,
) -> str:
    if settings is None:
        return ""
    notes = ""
    for name in profiles:
        item = standings.get(name)
        if item is None or (until := item.kept_until) is None:
            continue
        reserve = settings.subscriptions[name].reserve
        if until == item.reserve_until and reserve is not None:
            notes += f". {name}: {reserve:g}% reserve kept until the reset in {wait(until, now)}"
        elif settings.use_up is not None:
            notes += (
                f". {name}: {settings.use_up.leave:g}% kept until the reset in {wait(until, now)}"
            )
    return notes


def use_up_first(
    ready: Collection[str], standings: Mapping[str, Standing], now: float
) -> tuple[str, str] | None:
    figures = {
        name: (standing.resets_at, standing.used, standing.fetched_at)
        for name in ready
        if (standing := standings.get(name)) is not None
        and standing.use_up
        and standing.resets_at is not None
        and standing.used is not None
        and standing.fetched_at is not None
    }
    if not figures:
        return None
    first = min(figures, key=lambda name: figures[name][0])
    reset, used, fetched = figures[first]
    age = "" if standings[first].known else f" {int((now - fetched) / 60)} min ago"
    return (
        first,
        f"resets in {wait(reset, now)}, {round(pace_config.PERCENT - used, 1):g}% left{age}",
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
    kept = kept_notes(profiles, standings, now, settings)
    if not available:
        earliest = shown(min(holds.values()), settings)
        raise Deferred(f"all subscriptions are out or full until at least {earliest}{kept}")

    if settings is None:
        first = available[0]
        return Choice(profiles[first], first, "first in levels.toml, figure unknown")
    allowed = [name for name in profiles if usable(standings.get(name))]
    ready = [name for name in allowed if holds[name] <= now]
    if not ready and priority != "high":
        retry = next_check(
            [standings[name] for name in available],
            [
                until
                for name, until in holds.items()
                if name in allowed or ((s := standings.get(name)) and s.kept_until)
            ],
            now,
            settings,
        )
        raise Deferred(
            f"all available subscriptions are at slow or stop. Try again at {retry} or use --priority high{kept}"
        )

    if (expiring := use_up_first(ready, standings, now)) is not None:
        first, reason = expiring
        return Choice(profiles[first], first, reason)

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


@dataclass(frozen=True)
class Room:
    normal: str | None
    high: str | None


def room(root: Path, config: Path, directory: Path, now: float) -> Room:
    settings = pace_config.load_settings(config / pace_config.CONFIG)
    if settings is None:
        raise ValueError(f"{pace_config.CONFIG}: missing pace config")
    levels = load_levels(root)
    if not levels:
        raise ValueError(f"{LEVELS}: missing or empty")
    paced = {
        subscription: name
        for entries in levels.values()
        for subscription, name in entries.items()
        if subscription in settings.subscriptions
    }
    if not paced:
        return Room(None, None)
    standings = pace.standings(directory, settings, now)
    out = provider_record.load(config).active(now)

    def refusal(priority: str) -> str | None:
        try:
            choose(
                paced,
                standings,
                out,
                previous=None,
                priority=priority,
                now=now,
                settings=settings,
            )
        except Deferred as exc:
            return str(exc)
        return None

    return Room(refusal("normal"), refusal("high"))


@dataclass(frozen=True)
class DispatchPolicy:
    root: Path | None
    project: str | None
    sandbox: SporeSandbox | None
    rules: spore_policy.Project | None
    profiles: Mapping[str, object] | None

    def refusal(self, name: str) -> str | None:
        if self.rules is None or self.profiles is None:
            return None
        profile = spore_start.parse_profile(self.profiles, name)
        return self.rules.reason(name, profile.trains_on_requests)

    def require(self, name: str) -> None:
        if reason := self.refusal(name):
            raise ValueError(reason)

    def check_repository(self, name: str) -> None:
        if self.project is not None:
            spore_sandbox.repository_for(self.sandbox, self.project, name)


def dispatch_policy(
    config: Path, project: str | None, env: Mapping[str, str], account_home: Path | None = None
) -> DispatchPolicy:
    account = account_home or service_policy.account_home(env)
    try:
        settings = load_settings(config / "config.toml", account_home=account)
    except FileNotFoundError:
        settings = None
    _, file = spore_sandbox.config_file(settings.launcher_file if settings else None, account)
    sandbox = file.spore_sandbox if file else None
    root = settings.agents_dir if settings else None
    rules = spore_policy.project_for(root, project, sandbox, env) if root else None
    profiles = spore_start.profile_entries(root) if root and rules else None
    return DispatchPolicy(root, project, sandbox, rules, profiles)


def require_level(config: Path, profile: str, now: float, policy: DispatchPolicy) -> bool:
    policy.require(profile)
    out = provider_record.load(config).active(now)
    root = policy.root
    if root is None and not out:
        return False
    if root is None:
        raise ValueError("provider outage requires config.toml")
    if (root / LEVELS).exists(follow_symlinks=False):
        return True
    if out:
        spore_start.usable_profile(root, profile, out, policy.rules)
    return False


def usable_for_level(
    root: Path,
    level: str,
    exclude_harnesses: Collection[str] = (),
    *,
    profiles: Mapping[str, object] | None = None,
) -> dict[str, str]:
    levels = load_levels(root, profiles)
    if not levels:
        raise ValueError(f"--level requires {LEVELS}")
    if level not in levels:
        raise ValueError(f"unknown level {level!r} in {LEVELS}")
    entries = levels[level]
    if not exclude_harnesses:
        return dict(entries)
    excluded = frozenset(exclude_harnesses)
    if profiles is None:
        profiles = spore_start.profile_entries(root)
    filtered = {
        subscription: name
        for subscription, name in entries.items()
        if spore_start.parse_profile(profiles, name).engine.harness not in excluded
    }
    if not filtered:
        names = ", ".join(sorted(excluded))
        raise ValueError(f"level {level!r} has no usable profile outside {names}")
    return filtered


@dataclass(frozen=True)
class LevelSelector:
    select: Callable[[str | None], Choice]
    prepare: Callable[[], object] | None

    def __call__(self, previous: str | None) -> Choice:
        return self.select(previous)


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
    policy: DispatchPolicy | None = None,
) -> LevelSelector:
    checks = policy or dispatch_policy(config, None, {}, account_home)

    @cache
    def eligible() -> dict[str, str]:
        if checks.root is None:
            raise ValueError("--level requires config.toml")
        candidates = usable_for_level(
            checks.root, level, exclude_harnesses, profiles=checks.profiles
        )
        allowed: dict[str, str] = {}
        refusals: list[str] = []
        for subscription, name in candidates.items():
            if reason := checks.refusal(name):
                refusals.append(reason)
            else:
                allowed[subscription] = name
        if not allowed:
            raise ValueError("; ".join(refusals))
        return allowed

    def select(previous: str | None) -> Choice:
        if checks.root is None:
            raise ValueError("--level requires config.toml")
        if checks.rules is None:
            profiles = usable_for_level(checks.root, level, exclude_harnesses)
        else:
            profiles = eligible()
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
        checks.check_repository(selected.profile)
        if check_profile is not None:
            check_profile(selected.profile)
        return selected

    return LevelSelector(select, eligible if checks.rules is not None else None)
