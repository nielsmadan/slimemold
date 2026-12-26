from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace

from slimemold.fleet_cycle.cycle_record import Asked
from slimemold.fleet_cycle.restart import FORCED as RESTART_FORCED
from slimemold.fleet_cycle.restart import (
    FRESH,
    NOT_ALLOWED,
    Done,
    Looked,
    Result,
    Scope,
    exit_code,
    grouped,
    left_down,
    words,
)
from slimemold.fleet_cycle.restart_record import Round, slot_at
from slimemold.providers.provider_out import Synced, Waiting, choices, rendered, returned
from slimemold.providers.provider_plan import (
    SCHEMA,
    Change,
    Fleet,
    Session,
    change_line,
    change_object,
    changes,
    outage_line,
    profile_lines,
    profile_object,
    session_words,
    started,
    sync_lines,
)
from slimemold.providers.provider_record import Outage, Record, spoken
from slimemold.providers.provider_started import Change as Named
from slimemold.providers.provider_started import provider_at
from slimemold.runtime.layout import HARNESS_PROVIDERS, Agent
from slimemold.scheduler.journal import Journal, issued
from slimemold.scheduler.tick import EXIT_WAIT

CALLER = (
    "its session gave this command, so it was not asked to exit; it changes when it starts next"
)
UNKNOWN = (
    "its session may run on a provider that is out, but its harness serves several providers and "
    "does not say which; to start it again in its place, run: slimemold restart {} --apply"
)
OVER = "the time of its provider was over before its turn, so it was not asked to exit"
CAME_UP = "another session of it came up since this command looked"
STARTING = "it was just starting on a provider that is out; run the same command again"
RUNS_ON = (
    "still running, left alone; it can use what is left of the allowance until its turn ends, "
    "and once its session has ended it cannot start until its provider is back"
)
FORCED = replace(
    RESTART_FORCED,
    next_rung="or, to end it anyway, run: slimemold restart {agent} --apply --force-unseen",
)
COULD_END = (
    f"With --force, ended if they still run after {EXIT_WAIT} seconds; this cannot be undone, and "
    "work they have not saved is lost:"
)
NEVER_ENDED = (
    "Asked, but not ended even with --force, since their harness serves several providers:"
)


@dataclass(frozen=True)
class Caller:
    agent: str | None
    allowed: frozenset[str]
    earlier: Round | None
    journal: Journal


def runs_on(session: Session, history: Sequence[Named]) -> str | None:
    if session.harness in HARNESS_PROVIDERS:
        return HARNESS_PROVIDERS[session.harness]
    return None if session.started is None else provider_at(history, session.started)


def on_blocked(
    agent: Agent, session: Session, out: Mapping[str, Outage], history: Sequence[Named]
) -> bool | None:
    provider = runs_on(session, history)
    if provider is not None:
        return provider in out
    may = [engine.provider for engine in agent.engines if engine.harness == session.harness]
    blocked = [out[provider] for provider in may if provider in out]
    after = session.started is not None and all(session.started > one.since for one in blocked)
    return False if not blocked or (after and len(blocked) < len(may)) else None


def running(agent: Agent, blocked: bool | None, record: Record, caller: Caller) -> str | None:
    if blocked is None:
        return UNKNOWN.format(agent.name)
    if agent.name in record.waiting:
        return RUNS_ON
    if agent.name == caller.agent:
        return CALLER
    if agent.name not in caller.allowed:
        return f"it {NOT_ALLOWED}; it changes when it starts next"
    return None


