import hashlib
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path

from slimemold.config.sync import (
    Settings,
    check_managed_bellhop_config,
    load_settings,
    managed_agents,
    render,
    slimemold_program,
)
from slimemold.providers import bellhop_wake, pace_move
from slimemold.providers.bellhop_reason import reasons
from slimemold.providers.placement import Seat, place
from slimemold.providers.provider_record import Outage, Record, load, lock, outages, save, spoken
from slimemold.providers.provider_return import keep
from slimemold.providers.provider_started import changing
from slimemold.runtime.events import printable
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import STRENGTHS, Agent, Engine, load_agents, load_strengths

SYNCED = "provider-out.synced"
DIGEST_LIMIT = 256
PROGRAM = "provider-out.program"
PROGRAM_LIMIT = 4096


@dataclass(frozen=True)
class Waiting:
    providers: tuple[str, ...]


type Choice = Engine | Waiting


@dataclass(frozen=True)
class Synced:
    agents: Sequence[Agent]
    before: Record
    after: Record
    nightly: pace_move.State = field(default_factory=pace_move.State)
    warning: str | None = None
    moved_prompts: tuple[Path, ...] = ()
    stayed_prompts: tuple[Path, ...] = ()


def providers(agent: Agent) -> tuple[str, ...]:
    return tuple(engine.provider for engine in agent.engines)


def seats(agents: Sequence[Agent]) -> list[Seat]:
    return [
        Seat(agent.name, agent.own.provider, agent.strength, providers(agent)) for agent in agents
    ]


def choices(
    agents: Sequence[Agent],
    before: Record,
    out: Collection[str],
    nightly: pace_move.State | None = None,
) -> dict[str, Choice]:
    planned = nightly.destinations if nightly else {}
    places = place(
        seats(agents),
        out,
        before.moved,
        changed=set(out) != set(before.out),
        nightly=planned,
    )
    effective = {**planned, **places}
    return {
        agent.name: agent.on(effective.get(agent.name, agent.own.provider))
        or Waiting(providers(agent))
        for agent in agents
    }


def rendered(
    agents: Sequence[Agent],
    found: Mapping[str, Choice],
    out: Mapping[str, Outage],
    nightly: pace_move.State | None = None,
) -> Record:
    chosen = {agent.name: (agent.own, found[agent.name]) for agent in agents}
    planned = nightly.destinations if nightly else {}
    return Record(
        out,
        {
            name: found.provider
            for name, (own, found) in chosen.items()
            if isinstance(found, Engine) and planned.get(name, own.provider) in out
        },
        {
            name: list(found.providers)
            for name, (_, found) in chosen.items()
            if isinstance(found, Waiting)
        },
    )


def returned(
    agents: Sequence[Agent], before: Record, after: Record, *, starts: bool
) -> tuple[str, ...]:
    due = {*before.returned, *(before.waiting if starts else ())} - after.waiting.keys()
    return tuple(sorted(due & {agent.name for agent in agents}))


type Change = Callable[[Record, float], Mapping[str, Outage]]


def digest(config: Path, settings: Settings, agents: Sequence[Agent]) -> str:
    manifests = sorted(settings.agents_dir.rglob("agent.toml"))
    read = {
        "config": config.read_text(encoding="utf-8"),
        "definitions": {
            path.relative_to(settings.agents_dir).as_posix(): path.read_text(encoding="utf-8")
            for path in manifests
        },
        "prompts": {agent.name: agent.prompt for agent in agents},
        "strengths": (
            path.read_text(encoding="utf-8")
            if (path := settings.agents_dir / STRENGTHS).exists()
            else None
        ),
    }
    return hashlib.sha256(json.dumps(read, sort_keys=True).encode()).hexdigest()


def last_synced(directory: Path) -> str | None:
    raw = read_file(directory / SYNCED, DIGEST_LIMIT)
    return None if raw is None else raw.decode("utf-8", errors="replace").strip()


class Moved(ValueError):
    pass


def unchanged(directory: Path, found: str) -> None:
    last = last_synced(directory)
    if last is None:
        raise Moved("no sync of this build is on record; run `slimemold sync` first")
    if last != found:
        raise Moved(
            "the agent definitions or the sync config changed since the last `slimemold sync`; "
            "look at them and run it first"
        )


