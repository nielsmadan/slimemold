import subprocess
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

from slimemold.fleet_cycle.cycle_record import NAME, Cycle, load, plain, save
from slimemold.fleet_cycle.cycle_shutdown import EXIT_UNFINISHED, POLL, Console
from slimemold.scheduler.clock_io import ServiceError, Snapshot

DONE = "cycle.done.json"
WAITING = "cycle.waiting.json"
LOOK_ERRORS = (ServiceError, ValueError, KeyError, OSError, subprocess.SubprocessError)
NO_RECORD_REMEDY = "Without it this command starts nothing; start the agents by hand."
WAITING_REMEDY = "It names agents that waited for their provider. Correct it, or start them by hand and remove it."
AGAIN = "Run this again"
ALONE = " Send them no message until the last line: a second start can open a second session."
Presence = Literal["back", "earlier", "exited", "absent", "unclear"]
Reply = Literal["requested", "failed", "unknown"]


class RoundEvidence(Protocol):
    def note_live(self, agent: str, session_id: str) -> None: ...
    def exited_session(self, agent: str, view: Snapshot, earlier: frozenset[str]) -> str | None: ...
    def set_exited(self, agents: Sequence[str]) -> None: ...


class Requester(Protocol):
    def request_start(  # noqa: PLR0913
        self,
        agent: str,
        *,
        cause: str,
        key: str,
        prompt: str,
        within: float | None = None,
        source: str = "manual",
        for_slot: str | None = None,
        cycle_id: str | None = None,
    ) -> None: ...


class Starter(Requester, Protocol):
    def check_recipient(self, agent: str) -> None: ...
    def views(self, names: Sequence[str]) -> Mapping[str, Snapshot | str]: ...
    def provider_hold(self, agent: str) -> str | None: ...


@dataclass(frozen=True)
class Observed:
    presence: Presence
    detail: str = ""
    session_id: str | None = None


def prompt(cycle_id: str) -> str:
    return (
        f"Fleet start after shutdown {cycle_id}. The fleet was shut down and is being started "
        "again. Consult your standing instructions, read your memory.md and state/current.md, "
        "end your away status on Callboard if you set one, and carry on with your work in "
        "flight. No new task is assigned by this notification."
    )


def start_key(cycle_id: str, agent: str, run: str) -> str:
    return f"cycle:{cycle_id}:start:{agent}:{run}"


def agents(cycle: Cycle) -> list[str]:
    return list(dict.fromkeys(item.agent for item in cycle.sessions))


def allowed(services: Starter, agent: str) -> bool:
    try:
        services.check_recipient(agent)
    except ValueError:
        return False
    return True


def read(view: Snapshot | str, earlier: frozenset[str]) -> Observed:
    if isinstance(view, str):
        return Observed("unclear", plain(view))
    if view.live is not None:
        return Observed("earlier" if view.live in earlier else "back", session_id=view.live)
    return Observed("unclear", plain(view.blocked)) if view.blocked else Observed("absent")


def looked(
    services: Starter,
    cycle: Cycle,
    names: Sequence[str],
    evidence: RoundEvidence | None = None,
) -> dict[str, Observed]:
    if not names:
        return {}
    try:
        views = services.views(names)
    except LOOK_ERRORS as exc:
        return {agent: Observed("unclear", plain(exc)) for agent in names}
    found: dict[str, Observed] = {}
    for agent in names:
        earlier = frozenset(item.session_id for item in cycle.sessions if item.agent == agent)
        view = views[agent]
        obs = read(view, earlier)
        if evidence is not None and not isinstance(view, str):
            if obs.presence == "back" and obs.session_id is not None:
                evidence.note_live(agent, obs.session_id)
            elif (
                obs.presence == "absent"
                and not view.failed_before_ready
                and (sid := evidence.exited_session(agent, view, earlier)) is not None
            ):
                obs = Observed("exited", session_id=sid)
        found[agent] = obs
    return found


