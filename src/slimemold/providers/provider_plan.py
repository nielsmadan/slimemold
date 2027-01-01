import argparse
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from slimemold.fleet_cycle.cycle_force import FORCE_AFTER
from slimemold.fleet_cycle.cycle_record import Asked
from slimemold.providers import pace_move
from slimemold.providers.provider_out import Choice, Waiting, choices, split_profiles
from slimemold.providers.provider_record import UNTIL, Outage, Record, load, spoken
from slimemold.providers.provider_started import History
from slimemold.runtime.layout import STRENGTHS, Agent, Engine
from slimemold.scheduler.tick import EXIT_WAIT

SCHEMA = 1


@dataclass(frozen=True)
class Session:
    harness: str
    verified: bool
    started: float | None = None
    asked: Asked | None = None


@dataclass(frozen=True)
class Fleet:
    agents: Sequence[Agent]
    profiles: Mapping[str, Engine]
    sessions: Mapping[str, Session]
    starting: Mapping[str, Session] = field(default_factory=dict)
    history: History = field(default_factory=dict)
    nightly: pace_move.State = field(default_factory=pace_move.State)

    @property
    def providers(self) -> list[str]:
        engines = [engine for agent in self.agents for engine in agent.engines]
        return sorted({engine.provider for engine in (*engines, *self.profiles.values())})


@dataclass(frozen=True)
class Change:
    agent: Agent
    before: Choice
    after: Choice


def add_parsers(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]", config_home: Path
) -> None:
    provider = commands.add_parser(
        "provider", help="show which agents move or wait when a provider's allowance is used up"
    )
    actions = provider.add_subparsers(dest="provider_action", required=True)
    status = actions.add_parser(
        "status", help="show which providers are out and what each affected agent starts on"
    )
    out = actions.add_parser(
        "out",
        help="move the agents on a provider to the others until it is back",
        description="Agents of this provider are shared among the providers that are left, each on "
        "a model of the same row of strengths.toml; those without a row cannot start until it is "
        "back. With --yes the sessions that run on it are asked to save and exit and are started "
        "again; one that does not exit is left alone, or with --force ended by closing its tmux "
        "pane. Without --yes nothing is done.",
        allow_abbrev=False,
    )
    back = actions.add_parser(
        "back",
        help="put the agents of a provider back on it",
        description="Agents of this provider start on it again. With --yes those that waited for "
        "it are started; those on another provider change when they start next. Without --yes "
        "nothing is done.",
        allow_abbrev=False,
    )
    for parser in (out, back):
        parser.add_argument("provider", help="the provider, such as openai")
        parser.add_argument("--yes", action="store_true", help="do it; default is a preview")
        parser.add_argument(
            "--force",
            action="store_true",
            help=f"after {EXIT_WAIT} seconds, close the tmux pane of a session that was "
            f"asked to exit, still runs and has had its notice for at least {FORCE_AFTER} seconds; "
            "cannot be undone",
        )
        parser.add_argument(
            "--no-session",
            action="store_true",
            help="with --force, when this is not called from an agent's session: if none is found, "
            "go on, and spare nobody, not even the session that calls",
        )
    out.add_argument(
        "--until", required=True, metavar="'YYYY-MM-DD HH:MM'", help="local time of the return"
    )
    status.add_argument(
        "--config",
        type=Path,
        default=config_home / "slimemold/config.toml",
        help="sync config to read",
    )
    for parser in (status, out, back):
        parser.add_argument("--json", action="store_true", help="print one JSON document")


def started(text: str | None) -> float | None:
    try:
        return None if text is None else datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def until_time(text: str, now: float) -> int:
    try:
        found = int(datetime.strptime(text, UNTIL).timestamp())
    except (ValueError, OverflowError):
        raise ValueError(
            f"--until: expected local time as YYYY-MM-DD HH:MM, not {text!r}"
        ) from None
    if found <= now:
        raise ValueError(f"--until: {text} has passed")
    return found


def check_provider(name: str, fleet: Fleet, record: Record) -> None:
    if name not in fleet.providers and name not in record.out:
        raise ValueError(
            f"no agent or worker profile uses {name!r}; those in use: {', '.join(fleet.providers)}"
        )


def in_force(agent: Agent, record: Record, nightly: pace_move.State | None = None) -> Choice | None:
    if agent.name in record.waiting:
        return Waiting(tuple(record.waiting[agent.name]))
    planned = nightly.places.get(agent.name) if nightly else None
    return agent.on(record.moved.get(agent.name, planned.provider if planned else None))


def changes(
    agents: Sequence[Agent],
    record: Record,
    out: Collection[str],
    nightly: pace_move.State | None = None,
) -> list[Change]:
    chosen = choices(agents, record, out, nightly)
    found = [
        Change(agent, in_force(agent, record, nightly) or agent.own, chosen[agent.name])
        for agent in agents
    ]
    return [
        change
        for change in found
        if change.before != change.after
        and not (isinstance(change.before, Waiting) and isinstance(change.after, Waiting))
    ]


def words(engine: Engine) -> str:
    return f"{engine.harness} {engine.model} {engine.effort}"


def session_words(session: Session | None) -> str:
    if session is None:
        return "not running"
    if not session.verified:
        return f"may be running on {session.harness}"
    return f"running on {session.harness}"


def session_object(session: Session | None) -> dict[str, object] | None:
    return None if session is None else {"harness": session.harness, "verified": session.verified}


def choice_object(agent: Agent, found: Choice) -> dict[str, object]:
    if isinstance(found, Waiting):
        return {"state": "waiting", "providers": list(found.providers)}
    return {
        "state": "own" if found == agent.own else "moved",
        "provider": found.provider,
        "harness": found.harness,
        "model": found.model,
        "effort": found.effort,
    }


