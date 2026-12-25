from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from slimemold.layout import Agent, Engine, load_agents
from slimemold.provider_record import Outage, Record, load, lock, outages, save
from slimemold.sync import Settings, render


@dataclass(frozen=True)
class Waiting:
    providers: tuple[str, ...]


type Choice = Engine | Waiting


@dataclass(frozen=True)
class Synced:
    agents: Sequence[Agent]
    before: Record
    after: Record


def choice(agent: Agent, out: Collection[str]) -> Choice:
    for engine in agent.engines:
        if engine.provider not in out:
            return engine
    return Waiting(tuple(engine.provider for engine in agent.engines))


def rendered(agents: Sequence[Agent], out: Mapping[str, Outage]) -> Record:
    chosen = {agent.name: (agent.own, choice(agent, out)) for agent in agents}
    return Record(
        out,
        {
            name: found.provider
            for name, (own, found) in chosen.items()
            if isinstance(found, Engine) and found != own
        },
        {
            name: list(found.providers)
            for name, (_, found) in chosen.items()
            if isinstance(found, Waiting)
        },
    )


def sync_available(
    directory: Path, load_settings: Callable[[], Settings], clock: Callable[[], float]
) -> Synced:
    with lock(directory):
        settings = load_settings()
        before = load(directory)
        out = before.active(clock())
        agents = load_agents(settings.agents_dir)
        after = rendered(agents, out)

        def engine(agent: Agent) -> Engine | None:
            found = choice(agent, out)
            return found if isinstance(found, Engine) else None

        rendering = render(settings, agents, engine)
        if before != after:
            # Until the entries are written, an agent on either list may be without a command.
            both = {**after.waiting, **before.waiting}
            save(directory, Record(before.out, {**before.moved, **after.moved}, both))
        rendering.write()
        if before != after or after.empty:
            save(directory, after)
        return Synced(agents, before, after)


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
