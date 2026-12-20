import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

from slimemold.clock_io import ServiceError, Snapshot
from slimemold.cycle_record import NAME, Cycle, load, plain
from slimemold.cycle_shutdown import EXIT_UNFINISHED, POLL, Console

DONE = "cycle.done.json"
LOOK_ERRORS = (ServiceError, ValueError, KeyError, OSError, subprocess.SubprocessError)
NO_RECORD_REMEDY = "Without it this command starts nothing; start the agents by hand."
AGAIN = "Run this again"
ALONE = " Send them no message until the last line: a second start can open a second session."
Presence = Literal["back", "earlier", "absent", "unclear"]
Reply = Literal["requested", "failed", "unknown"]


class Requester(Protocol):
    def request_start(
        self, agent: str, *, cause: str, key: str, prompt: str, within: float | None = None
    ) -> None: ...


class Starter(Requester, Protocol):
    def check_recipient(self, agent: str) -> None: ...
    def views(self, names: Sequence[str]) -> Mapping[str, Snapshot | str]: ...


@dataclass(frozen=True)
class Observed:
    presence: Presence
    detail: str = ""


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
        return Observed("earlier" if view.live in earlier else "back")
    return Observed("unclear", plain(view.blocked)) if view.blocked else Observed("absent")


def looked(services: Starter, cycle: Cycle, names: Sequence[str]) -> dict[str, Observed]:
    if not names:
        return {}
    try:
        views = services.views(names)
    except LOOK_ERRORS as exc:
        return {agent: Observed("unclear", plain(exc)) for agent in names}
    return {
        agent: read(
            views[agent],
            frozenset(item.session_id for item in cycle.sessions if item.agent == agent),
        )
        for agent in names
    }


def request_reply(  # noqa: PLR0913
    services: Requester,
    agent: str,
    *,
    cause: str,
    key: str,
    prompt: str,
    within: float | None = None,
) -> tuple[Reply, str]:
    try:
        services.request_start(agent, cause=cause, key=key, prompt=prompt, within=within)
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
    )


def first_line(agent: str, seen: Observed) -> str:
    if seen.presence == "back":
        return f"{agent}: already running"
    if seen.presence == "earlier":
        return f"{agent}: still runs its session from before the shutdown; not started"
    return f"{agent}: not started: {seen.detail}"


def reply_line(agent: str, reply: Reply, detail: str) -> str:
    if reply == "requested":
        return f"{agent}: start requested"
    if reply == "failed":
        return f"{agent}: start failed: {detail}"
    return f"{agent}: no clear reply to the start request ({detail}); waiting for it"


def verdict(cycle: Cycle, final: Mapping[str, Observed], left_out: Sequence[str]) -> str:
    head = f"Start after shutdown {cycle.id[:8]}"
    out = f" Left out, not in clock_recipients: {', '.join(left_out)}." if left_out else ""
    if not final:
        return f"{head}: nothing was started.{out or ' The shutdown recorded no session.'}"
    groups = {
        "not back": [a for a, seen in final.items() if seen.presence == "absent"],
        "still in the session from before the shutdown": [
            a for a, seen in final.items() if seen.presence == "earlier"
        ],
        "could not be confirmed": [
            f"{a} ({seen.detail})" for a, seen in final.items() if seen.presence == "unclear"
        ],
    }
    open_ = "; ".join(f"{what}: {', '.join(who)}" for what, who in groups.items() if who)
    if not open_:
        return f"{head}: all {len(final)} agents are running.{out}"
    back = sum(seen.presence == "back" for seen in final.values())
    return (
        f"{head}: {back} of {len(final)} agents are running; {open_}. "
        f"{AGAIN} once it is clear. An agent whose state stays unclear has to be "
        f"checked and started by hand; the README says how.{out}"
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


def start(
    services: Starter,
    directory: Path,
    console: Console,
    run: str,
    held: Callable[[], str | None] = lambda: None,
) -> tuple[int, str]:
    cycle = load(directory / NAME, NO_RECORD_REMEDY)
    if cycle is None:
        done = " The last start completed." if (directory / DONE).exists() else ""
        raise ValueError(f"no shutdown is on record in {directory / NAME}.{done}")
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
    first = looked(services, cycle, names)
    waiting: list[str] = []
    for agent in names:
        if first[agent].presence != "absent":
            console.say(first_line(agent, first[agent]))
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
    final = looked(services, cycle, names)
    text = verdict(cycle, final, left_out)
    console.say(text)
    if any(seen.presence != "back" for seen in final.values()):
        return EXIT_UNFINISHED, text
    (directory / NAME).replace(directory / DONE)
    return 0, text