def scope_of(fleet: Fleet, record: Record, caller: Caller, clock: Callable[[], float]) -> Scope:
    settled: list[Done] = []
    chosen: list[Agent] = []
    for agent in fleet.agents:
        name, session = agent.name, fleet.sessions.get(agent.name)
        allowed, history = name in caller.allowed, fleet.history.get(name, ())
        if session is not None:
            blocked = on_blocked(agent, session, record.out, history)
            if blocked is False:
                continue
            reason = running(agent, blocked, record, caller)
            if reason is None:
                chosen.append(agent)
            else:
                settled.append(Done(name, "left out", reason))
        elif (starting := fleet.starting.get(name)) is not None:
            if on_blocked(agent, starting, record.out, history) is not False:
                settled.append(Done(name, "not reached", STARTING))
        elif name in record.waiting:
            continue
        elif name in record.returned and not allowed:
            settled.append(Done(name, "left out", f"it {NOT_ALLOWED}; start it yourself"))
        elif allowed and (
            name in record.returned or left_down(name, caller.earlier, caller.journal)
        ):
            chosen.append(agent)
    asked = {
        agent.name: session
        for agent in chosen
        if (session := fleet.sessions.get(agent.name)) is not None
    }
    waking = frozenset(agent.name for agent in chosen if agent.name not in asked)
    agents = {agent.name: agent for agent in chosen}

    def judge(item: Asked, seen: bool) -> tuple[Result, str] | None:
        session = Session(item.harness, verified=True, started=started(item.process_started_at))
        history, out = fleet.history.get(item.agent, ()), record.active(clock())
        match on_blocked(agents[item.agent], session, out, history):
            case True:
                return None
            case False if seen:
                return "left out", OVER
            case False:
                return "started" if item.agent in waking else "already restarted", CAME_UP
            case None:
                return "left out", UNKNOWN.format(item.agent)

    looked = Looked(
        {name: session.asked for name, session in asked.items() if session.asked is not None},
        judge,
    )
    return Scope(grouped(chosen), tuple(settled), False, None, waking, looked)


def next_group(
    scope: Scope, journal: Journal, asked: Mapping[str, int], since: int
) -> tuple[Scope, bool]:
    def notified(name: str) -> bool:
        minute = asked.get(name, -1)
        if minute < since // 60:
            return False
        slot = slot_at(name, minute)
        return journal.fired(slot) or issued(journal.pending(slot))

    groups = [tuple(name for name in group if not notified(name)) for group in scope.groups]
    remaining = [group for group in groups if group]
    return replace(scope, groups=tuple(remaining[:1])), len(remaining) > 1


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
    force: bool = False

    def asked(self, *, fixed: bool) -> list[str]:
        looked = self.scope.looked
        chosen = looked.chosen if self.force and looked is not None else {}
        return [
            name
            for name in self.scope.names
            if name in chosen and (chosen[name].harness in HARNESS_PROVIDERS) == fixed
        ]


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
    after = rendered(
        fleet.agents, choices(fleet.agents, record, out, fleet.nightly), out, fleet.nightly
    )
    due = returned(fleet.agents, record, after, starts=True)
    scope = scope_of(fleet, replace(after, returned=due), caller, lambda: now)
    return Plan(
        provider, until, already, changes(fleet.agents, record, out, fleet.nightly), out, scope
    )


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
    else:
        head = (
            [f"{plan.provider} is already out until {spoken(plan.already.until)}."]
            if plan.already
            else []
        )
        head.append(f"With {plan.provider} out until {spoken(plan.until)}:")
    listed = [
        *listing(
            "Would be asked to save and exit now, and started again:",
            [line(name) for name in now if name not in plan.scope.waking],
        ),
        *listing(COULD_END, [line(name) for name in plan.asked(fixed=True)]),
        *listing(NEVER_ENDED, [line(name) for name in plan.asked(fixed=False)]),
        *listing("Would be started:", [line(name) for name in now if name in plan.scope.waking]),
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
        "could_end": plan.asked(fixed=True),
        "left_alone": [{"agent": done.agent, "reason": done.detail} for done in plan.scope.settled],
        "profiles": profile_object(fleet.profiles, plan.out),
    }


def outcome_lines(fleet: Fleet, synced: Synced, provider: str) -> list[str]:
    after = synced.after
    outage = after.out.get(provider)
    return [
        f"{provider} is back." if outage is None else outage_line(provider, outage, active=True),
        *sync_lines(synced.agents, synced.before, after, synced.nightly),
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
