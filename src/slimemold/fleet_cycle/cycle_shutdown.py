import sqlite3
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Literal, Protocol

from slimemold.fleet_cycle.cycle_record import (
    NAME,
    PREVIOUS,
    Asked,
    Cycle,
    State,
    load,
    plain,
    save,
    updated,
    with_new,
)
from slimemold.runtime.events import printable
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import EXIT_STEP, DeliveryFailed, ServiceError, identifier
from slimemold.sessions.terminal import Binding

POLL = 5
CONTINUES_FOR = 12 * 60 * 60
EXIT_UNFINISHED = 3
LOOK_ERRORS = (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError)
DELIVERY = ("state", "message", "attempt", "asked_at", "detail")
Step = Literal["post", "ring"]
Seen = Literal["ended", "running", "unverified"]
Look = Callable[[], tuple[Mapping[str, Binding], Mapping[int, Process]]]


@dataclass(frozen=True)
class Left:
    agent: str
    session_id: str
    asked: State
    process: Seen


@dataclass(frozen=True)
class Outcome:
    cycle: str
    sessions: int
    not_ended: tuple[Left, ...]
    problems: tuple[str, ...]

    @property
    def done(self) -> bool:
        return not self.not_ended and not self.problems


class Clock(Protocol):
    def check_recipient(self, agent: str) -> None: ...
    def participants(self, agent: str, old: str) -> str: ...
    def store_notice(
        self, agent: str, old: str, body: str, recovering: bool, before_write: Callable[[], None]
    ) -> str: ...
    def ring(self, old: str, key: str, text: str) -> str | None: ...
    def confirmed_rings(self, session_of: Mapping[str, str]) -> frozenset[str]: ...


@dataclass(frozen=True)
class Console:
    say: Callable[[str], None]
    now: Callable[[], float]
    elapsed: Callable[[], float]
    sleep: Callable[[float], None]
    wait: float
    ask_within: float | None = None
    counts_from: int | None = None


@dataclass(frozen=True)
class Staying:
    item: Asked
    shown_elapsed: float | None
    spared: Callable[[], str | None] = lambda: None


@dataclass(frozen=True)
class Notices:
    since: Mapping[str, float]
    unanswered: str | None


Say = Callable[[str], None]
Confirmed = Callable[[Sequence[Asked]], frozenset[str]]
Force = Callable[[str, Sequence[Staying], str | None], frozenset[str]]
Survivors = Callable[[str], tuple[Mapping[str, str], str | None]]


@dataclass(frozen=True)
class Options:
    new_id: str
    survivors: Survivors
    force: Force | None = None
    may_force: frozenset[str] | None = None


NO_NOTICES = Notices({}, None)
FORCING = (
    "Sessions that still run after the wait are ended by closing their tmux panes. That cannot "
    "be undone; Ctrl-C during the wait stops before anyone is ended."
)


def listed(bindings: Mapping[str, Binding]) -> tuple[list[Asked], list[str]]:
    found = [
        Asked(agent, identifier(b.session_id), b.harness, b.owner, b.started_at)
        for agent, b in sorted(bindings.items())
        if b.session_id is not None
    ]
    nameless = [agent for agent, b in sorted(bindings.items()) if b.session_id is None]
    return found, [f"{agent}: bound without a session ID, cannot be asked" for agent in nameless]


def seen(item: Asked, table: Mapping[int, Process]) -> Seen:
    if item.pid is None or item.process_started_at is None:
        return "unverified"
    process = table.get(item.pid)
    if process is None:
        return "ended"
    try:
        same = datetime.fromisoformat(item.process_started_at) == process.start
    except ValueError:
        return "unverified"
    return "running" if same else "ended"


def step(item: Asked) -> Step:
    return "post" if item.message is None else "ring"