def moved_on(config: Path, settings: Settings, agents: Sequence[Agent]) -> str | None:
    try:
        unchanged(config.absolute().parent, digest(config, settings, agents))
    except Moved as exc:
        return str(exc)
    return None


def with_program(
    directory: Path, settings: Settings, *, deliberate: bool, require_start: bool = False
) -> Settings:
    if settings.wrapper_dir is not None:
        return settings
    if deliberate:
        return replace(
            settings, program=slimemold_program(settings.program, require_start=require_start)
        )
    if settings.program is not None:
        return settings
    # The clock runs by a versioned path, which must not get into the entries.
    raw = read_file(directory / PROGRAM, PROGRAM_LIMIT)
    if raw is None:
        raise Moved("no program of the last sync is on record; run `slimemold sync` first")
    return replace(settings, program=Path(raw.decode("utf-8").removesuffix("\n")))


@dataclass(frozen=True)
class Source:
    config: Path
    clock: Callable[[], float]
    account_home: Path | None = None
    check_wake_ability: Callable[[], tuple[str, str]] | None = None
    settle_managed: Callable[[str, Path, ExitStack], str | None] | None = None


NEEDED_BELLHOP = (
    "a Bellhop build with wake_command, bellhop start, and bellhop codex-start "
    "(its version string alone does not identify it)"
)


def _check_managed_switches(
    source: Source, settings: Settings, agents: Sequence[Agent], lock_stack: ExitStack
) -> None:
    wants_managed = any(agent.managed_start for agent in agents)
    if wants_managed and settings.wrapper_dir is not None:
        raise ValueError(
            "managed_start requires launcher_file without wrapper_dir; "
            "remove wrapper_dir or set managed_start = false"
        )
    if wants_managed:
        check_managed_bellhop_config(
            source.config, settings.bellhop_config, account_home=source.account_home
        )
    path = settings.bellhop_config
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"expected a regular bellhop config: {path}")
    existing = path.read_bytes().decode("utf-8") if path.exists() else ""
    had_managed = {
        name
        for name, entry in managed_agents(existing).items()
        if isinstance(entry, dict) and "wake_command" in entry
    }
    switching_on = [a.name for a in agents if a.managed_start and a.name not in had_managed]
    switching_off = sorted(a.name for a in agents if not a.managed_start and a.name in had_managed)
    if switching_on:
        slimemold_program(settings.program, require_start=True)
        checker = source.check_wake_ability or bellhop_wake.check_ability
        ability, detail = checker()
        if ability != "supported":
            needed = f"; install {NEEDED_BELLHOP}" if ability == "unsupported" else ""
            raise ValueError(
                f"cannot enable managed_start for {', '.join(switching_on)} "
                f"({ability}): {detail}{needed}"
            )
    for name in switching_off:
        if source.settle_managed is None:
            raise ValueError(f"cannot switch off managed_start for {name} without settling starts")
        if blocker := source.settle_managed(name, source.config, lock_stack):
            raise ValueError(blocker)


def _write_rendered(  # noqa: PLR0913
    source: Source,
    settings: Settings,
    agents: Sequence[Agent],
    *,
    chosen: Mapping[str, Choice],
    after: Record,
    before: Record,
) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    def engine(agent: Agent) -> Engine | None:
        side = chosen[agent.name]
        return side if isinstance(side, Engine) else None

    managed_names = {agent.name for agent in agents if agent.managed_start}
    reason_record = replace(
        after,
        waiting={k: v for k, v in after.waiting.items() if k not in managed_names},
    )
    places = {name: getattr(side, "provider", None) for name, side in chosen.items()}
    rendering = render(
        settings,
        agents,
        engine,
        reasons(reason_record),
        source.clock(),
        config_path=source.config,
    )
    if before != after:
        # Until the entries are written, an agent on either list may be without a command.
        both = {**after.waiting, **before.waiting}
        moved = {**before.moved, **after.moved}
        save(
            source.config.absolute().parent,
            Record(after.out, moved, both, after.returned, unfinished=True),
        )
    with changing(source.config.absolute().parent, places, source.clock):
        return rendering.write()