def request_reply(  # noqa: PLR0913
    services: Requester,
    agent: str,
    *,
    cause: str,
    key: str,
    prompt: str,
    within: float | None = None,
    source: str = "manual",
    cycle_id: str | None = None,
) -> tuple[Reply, str]:
    try:
        services.request_start(
            agent,
            cause=cause,
            key=key,
            prompt=prompt,
            within=within,
            source=source,
            cycle_id=cycle_id,
        )
    except ServiceError as exc:
        return ("failed" if exc.payload.get("error") else "unknown"), plain(exc)
    except LOOK_ERRORS as exc:
        return "unknown", plain(exc)
    return "requested", ""


def requested(
    services: Starter, cycle: Cycle, agent: str, run: str, within: float
) -> tuple[Reply, str]:
    return request_reply(
        services,
        agent,
        cause=f"cycle {cycle.id[:8]}",
        key=start_key(cycle.id, agent, run),
        prompt=prompt(cycle.id),
        within=within,
        source="cycle",
        cycle_id=cycle.id,
    )


def first_line(agent: str, seen: Observed) -> str:
    if seen.presence == "back":
        return f"{agent}: already running"
    if seen.presence == "earlier":
        return f"{agent}: still runs its session from before the shutdown; not started"
    if seen.presence == "exited":
        return f"{agent}: bound after shutdown, since exited (exit reason unknown); not started"
    return f"{agent}: not started: {seen.detail}"


def reply_line(agent: str, reply: Reply, detail: str) -> str:
    if reply == "requested":
        return f"{agent}: start requested"
    if reply == "failed":
        return f"{agent}: start failed: {detail}"
    return f"{agent}: no clear reply to the start request ({detail}); waiting for it"


def verdict(
    cycle: Cycle,
    final: Mapping[str, Observed],
    left_out: Sequence[str],
    holds: Mapping[str, str],
) -> str:
    head = f"Start after shutdown {cycle.id[:8]}"
    out = f" Left out, not in clock_recipients: {', '.join(left_out)}." if left_out else ""
    out += "".join(f" {agent} was not started: {why}." for agent, why in holds.items())
    out += f" {AGAIN} then to start what waits." if holds else ""
    if not final:
        return f"{head}: nothing was started.{out or ' The shutdown recorded no session.'}"
    exited = [a for a, seen in final.items() if seen.presence == "exited"]
    groups = {
        "not back": [a for a, seen in final.items() if seen.presence == "absent"],
        "still in the session from before the shutdown": [
            a for a, seen in final.items() if seen.presence == "earlier"
        ],
        "could not be confirmed": [
            f"{a} ({seen.detail})" for a, seen in final.items() if seen.presence == "unclear"
        ],
        "returned and since exited (exit reason unknown)": exited,
    }
    back = sum(seen.presence == "back" for seen in final.values())
    exited_note = (
        " Do not assume those exits were clean; check their sessions before starting them again."
        if exited
        else ""
    )
    open_ = "; ".join(f"{what}: {', '.join(who)}" for what, who in groups.items() if who)
    if not open_:
        return f"{head}: all {len(final)} agents are running.{out}"
    if (
        len(groups["not back"])
        + len(groups["still in the session from before the shutdown"])
        + len(groups["could not be confirmed"])
        == 0
    ):
        return f"{head}: {back} of {len(final)} agents are running; {open_}.{exited_note}{out}"
    return (
        f"{head}: {back} of {len(final)} agents are running; {open_}.{exited_note} "
        f"{AGAIN} once it is clear. An agent whose state stays unclear has to be "
        f"checked and started by hand; docs/user/pausing-and-stopping.md says how.{out}"
    )


def waited(
    services: Starter, cycle: Cycle, waiting: Sequence[str], console: Console, deadline: float
) -> None:
    left = max(0, int(deadline - console.elapsed()))
    if not waiting or left <= 0:
        return
    console.say(f"Waiting up to {left} seconds for {len(waiting)} agents to be running.")
    pending = list(waiting)
    while True:
        now = looked(services, cycle, pending)
        for agent in pending:
            if now[agent].presence == "back":
                console.say(f"{agent}: running")
        pending = [agent for agent in pending if now[agent].presence != "back"]
        left = max(0, int(deadline - console.elapsed()))
        if not pending or left <= 0:
            return
        console.sleep(min(POLL, left))


@dataclass(frozen=True)
class Recorded:
    cycle: Cycle
    earlier: frozenset[str]
    problem: str | None = None