def notice(cycle: Cycle, session_id: str) -> str:
    return (
        f"Fleet shutdown {cycle.id} for session {identifier(session_id)}. The person who looks "
        "after this fleet is shutting all of it down in order and asks every session to save and "
        f"exit. Verify that {NAME} under your configured scheduler state directory carries this "
        "ID and names this session. Do not act if it does not, or if Unix time has reached "
        f"{cycle.started_at + CONTINUES_FOR}. At a safe stopping point: commit and push your "
        "branches, save memory.md and state/current.md, mark yourself away on Callboard, then "
        f"{EXIT_STEP} Start no new work. Do not launch a replacement: the fleet is started "
        "again afterwards."
    )


def ring_key(cycle_id: str, item: Asked) -> str:
    return f"cycle:{cycle_id}:{item.session_id}:{item.attempt}"


def label(item: Asked) -> str:
    return f"{item.agent} ({item.session_id[:8]})"


def posted(services: Clock, cycle: Cycle, item: Asked, keep: Callable[[Asked], None]) -> Asked:
    body = notice(cycle, item.session_id)
    marked = replace(item, state="posting", detail=None)
    message = services.store_notice(
        item.agent, item.session_id, body, item.state == "posting", lambda: keep(marked)
    )
    return replace(marked, state="posted", message=message)


def rung(services: Clock, cycle: Cycle, item: Asked, *, checked: bool) -> tuple[Asked, str | None]:
    if not checked:
        services.check_recipient(item.agent)
        services.participants(item.agent, item.session_id)
    text = f"Fleet shutdown notice; read: callboard read {item.message}"
    try:
        ring = services.ring(item.session_id, ring_key(cycle.id, item), text)
    except DeliveryFailed as exc:
        failed = replace(item, state="ring-failed", attempt=item.attempt + 1, detail=plain(exc))
        return failed, None
    return replace(item, state="rung", detail=None), ring


def asked(
    services: Clock, cycle: Cycle, item: Asked, keep: Callable[[Asked], None]
) -> tuple[Asked, str | None]:
    current = item
    if step(item) == "post":
        attempted: list[Asked] = []

        def marking(marked: Asked) -> None:
            attempted.append(marked)
            keep(marked)

        try:
            current = posted(services, cycle, item, marking)
        except ServiceError as exc:
            return replace(item, state="posting", detail=plain(exc)), None
        except ValueError as exc:
            unsure = bool(attempted) or item.state == "posting"
            state: State = "posting" if unsure else "refused"
            return replace(item, state=state, detail=plain(exc)), None
        keep(current)
    try:
        after, ring = rung(services, cycle, current, checked=current is not item)
        if item.state == "rung" and after.state == "ring-failed":
            return rung(services, cycle, after, checked=True)
        return after, ring
    except (ServiceError, ValueError) as exc:
        return replace(current, detail=plain(exc)), None


def line(item: Asked, state: Seen) -> str:
    if state == "ended":
        return f"{label(item)}: ended"
    words = {
        "listed": "not asked yet",
        "refused": f"not asked: {item.detail}",
        "posting": f"the notice may not have been stored: {item.detail}",
        "posted": f"notice stored, ring not confirmed: {item.detail}",
        "ring-failed": f"notice stored, ring failed: {item.detail}",
        "rung": (
            "asked, still running"
            if item.detail is None
            else f"asked in an earlier run, and asking again failed: {item.detail}; still running"
        ),
    }[item.state]
    unverified = "; its process is not on record, so its end cannot be confirmed"
    return f"{label(item)}: {words}{unverified if state == 'unverified' else ''}"


def verdict(cycle: Cycle, states: Mapping[str, Seen], arrived: bool, forcing: bool) -> str:
    left = [item for item in cycle.sessions if states[item.session_id] != "ended"]
    short = cycle.id[:8]
    if arrived and not left:
        return (
            f"Shutdown {short}: the recorded sessions have ended, but the bound sessions "
            "changed meanwhile. Run it again to continue."
        )
    if not cycle.sessions:
        return f"Shutdown {short}: no bound session was found, so nothing was asked."
    if not left:
        return f"Shutdown {short}: all {len(cycle.sessions)} sessions have ended."
    names = ", ".join(label(item) for item in left)
    advice = (
        "What was found for each is said above. Run it again to continue; "
        "`slimemold cycle status` shows what still runs."
        if forcing
        else "Run it again to continue; `slimemold attach NAME` shows a session."
    )
    return f"Shutdown {short}: not ended: {names}. {advice}"


