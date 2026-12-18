import sqlite3
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Literal, Protocol

from slimemold.clock_io import EXIT_STEP, DeliveryFailed, ServiceError, identifier
from slimemold.cycle_record import (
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
from slimemold.self_exit import Process
from slimemold.terminal import Binding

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
    def ring(self, old: str, key: str, text: str) -> None: ...


@dataclass(frozen=True)
class Console:
    say: Callable[[str], None]
    now: Callable[[], float]
    elapsed: Callable[[], float]
    sleep: Callable[[float], None]
    wait: float
    ask_within: float | None = None
    counts_from: int | None = None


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


def rung(services: Clock, cycle: Cycle, item: Asked, *, checked: bool) -> Asked:
    if not checked:
        services.check_recipient(item.agent)
        services.participants(item.agent, item.session_id)
    text = f"Fleet shutdown notice; read: callboard read {item.message}"
    try:
        services.ring(item.session_id, ring_key(cycle.id, item), text)
    except DeliveryFailed as exc:
        return replace(item, state="ring-failed", attempt=item.attempt + 1, detail=plain(exc))
    return replace(item, state="rung", detail=None)


def asked(services: Clock, cycle: Cycle, item: Asked, keep: Callable[[Asked], None]) -> Asked:
    current = item
    if step(item) == "post":
        attempted: list[Asked] = []

        def marking(marked: Asked) -> None:
            attempted.append(marked)
            keep(marked)

        try:
            current = posted(services, cycle, item, marking)
        except ServiceError as exc:
            return replace(item, state="posting", detail=plain(exc))
        except ValueError as exc:
            unsure = bool(attempted) or item.state == "posting"
            return replace(item, state="posting" if unsure else "refused", detail=plain(exc))
        keep(current)
    try:
        after = rung(services, cycle, current, checked=current is not item)
        if item.state == "rung" and after.state == "ring-failed":
            return rung(services, cycle, after, checked=True)
        return after
    except (ServiceError, ValueError) as exc:
        return replace(current, detail=plain(exc))


def line(item: Asked, state: Seen) -> str:
    if state == "ended":
        return f"{label(item)}: ended"
    words = {
        "listed": "not asked yet",
        "refused": f"not asked: {item.detail}",
        "posting": f"the notice may not have been stored: {item.detail}",
        "posted": f"notice stored, ring not confirmed: {item.detail}",
        "ring-failed": f"notice stored, ring failed: {item.detail}",
        "rung": "asked, still running",
    }[item.state]
    unverified = "; its process is not on record, so its end cannot be confirmed"
    return f"{label(item)}: {words}{unverified if state == 'unverified' else ''}"


def verdict(cycle: Cycle, states: Mapping[str, Seen], arrived: bool) -> str:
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
    return (
        f"Shutdown {short}: not ended: {names}. Run it again to continue; "
        "`slimemold attach NAME` shows a session."
    )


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
    cycle: Cycle, look: Look, console: Console, states: Mapping[str, Seen]
) -> Mapping[str, Seen]:
    waiting = [i for i in cycle.sessions if i.state == "rung" and states[i.session_id] != "ended"]
    if not waiting:
        return states
    console.say(f"Waiting up to {int(console.wait)} seconds for {len(waiting)} sessions to end.")
    current = dict(states)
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
        left = deadline - console.elapsed()
        if not waiting or left <= 0:
            return current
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


def shut_down(
    services: Clock, directory: Path, look: Look, console: Console, new_id: str
) -> Outcome:
    began = console.elapsed()
    bindings, table = look()
    found, problems = listed(bindings)
    cycle = with_new(refreshed(begun(directory, console, new_id), found), found)
    save(directory / NAME, cycle)
    for problem in problems:
        console.say(problem)
    states: dict[str, Seen] = {item.session_id: seen(item, table) for item in cycle.sessions}
    for item in sorted(cycle.sessions, key=lambda item: item.state == "rung"):
        if states[item.session_id] == "ended":
            console.say(line(item, states[item.session_id]))
            continue
        if console.ask_within is not None and console.elapsed() - began >= console.ask_within:
            console.say(f"{label(item)}: left for the next run, asking took too long")
            continue

        after = asked(services, cycle, item, partial(kept, directory, cycle))
        after = replace(after, asked_at=item.asked_at or int(console.now()))
        cycle = updated(cycle, after)
        save(directory / NAME, cycle)
        console.say(line(after, states[item.session_id]))
    final = waited(cycle, look, console, states)
    try:
        arrived = late(cycle, look()[0])
    except LOOK_ERRORS as exc:
        arrived = [f"the bound sessions could not be read again: {plain(exc)}"]
    for problem in arrived:
        console.say(problem)
    console.say(verdict(cycle, final, bool(arrived)))
    left = tuple(
        Left(item.agent, item.session_id, item.state, final[item.session_id])
        for item in cycle.sessions
        if final[item.session_id] != "ended"
    )
    return Outcome(cycle.id, len(final), left, (*problems, *arrived))
