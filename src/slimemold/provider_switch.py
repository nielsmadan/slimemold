from collections.abc import Collection, Sequence
from dataclasses import asdict, dataclass

from slimemold.journal import Journal
from slimemold.layout import Agent
from slimemold.provider_out import Synced, Waiting, rendered, returned
from slimemold.provider_plan import (
    SCHEMA,
    Change,
    Fleet,
    change_line,
    change_object,
    changes,
    outage_line,
    profile_lines,
    profile_object,
    session_words,
    sync_lines,
)
from slimemold.provider_record import Outage, Record, spoken
from slimemold.restart import FRESH, NOT_ALLOWED, Done, Scope, exit_code, grouped, left_down, words
from slimemold.restart_record import Round

CALLER = (
    "its session gave this command, so it was not asked to exit; it changes when it starts next"
)
RUNS_ON = (
    "still running, left alone; it can use what is left of the allowance until its turn ends, "
    "and once its session has ended it cannot start until its provider is back"
)


@dataclass(frozen=True)
class Caller:
    agent: str | None
    allowed: frozenset[str]
    earlier: Round | None
    journal: Journal


def on_own_side(agent: Agent, fleet: Fleet, record: Record) -> bool:
    session, other = fleet.sessions[agent.name], agent.alternative
    if other is None or agent.own.harness != other.harness:
        return other is None or session.harness != other.harness
    return session.started is None or session.started <= record.out[agent.own.provider].since


def out_scope(fleet: Fleet, record: Record, caller: Caller) -> Scope:
    settled: list[Done] = []
    chosen: list[Agent] = []
    for agent in fleet.agents:
        name, up = agent.name, agent.name in fleet.sessions
        if name in record.waiting:
            if up:
                settled.append(Done(name, "left out", RUNS_ON))
        elif name not in record.moved or (up and not on_own_side(agent, fleet, record)):
            continue
        elif up and name == caller.agent:
            settled.append(Done(name, "left out", CALLER))
        elif up and name not in caller.allowed:
            detail = f"it {NOT_ALLOWED}; it changes when it starts next"
            settled.append(Done(name, "left out", detail))
        elif up or (name in caller.allowed and left_down(name, caller.earlier, caller.journal)):
            chosen.append(agent)
    waking = frozenset(agent.name for agent in chosen if agent.name not in fleet.sessions)
    return Scope(grouped(chosen), tuple(settled), False, None, waking)


def back_scope(fleet: Fleet, record: Record, caller: Caller) -> Scope:
    due = [
        agent
        for agent in fleet.agents
        if agent.name in record.returned and agent.name not in fleet.sessions
    ]
    chosen = [agent for agent in due if agent.name in caller.allowed]
    settled = tuple(
        Done(agent.name, "left out", f"it {NOT_ALLOWED}; start it yourself")
        for agent in due
        if agent.name not in caller.allowed
    )
    names = frozenset(agent.name for agent in chosen)
    return Scope(grouped(chosen), settled, False, None, names)


def dealt_with(
    fleet: Fleet, record: Record, caller: Caller, results: Sequence[Done]
) -> frozenset[str]:
    fresh = {done.agent for done in results if done.result in FRESH}
    return frozenset(
        name
        for name in record.returned
        if name in fresh or name in fleet.sessions or name not in caller.allowed
    )


@dataclass(frozen=True)
class Plan:
    provider: str
    until: int | None
    already: Outage | None
    changes: Sequence[Change]
    out: Collection[str]
    scope: Scope


def planned(
    fleet: Fleet, record: Record, caller: Caller, asked: tuple[str, int | None], now: float
) -> Plan:
    provider, until = asked
    active = record.active(now)
    already = active.get(provider)
    out = {name: outage for name, outage in active.items() if name != provider}
    if until is not None:
        since = int(now) if already is None else already.since
        out[provider] = Outage(until, since, "preview")
    after = rendered(fleet.agents, out)
    if until is None:
        due = Record(returned=returned(fleet.agents, record, after, starts=True))
        scope = back_scope(fleet, due, caller)
    else:
        scope = out_scope(fleet, after, caller)
    return Plan(provider, until, already, changes(fleet.agents, record, out), out, scope)


def listing(head: str, lines: Sequence[str]) -> list[str]:
    return [head, *lines] if lines else []


def plan_lines(fleet: Fleet, plan: Plan, refused: str | None) -> list[str]:
    changed = {change.agent.name: change for change in plan.changes}

    def line(name: str) -> str:
        session = fleet.sessions.get(name)
        if name in changed:
            return change_line(changed[name], session)
        return f"  {name} ({session_words(session)})"

    now = plan.scope.names
    moves = [
        name
        for name, change in changed.items()
        if not isinstance(change.after, Waiting) and name not in now
    ]
    waits = [name for name, change in changed.items() if isinstance(change.after, Waiting)]
    if plan.until is None:
        head = [] if plan.already else [f"{plan.provider} is not out."]
        head.append(f"With {plan.provider} back:")
        doing = "Would be started:"
    else:
        head = (
            [f"{plan.provider} is already out until {spoken(plan.already.until)}."]
            if plan.already
            else []
        )
        head.append(f"With {plan.provider} out until {spoken(plan.until)}:")
        doing = "Would be asked to save and exit now, and started again:"
    listed = [
        *listing(doing, [line(name) for name in now]),
        *listing("Would change at their next start:", [line(name) for name in moves]),
        *listing("Could not start until a provider is back:", [line(name) for name in waits]),
        *listing(
            "Would be left alone:",
            [f"  {words(done)}" for done in plan.scope.settled if done.detail != RUNS_ON],
        ),
    ]
    return [
        *head,
        *(listed or ["No agent would change."]),
        *profile_lines(fleet.profiles, plan.out, "would be refused"),
        *([f"--yes would be refused now: {refused}."] if refused else []),
        "This is a preview; nothing was done. Add --yes to do it.",
    ]


def plan_document(fleet: Fleet, plan: Plan, refused: str | None) -> dict[str, object]:
    return {
        "schema_version": SCHEMA,
        "apply": False,
        "refused": refused,
        "provider": plan.provider,
        "until": plan.until,
        "already_out_until": plan.already.until if plan.already else None,
        "changes": [
            change_object(change, fleet.sessions.get(change.agent.name)) for change in plan.changes
        ],
        "starts": list(plan.scope.names),
        "left_alone": [{"agent": done.agent, "reason": done.detail} for done in plan.scope.settled],
        "profiles": profile_object(fleet.profiles, plan.out),
    }


def outcome_lines(fleet: Fleet, synced: Synced, provider: str) -> list[str]:
    after = synced.after
    outage = after.out.get(provider)
    return [
        f"{provider} is back." if outage is None else outage_line(provider, outage, active=True),
        *sync_lines(synced.agents, synced.before, after),
        *profile_lines(fleet.profiles, after.out, "are refused"),
    ]


def outcome_document(
    fleet: Fleet, synced: Synced, provider: str, until: int | None, results: Sequence[Done]
) -> dict[str, object]:
    return {
        "schema_version": SCHEMA,
        "apply": True,
        "provider": provider,
        "until": until,
        "moved": dict(synced.after.moved),
        "waiting": {name: list(value) for name, value in synced.after.waiting.items()},
        "agents": [asdict(done) for done in results],
        "profiles": profile_object(fleet.profiles, synced.after.out),
        "finished": exit_code(results) == 0,
    }