def begun(directory: Path, console: Console, new_id: str) -> Cycle:
    now = int(console.now())
    found = load(directory / NAME)
    since = now if console.counts_from is None else console.counts_from
    if found is None:
        return Cycle(new_id, since)
    if now - found.started_at < CONTINUES_FOR:
        console.say(f"Continuing shutdown {found.id[:8]}.")
        return found
    (directory / NAME).replace(directory / PREVIOUS)
    console.say(f"The record of shutdown {found.id[:8]} is old; it is now {PREVIOUS}.")
    return Cycle(new_id, since)


def waited(
    cycle: Cycle,
    look: Look,
    console: Console,
    states: Mapping[str, Seen],
    confirmed: Confirmed | None = None,
) -> tuple[Mapping[str, Seen], Notices]:
    waiting = [i for i in cycle.sessions if i.state == "rung" and states[i.session_id] != "ended"]
    if not waiting:
        return states, NO_NOTICES
    console.say(f"Waiting up to {int(console.wait)} seconds for {len(waiting)} sessions to end.")
    if confirmed is not None:
        console.say(FORCING)
    current = dict(states)
    since: dict[str, float] = {}
    unanswered: str | None = None
    deadline = console.elapsed() + console.wait
    while True:
        try:
            table = look()[1]
        except LOOK_ERRORS as exc:
            console.say(f"processes could not be listed: {plain(exc)}")
        else:
            for item in waiting:
                current[item.session_id] = seen(item, table)
                if current[item.session_id] == "ended":
                    console.say(line(item, "ended"))
            waiting = [item for item in waiting if current[item.session_id] != "ended"]
        if confirmed is not None and waiting:
            try:
                found = confirmed([item for item in waiting if item.session_id not in since])
            except (ServiceError, ValueError, OSError) as exc:
                unanswered = plain(exc)
            else:
                unanswered = None
                since.update(dict.fromkeys(found, console.elapsed()))
        left = deadline - console.elapsed()
        if not waiting or left <= 0:
            return current, Notices(since, unanswered)
        console.sleep(min(POLL, left))


def generation(item: Asked) -> tuple[int | None, str | None]:
    return item.pid, item.process_started_at


def rebound(old: Asked, live: Asked) -> Asked:
    if generation(old) == generation(live) or old.state == "listed":
        return replace(live, **{f: getattr(old, f) for f in DELIVERY})
    return replace(live, attempt=old.attempt + 1)


def refreshed(cycle: Cycle, found: Sequence[Asked]) -> Cycle:
    live = {item.session_id: item for item in found}
    return replace(
        cycle,
        sessions=tuple(
            rebound(old, live[old.session_id]) if old.session_id in live else old
            for old in cycle.sessions
        ),
    )


def late(cycle: Cycle, bindings: Mapping[str, Binding]) -> list[str]:
    known = {(item.session_id, generation(item)) for item in cycle.sessions}
    return [
        f"{label(item)}: bound after the sessions were asked; not asked"
        for item in listed(bindings)[0]
        if (item.session_id, generation(item)) not in known
    ]


def kept(directory: Path, cycle: Cycle, changed: Asked) -> None:
    save(directory / NAME, updated(cycle, changed))


def forceable(item: Asked, may_force: frozenset[str] | None) -> bool:
    return may_force is None or item.agent in may_force


def confirmed_sessions(
    services: Clock,
    rings: Mapping[str, str],
    items: Sequence[Asked],
    may_force: frozenset[str] | None = None,
) -> frozenset[str]:
    session_of = {
        rings[i.session_id]: i.session_id
        for i in items
        if i.session_id in rings and forceable(i, may_force)
    }
    return frozenset(session_of[ring] for ring in services.confirmed_rings(session_of))