def rendered_with(
    source: Source, change: Change, *, deliberate: bool = False, hold: tuple[str, int] | None = None
) -> Synced:
    config = source.config
    directory = config.absolute().parent
    with lock(directory), ExitStack() as switch_locks:
        settings = load_settings(config, account_home=source.account_home)
        before = load(directory)
        out = change(before, source.clock())
        agents = load_agents(settings.agents_dir)
        found = digest(config, settings, agents)
        if not deliberate:
            unchanged(directory, found)
        if deliberate:
            _check_managed_switches(source, settings, agents, switch_locks)
        settings = with_program(
            directory,
            settings,
            deliberate=deliberate,
            require_start=any(agent.managed_start for agent in agents),
        )
        saved = pace_move.load(directory)
        nightly = saved.for_seats(seats(agents))
        warning = None
        if deliberate and saved != pace_move.State():
            try:
                if not pace_move.enabled(directory):
                    nightly = pace_move.State()
            except (OSError, ValueError, RecursionError, OverflowError) as exc:
                warning = f"Keeping the nightly places because pace.toml could not be read ({printable(exc)})."
        chosen = choices(agents, before, out, nightly)
        after = rendered(agents, chosen, out, nightly)
        after = replace(after, returned=returned(agents, before, after, starts=not deliberate))
        if hold is not None:
            provider, reset = hold
            saved = replace(saved, held={**saved.held, provider: reset})
            nightly = replace(nightly, held=saved.held)
            pace_move.save(directory, saved)
        moved_prompts, stayed_prompts = _write_rendered(
            source, settings, agents, chosen=chosen, after=after, before=before
        )
        keep(directory, settings, agents, config_path=config)
        if deliberate:
            if settings.program is not None:
                replace_file(directory / PROGRAM, f"{settings.program}\n")
            replace_file(directory / SYNCED, found + "\n")
        if before != after or after.empty:
            save(directory, after)
        finished = replace(nightly, unfinished=False)
        if finished != saved:
            pace_move.save(directory, finished)
        return Synced(agents, before, after, finished, warning, moved_prompts, stayed_prompts)


def rowless(agents_dir: Path, agents: Sequence[Agent]) -> list[str]:
    if not load_strengths(agents_dir):
        return []
    return [agent.name for agent in agents if agent.strength is None]


def sync_available(
    config: Path,
    clock: Callable[[], float],
    *,
    check_wake_ability: Callable[[], tuple[str, str]] | None = None,
    settle_managed: Callable[[str, Path, ExitStack], str | None] | None = None,
) -> Synced:
    return rendered_with(
        Source(
            config,
            clock,
            check_wake_ability=check_wake_ability,
            settle_managed=settle_managed,
        ),
        Record.active,
        deliberate=True,
    )


def take_out(source: Source, provider: str, until: int, by: str) -> Synced:
    return take_out_all(source, {provider: until}, by)


def take_out_all(source: Source, providers: Mapping[str, int], by: str) -> Synced:
    def change(record: Record, now: float) -> Mapping[str, Outage]:
        active = record.active(now)
        for provider, until in providers.items():
            if until <= now:
                raise ValueError(f"{spoken(until)} has passed")
            since = active[provider].since if provider in active else int(now)
            active[provider] = Outage(until, since, by)
        return active

    return rendered_with(source, change)


def bring_back(source: Source, provider: str, *, hold_until: int | None = None) -> Synced:
    def change(record: Record, now: float) -> Mapping[str, Outage]:
        return {name: outage for name, outage in record.active(now).items() if name != provider}

    return rendered_with(source, change, hold=(provider, hold_until) if hold_until else None)


def note_started(directory: Path, agents: Collection[str]) -> None:
    with lock(directory):
        record = load(directory)
        left = tuple(name for name in record.returned if name not in agents)
        if left != tuple(record.returned):
            save(directory, replace(record, returned=left))


def split_profiles(
    profiles: Mapping[str, Engine], out: Collection[str]
) -> tuple[list[str], list[str]]:
    refused = [name for name, engine in profiles.items() if engine.provider in out]
    return refused, [name for name in profiles if name not in refused]


def refusal(profile: str, profiles: Mapping[str, Engine], out: Mapping[str, Outage]) -> str | None:
    refused, usable = split_profiles(profiles, out)
    if profile not in refused:
        return None
    provider = profiles[profile].provider
    left = f"profiles that can be used: {', '.join(usable)}" if usable else "no profile can be used"
    return f"{profile} cannot be used: {outages([provider], out)}; {left}"
