import argparse
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from slimemold.layout import Agent, Engine
from slimemold.provider_out import Choice, Waiting, choice, split_profiles
from slimemold.provider_record import UNTIL, Outage, Record, spoken

SCHEMA = 1


@dataclass(frozen=True)
class Session:
    harness: str
    verified: bool


@dataclass(frozen=True)
class Fleet:
    agents: Sequence[Agent]
    profiles: Mapping[str, Engine]
    sessions: Mapping[str, Session]

    @property
    def providers(self) -> list[str]:
        engines = [engine for agent in self.agents for engine in agent.engines]
        return sorted({engine.provider for engine in (*engines, *self.profiles.values())})


@dataclass(frozen=True)
class Change:
    agent: Agent
    before: Choice
    after: Choice


@dataclass(frozen=True)
class Plan:
    provider: str
    until: int
    already: Outage | None
    changes: Sequence[Change]
    out: Collection[str]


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
        help="preview which agents would move or wait while a provider is out",
        description="Show what would happen to each agent and worker profile while a provider is "
        "out. Nothing is done.",
        allow_abbrev=False,
    )
    out.add_argument("provider", help="the provider that is out, such as openai")
    out.add_argument(
        "--until", required=True, metavar="'YYYY-MM-DD HH:MM'", help="local time of the return"
    )
    for parser in (status, out):
        parser.add_argument("--config", type=Path, default=config_home / "slimemold/config.toml")
        parser.add_argument("--json", action="store_true", help="print one JSON document")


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


def check_provider(name: str, fleet: Fleet) -> None:
    if name not in fleet.providers:
        raise ValueError(
            f"no agent or worker profile uses {name!r}; those in use: {', '.join(fleet.providers)}"
        )


def in_force(agent: Agent, record: Record) -> Choice | None:
    if agent.name in record.waiting:
        return Waiting(tuple(record.waiting[agent.name]))
    return agent.alternative if agent.name in record.moved else None


def changes(agents: Sequence[Agent], record: Record, out: Collection[str]) -> list[Change]:
    found = [
        Change(agent, in_force(agent, record) or agent.own, choice(agent, out)) for agent in agents
    ]
    return [
        change
        for change in found
        if change.before != change.after
        and not (isinstance(change.before, Waiting) and isinstance(change.after, Waiting))
    ]


def planned(fleet: Fleet, record: Record, now: float, provider: str, until: int) -> Plan:
    active = record.active(now)
    out = {*active, provider}
    return Plan(provider, until, active.get(provider), changes(fleet.agents, record, out), out)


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
        "state": "own" if found == agent.own else "alternative",
        "provider": found.provider,
        "harness": found.harness,
        "model": found.model,
        "effort": found.effort,
    }


def profile_object(profiles: Mapping[str, Engine], out: Collection[str]) -> dict[str, object]:
    refused, usable = split_profiles(profiles, out)
    return {"refused": refused, "usable": usable}


def affected(fleet: Fleet, record: Record) -> list[tuple[Agent, Choice]]:
    return [
        (agent, found) for agent in fleet.agents if (found := in_force(agent, record)) is not None
    ]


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
        "affected_agents": [
            {
                "agent": agent.name,
                "session": session_object(fleet.sessions.get(agent.name)),
                "next_start": choice_object(agent, found),
            }
            for agent, found in affected(fleet, record)
        ],
        "profiles": profile_object(fleet.profiles, active),
    }


def outage_line(name: str, outage: Outage, *, active: bool) -> str:
    if active:
        return (
            f"{name} is out until {spoken(outage.until)}, "
            f"recorded {spoken(outage.since)} by {outage.by}."
        )
    return (
        f"{name} was out until {spoken(outage.until)}; "
        "the next `slimemold sync` puts its agents back."
    )


def status_lines(fleet: Fleet, record: Record, now: float) -> list[str]:
    active = record.active(now)
    return [
        *([] if record.out else ["No provider is out."]),
        *(
            outage_line(name, outage, active=name in active)
            for name, outage in sorted(record.out.items())
        ),
        *(
            f"{agent.name} ({session_words(fleet.sessions.get(agent.name))}): "
            + (
                f"cannot start, waits for {' and '.join(found.providers)}"
                if isinstance(found, Waiting)
                else f"starts on its alternative, {words(found)}"
            )
            for agent, found in affected(fleet, record)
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
    if change.agent.alternative is None:
        return f"{head}has no alternative"
    return f"{head}the provider of its alternative is out too"


def preview_lines(fleet: Fleet, plan: Plan) -> list[str]:
    already = (
        [f"{plan.provider} is already out until {spoken(plan.already.until)}."]
        if plan.already
        else []
    )
    groups = (
        (
            "Would move at their next start:",
            [c for c in plan.changes if not isinstance(c.after, Waiting)],
        ),
        (
            "Could not start until a provider is back:",
            [c for c in plan.changes if isinstance(c.after, Waiting)],
        ),
    )
    listed = [
        line
        for head, members in groups
        if members
        for line in (
            head,
            *(change_line(change, fleet.sessions.get(change.agent.name)) for change in members),
        )
    ]
    return [
        *already,
        f"With {plan.provider} out until {spoken(plan.until)}:",
        *(listed or ["No agent would change."]),
        *profile_lines(fleet.profiles, plan.out, "would be refused"),
        "This is a preview; nothing was done.",
    ]


def preview_document(fleet: Fleet, plan: Plan) -> dict[str, object]:
    return {
        "schema_version": SCHEMA,
        "apply": False,
        "provider": plan.provider,
        "until": plan.until,
        "already_out_until": plan.already.until if plan.already else None,
        "changes": [
            {
                "agent": change.agent.name,
                "session": session_object(fleet.sessions.get(change.agent.name)),
                "before": choice_object(change.agent, change.before),
                "after": choice_object(change.agent, change.after),
            }
            for change in plan.changes
        ],
        "profiles": profile_object(fleet.profiles, plan.out),
    }


def sync_lines(agents: Sequence[Agent], before: Record, after: Record) -> list[str]:
    left = after.moved.keys() | after.waiting.keys()
    returned = (before.moved.keys() | before.waiting.keys()) - left
    groups = (
        ("On their alternative while a provider is out", after.moved),
        ("Cannot start while a provider is out", after.waiting),
        ("Back on their own provider", returned & {agent.name for agent in agents}),
    )
    return [f"{what}: {', '.join(sorted(names))}" for what, names in groups if names]