def profile_object(profiles: Mapping[str, Engine], out: Collection[str]) -> dict[str, object]:
    refused, usable = split_profiles(profiles, out)
    return {"refused": refused, "usable": usable}


def change_object(change: Change, session: Session | None) -> dict[str, object]:
    return {
        "agent": change.agent.name,
        "session": session_object(session),
        "before": choice_object(change.agent, change.before),
        "after": choice_object(change.agent, change.after),
    }


def affected(fleet: Fleet, record: Record) -> list[tuple[Agent, Choice]]:
    return [
        (agent, found)
        for agent in fleet.agents
        if (found := in_force(agent, record, fleet.nightly)) is not None
    ]


def outage_summary(record: Record, now: float) -> str | None:
    active = record.active(now)
    if not active:
        return None
    out = " and ".join(
        f"{name} is out until {spoken(outage.until)}" for name, outage in active.items()
    )
    moved = [f"{name} ({provider})" for name, provider in sorted(record.moved.items())]
    names = (("on another provider", moved), ("waiting", sorted(record.waiting)))
    agents = "; ".join(f"{what}: {', '.join(who)}" for what, who in names if who)
    return f"{out}." + (f" Agents {agents}." if agents else "")


def outage_object(directory: Path, now: float) -> dict[str, object]:
    try:
        record = load(directory)
        nightly = pace_move.load(directory)
    except ValueError:
        return {"status": "unreadable", "out": None, "moved": None, "waiting": None}
    return {
        "status": "ok",
        "out": [
            {"provider": name, "until": outage.until, "since": outage.since, "by": outage.by}
            for name, outage in record.active(now).items()
        ],
        "moved": dict(record.moved),
        "waiting": sorted(record.waiting),
        **nightly.report(),
    }


def not_started(fleet: Fleet, record: Record) -> list[str]:
    return [name for name in record.returned if name not in fleet.sessions]


def document(fleet: Fleet, record: Record, now: float) -> dict[str, object]:
    active = record.active(now)
    return {
        "schema_version": SCHEMA,
        "out": [
            {
                "provider": name,
                "until": outage.until,
                "since": outage.since,
                "by": outage.by,
                "passed": name not in active,
            }
            for name, outage in sorted(record.out.items())
        ],
        "not_started_yet": not_started(fleet, record),
        "affected_agents": [
            {
                "agent": agent.name,
                "session": session_object(fleet.sessions.get(agent.name)),
                "next_start": choice_object(agent, found),
            }
            for agent, found in affected(fleet, record)
        ],
        "profiles": profile_object(fleet.profiles, active),
        **fleet.nightly.report(),
    }


def outage_line(name: str, outage: Outage, *, active: bool) -> str:
    if active:
        return (
            f"{name} is out until {spoken(outage.until)} "
            f"(since {spoken(outage.since)}, recorded by {outage.by})."
        )
    return (
        f"{name} was out until {spoken(outage.until)}; "
        "the clock's next run or `slimemold sync` puts its agents back."
    )


def status_lines(fleet: Fleet, record: Record, now: float) -> list[str]:
    active = record.active(now)
    nightly = fleet.nightly.summary()
    return [
        *([] if record.out else ["No provider is out."]),
        *(
            outage_line(name, outage, active=name in active)
            for name, outage in sorted(record.out.items())
        ),
        *([nightly] if nightly else []),
        *(
            f"{agent.name} ({session_words(fleet.sessions.get(agent.name))}): "
            + (
                f"cannot start, waits for {' and '.join(found.providers)}"
                if isinstance(found, Waiting)
                else f"starts on {words(found)}"
            )
            for agent, found in affected(fleet, record)
        ),
        *(
            f"{name}: its provider is back, but it has not started"
            for name in not_started(fleet, record)
        ),
        *profile_lines(fleet.profiles, active, "are refused"),
    ]


def profile_lines(profiles: Mapping[str, Engine], out: Collection[str], refusal: str) -> list[str]:
    refused, usable = split_profiles(profiles, out)
    if not refused:
        return []
    left = ", ".join(usable) or "none"
    return [f"New workers {refusal} on: {', '.join(refused)}. Profiles that can be used: {left}."]


def change_line(change: Change, session: Session | None) -> str:
    head = f"  {change.agent.name} ({session_words(session)}): "
    if not isinstance(change.after, Waiting):
        before = "waiting" if isinstance(change.before, Waiting) else words(change.before)
        return f"{head}{before} -> {words(change.after)}"
    why = (
        f"has no row in {STRENGTHS}"
        if change.agent.strength is None
        else "every provider of its row is out"
    )
    return f"{head}{why}{'' if session is None else '; its session is left alone'}"


def sync_lines(
    agents: Sequence[Agent], before: Record, after: Record, nightly: pace_move.State | None = None
) -> list[str]:
    places = nightly.destinations if nightly else {}
    left = after.moved.keys() | after.waiting.keys()
    returned = (before.moved.keys() | before.waiting.keys()) - left - places.keys()
    moved = [f"{name} ({provider})" for name, provider in after.moved.items()]
    away = [f"{name} ({provider})" for name, provider in places.items() if name not in left]
    displaced = (
        "On another provider during the outage"
        if places.keys() & after.moved.keys()
        else "On another provider while their own is out"
    )
    groups = (
        (displaced, moved),
        ("On another provider after the nightly move", away),
        ("Cannot start while a provider is out", after.waiting),
        ("Back on their own provider", returned & {agent.name for agent in agents}),
    )
    return [f"{what}: {', '.join(sorted(names))}" for what, names in groups if names]