def staying(
    cycle: Cycle,
    final: Mapping[str, Seen],
    rings: Mapping[str, str],
    notices: Notices,
    may_force: frozenset[str] | None = None,
) -> tuple[list[Staying], list[Asked], list[Asked]]:
    running = [
        item
        for item in cycle.sessions
        if final[item.session_id] == "running" and item.state == "rung"
    ]
    return (
        [
            Staying(item, notices.since.get(item.session_id))
            for item in running
            if item.session_id in rings and forceable(item, may_force)
        ],
        [item for item in running if item.session_id not in rings and forceable(item, may_force)],
        [item for item in running if not forceable(item, may_force)],
    )


def with_survivors(
    cycle: Cycle, survivors: Survivors, final: Mapping[str, Seen], told: Sequence[str], say: Say
) -> tuple[Mapping[str, Seen], str | None]:
    try:
        found, problem = survivors(cycle.id)
    except LOOK_ERRORS as exc:
        found, problem = {}, f"could not be checked: {printable(exc)}"
    for session, said in found.items():
        if session not in told:
            say(said)
    unchecked = None if problem is None else f"Earlier forced ends {problem}"
    return {**final, **{s: "running" for s in found if s in final}}, unchecked


def shut_down(
    services: Clock, directory: Path, look: Look, console: Console, options: Options
) -> Outcome:
    new_id, force = options.new_id, options.force
    began = console.elapsed()
    bindings, table = look()
    found, problems = listed(bindings)
    cycle = with_new(refreshed(begun(directory, console, new_id), found), found)
    save(directory / NAME, cycle)
    for problem in problems:
        console.say(problem)
    states: dict[str, Seen] = {item.session_id: seen(item, table) for item in cycle.sessions}
    rings: dict[str, str] = {}
    for item in sorted(cycle.sessions, key=lambda item: item.state == "rung"):
        if states[item.session_id] == "ended":
            console.say(line(item, states[item.session_id]))
            continue
        if console.ask_within is not None and console.elapsed() - began >= console.ask_within:
            console.say(f"{label(item)}: left for the next run, asking took too long")
            continue

        after, ring = asked(services, cycle, item, partial(kept, directory, cycle))
        if ring is not None:
            rings[item.session_id] = ring
        after = replace(after, asked_at=item.asked_at or int(console.now()))
        cycle = updated(cycle, after)
        save(directory / NAME, cycle)
        console.say(line(after, states[item.session_id]))
    may_force = options.may_force
    will_force = force is not None and any(
        forceable(item, may_force) and item.session_id in rings
        for item in cycle.sessions
        if item.state == "rung" and states[item.session_id] != "ended"
    )
    confirmed = (
        partial(confirmed_sessions, services, rings, may_force=may_force) if will_force else None
    )
    final, notices = waited(cycle, look, console, states, confirmed)
    rung_now, unrung, unforced = staying(cycle, final, rings, notices, may_force)
    if force is not None:
        for item in unforced:
            console.say(
                f"{label(item)}: not ended by force: {item.agent} is not in clock_recipients; "
                "close it yourself"
            )
        for item in unrung:
            console.say(
                f"{label(item)}: not ended by force: no ring for it was accepted in this run; "
                "run this again or close it yourself"
            )
        if rung_now:
            ended = force(cycle.id, rung_now, notices.unanswered)
            final = {**final, **dict.fromkeys(ended, "ended")}
    told = [one.item.session_id for one in rung_now] if force is not None else []
    final, unchecked = with_survivors(cycle, options.survivors, final, told, console.say)
    try:
        arrived = late(cycle, look()[0])
    except LOOK_ERRORS as exc:
        arrived = [f"the bound sessions could not be read again: {plain(exc)}"]
    for problem in arrived:
        console.say(problem)
    console.say(verdict(cycle, final, bool(arrived), force is not None))
    if unchecked is not None:
        console.say(unchecked)
    left = tuple(
        Left(item.agent, item.session_id, item.state, final[item.session_id])
        for item in cycle.sessions
        if final[item.session_id] != "ended"
    )
    unsettled = () if unchecked is None else (unchecked,)
    return Outcome(cycle.id, len(final), left, (*problems, *arrived, *unsettled))