def recorded(directory: Path) -> Recorded:
    latest = load(directory / NAME, NO_RECORD_REMEDY)
    try:
        carried, problem = load(directory / WAITING, WAITING_REMEDY), None
    except ValueError as exc:
        if latest is None:
            raise
        carried, problem = None, str(exc)
    found = [cycle for cycle in (latest, carried) if cycle is not None]
    if not found:
        done = " The last start completed." if (directory / DONE).exists() else ""
        raise ValueError(f"no shutdown is on record in {directory / NAME}.{done}")
    sessions = {item.session_id: item for cycle in found for item in cycle.sessions}
    return Recorded(
        replace(found[0], sessions=tuple(sessions.values())),
        frozenset(item.agent for item in carried.sessions) if carried else frozenset(),
        problem,
    )


def note_waiting(directory: Path, cycle: Cycle, waits: Collection[str]) -> None:
    if waits:
        left = tuple(item for item in cycle.sessions if item.agent in waits)
        save(directory / WAITING, replace(cycle, sessions=left))
    else:
        (directory / WAITING).unlink(missing_ok=True)


def _conclude_start(  # noqa: PLR0913
    directory: Path,
    record: Recorded,
    last: Mapping[str, Observed],
    holds: Mapping[str, str],
    *,
    left_out: Sequence[str],
    console: Console,
    evidence: RoundEvidence | None,
) -> tuple[int, str]:
    cycle = record.cycle
    returned = {agent for agent, seen in last.items() if seen.presence in ("back", "exited")}
    active_holds = {agent: why for agent, why in holds.items() if agent not in returned}
    final = {
        agent: seen
        for agent, seen in last.items()
        if agent not in active_holds or seen.presence != "absent"
    }
    if evidence is not None:
        evidence.set_exited(sorted(a for a, seen in final.items() if seen.presence == "exited"))
    text = verdict(cycle, final, left_out, active_holds)
    if record.problem is not None:
        text += f" {record.problem}"
    console.say(text)
    if record.problem is None:
        note_waiting(directory, cycle, active_holds.keys() | (record.earlier - returned))
    if final.keys() - returned or record.problem is not None:
        return EXIT_UNFINISHED, text
    if (directory / NAME).exists():
        (directory / NAME).replace(directory / DONE)
    return 0, text


def start(  # noqa: PLR0913
    services: Starter,
    directory: Path,
    console: Console,
    run: str,
    held: Callable[[], str | None] = lambda: None,
    *,
    evidence: RoundEvidence | None = None,
) -> tuple[int, str]:
    record = recorded(directory)
    cycle = record.cycle
    names = [agent for agent in agents(cycle) if allowed(services, agent)]
    left_out = [agent for agent in agents(cycle) if agent not in names]
    begun = datetime.fromtimestamp(cycle.started_at, UTC).strftime("%Y-%m-%d %H:%M UTC")
    console.say(
        f"Start after shutdown {cycle.id[:8]} of {begun}: {', '.join(names) or 'no agent'}."
        f"{ALONE if names else ''}"
    )
    budget = console.wait if console.ask_within is None else console.ask_within
    asking = console.elapsed() + budget
    deadline = console.elapsed() + console.wait
    first = looked(services, cycle, names, evidence)
    waiting: list[str] = []
    holds: dict[str, str] = {}
    for agent in names:
        if first[agent].presence != "absent":
            console.say(first_line(agent, first[agent]))
            continue
        try:
            reason = services.provider_hold(agent)
        except ValueError as exc:
            console.say(f"{agent}: not started: {plain(exc)}")
            continue
        if reason is not None:
            holds[agent] = reason
            console.say(f"{agent}: not started: {reason}")
            continue
        left = asking - console.elapsed()
        if left < 1:
            console.say(f"{agent}: not started: the wait of {int(budget)} seconds is over")
            continue
        if reason := held():
            console.say(f"{agent}: not started: {reason}")
            continue
        console.say(f"{agent}: starting")
        reply, detail = requested(services, cycle, agent, run, left)
        console.say(reply_line(agent, reply, detail))
        if reply != "failed":
            waiting.append(agent)
    waited(services, cycle, waiting, console, deadline)
    last = looked(services, cycle, names, evidence)
    return _conclude_start(
        directory, record, last, holds, left_out=left_out, console=console, evidence=evidence
    )
