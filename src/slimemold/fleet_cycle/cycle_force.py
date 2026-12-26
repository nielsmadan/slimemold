import contextlib
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Literal, get_args

from slimemold.config.service_policy import StartDecision
from slimemold.fleet_cycle.cycle_record import ID, Asked, count, plain, read, write
from slimemold.fleet_cycle.cycle_shutdown import (
    LOOK_ERRORS,
    Console,
    Look,
    Staying,
    label,
    line,
    seen,
)
from slimemold.runtime.events import CYCLE_FORCED, printable
from slimemold.runtime.layout import valid_name
from slimemold.runtime.self_exit import Process
from slimemold.runtime.store import STORE_ERRORS
from slimemold.scheduler.clock_io import identifier
from slimemold.sessions.terminal import Binding, Listed, Target, same_generation

NAME = "cycle.forced.json"
PREVIOUS = "cycle.forced.previous.json"
VERSION = 1
LIMIT = 1024 * 1024
SETTLE = 15
SETTLE_POLL = 1
FORCE_AFTER = 60
LEAST_WAIT = 90
NAMED = 8
REMEDY = (
    "Move it away and this command starts a new one; the processes noted in it are then no "
    "longer looked at."
)
WHAT = "record of forced ends"
UNBOUND = "Bellhop no longer binds a session to this agent; close what is left of it yourself"
NEXT_RUNG = "or with --force-unseen to end it anyway"
UNNOTED = (
    "were checked, but one an earlier run began could not be written to the run history, so "
    "no alert will report it"
)
STOPPED = "the run that began this end stopped before it saw the outcome"
Outcome = Literal[
    "ending", "ended", "ended by itself", "left alone", "still running", "not observed"
]
Seen = Literal["ended", "still running", "not observed"]
OUTCOMES = get_args(Outcome)
ENDED = ("ended", "ended by itself")
UNSETTLED = ("ending", "still running", "not observed")
ATTEMPTED = ("ended", "still running", "not observed")
Table = Mapping[int, Process]
Member = tuple[int, str]


def unpaused(pause: StartDecision) -> str | None:
    if pause.decision == "paused":
        return None
    if pause.decision == "unavailable":
        return f"the pause could not be checked ({plain(pause.reason)}); run this again"
    return "starts are no longer paused; set the pause again, then run this again"


@dataclass(frozen=True)
class Manner:
    word: str
    name: str
    previous: str
    next_rung: str = NEXT_RUNG


SHUTDOWN = Manner("shutdown", NAME, PREVIOUS)


@dataclass(frozen=True)
class Edges:
    look: Look
    processes: Callable[[], Table]
    panes: Callable[[str], tuple[Listed, str | None]]
    close: Callable[[str, str, int], tuple[bool | None, str]]
    pause: Callable[[], StartDecision]
    unsaved: Callable[[], tuple[Sequence[str], Sequence[str]]]
    note: Callable[[Mapping[str, object]], None]
    own: int
    barred: Callable[[StartDecision], str | None] = unpaused


@dataclass(frozen=True)
class Forcing:
    edges: Edges
    directory: Path
    console: Console
    unseen: bool
    manner: Manner = SHUTDOWN

    @property
    def path(self) -> Path:
        return self.directory / self.manner.name


@dataclass(frozen=True)
class Entry:
    agent: str
    session_id: str
    harness: str
    pid: int | None
    process_started_at: str | None
    at: int
    shown_for: int | None
    outcome: Outcome
    detail: str | None = None
    socket: str | None = None
    pane: str | None = None
    members: tuple[Member, ...] = ()
    closed: bool = False


@dataclass(frozen=True)
class Run:
    at: int
    unseen: bool
    unsaved: tuple[str, ...]
    unread: tuple[str, ...]
    entries: tuple[Entry, ...] = ()


@dataclass(frozen=True)
class Record:
    id: str
    runs: tuple[Run, ...] = ()


@dataclass(frozen=True)
class Plan:
    socket: str
    pane: str
    root: int
    members: tuple[Member, ...]


@dataclass(frozen=True)
class Bound:
    binding: Binding
    bindings: Mapping[str, Binding]
    table: Table


@dataclass(frozen=True)
class Left:
    reason: str


@dataclass(frozen=True)
class Gone:
    pass


def is_text(value: object) -> bool:
    return isinstance(value, str) and value.isprintable()


def read_member(value: object) -> Member:
    match value:
        case [int(pid), str(started)] if type(pid) is int and pid > 0:
            datetime.fromisoformat(started)
            return pid, started
        case _:
            raise ValueError("unexpected process in an entry")


def read_entry(value: object) -> Entry:
    if not isinstance(value, dict) or value.keys() != Entry.__dataclass_fields__.keys():
        raise ValueError("unexpected entry")
    pid, started, shown_for = value["pid"], value["process_started_at"], value["shown_for"]
    detail, socket, pane, listed = value["detail"], value["socket"], value["pane"], value["members"]
    closing = value["outcome"] == "ending" or value["outcome"] in ATTEMPTED
    if (
        not isinstance(value["agent"], str)
        or not valid_name(value["agent"])
        or not isinstance(value["harness"], str)
        or not valid_name(value["harness"])
        or not (pid is None or (count(pid) and pid > 0))
        or not (started is None or is_text(started))
        or not count(value["at"])
        or not (shown_for is None or count(shown_for))
        or value["outcome"] not in OUTCOMES
        or not (detail is None or is_text(detail))
        or not (socket is None or is_text(socket))
        or not (pane is None or (isinstance(pane, str) and re.fullmatch(r"%[0-9]+", pane)))
        or not isinstance(listed, list)
        or (closing and (socket is None or pane is None or not listed))
        or type(value["closed"]) is not bool
        or (value["closed"] and (not closing or value["outcome"] == "ending"))
    ):
        raise ValueError("unexpected entry")
    return Entry(
        agent=value["agent"],
        session_id=identifier(value["session_id"]),
        harness=value["harness"],
        pid=pid,
        process_started_at=started,
        at=value["at"],
        shown_for=shown_for,
        outcome=value["outcome"],
        detail=detail,
        socket=socket,
        pane=pane,
        members=tuple(read_member(item) for item in listed),
        closed=value["closed"],
    )


def read_lines(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(is_text(item) for item in value):
        raise ValueError("unexpected list of work")
    return tuple(value)


def read_run(value: object) -> Run:
    if not isinstance(value, dict) or value.keys() != Run.__dataclass_fields__.keys():
        raise ValueError("unexpected run")
    if (
        not count(value["at"])
        or type(value["unseen"]) is not bool
        or not isinstance(value["entries"], list)
    ):
        raise ValueError("unexpected run")
    return Run(
        value["at"],
        value["unseen"],
        read_lines(value["unsaved"]),
        read_lines(value["unread"]),
        tuple(read_entry(item) for item in value["entries"]),
    )


def decode(document: str) -> Record:
    data = json.loads(document)
    if (
        not isinstance(data, dict)
        or data.get("version") != VERSION
        or type(data["version"]) is bool
    ):
        raise ValueError("written by another version of this command")
    if data.keys() != {"version", "id", "runs"} or not isinstance(data["runs"], list):
        raise ValueError("unexpected record")
    if not isinstance(data["id"], str) or not re.fullmatch(ID, data["id"]):
        raise ValueError("unexpected record")
    return Record(data["id"], tuple(read_run(item) for item in data["runs"]))


def load(path: Path) -> Record | None:
    return read(path, decode, WHAT, REMEDY, LIMIT)


def save(path: Path, record: Record) -> None:
    document = {"version": VERSION, "id": record.id, "runs": [asdict(r) for r in record.runs]}
    try:
        write(path, json.dumps(document, sort_keys=True) + "\n", WHAT, LIMIT)
    except ValueError as exc:
        raise ValueError(f"{exc}. {REMEDY}") from None


def members(root: int, table: Table) -> tuple[Member, ...]:
    children: dict[int, list[int]] = {}
    for pid, process in table.items():
        children.setdefault(process.parent, []).append(pid)
    found: set[int] = set()
    queue = [root]
    while queue:
        pid = queue.pop()
        if pid in table and pid not in found:
            found.add(pid)
            queue.extend(children.get(pid, ()))
    return tuple((pid, table[pid].start.isoformat()) for pid in sorted(found))


def remaining(watched: Sequence[Member], table: Table) -> list[int]:
    return [
        pid
        for pid, started in watched
        if pid in table and table[pid].start == datetime.fromisoformat(started)
    ]


def running(pids: Sequence[int]) -> str:
    named = " ".join(str(pid) for pid in pids[:NAMED])
    return f"{len(pids)} of the processes noted in its pane still run: {named}"


def survivors(record: Record, table: Table) -> dict[str, tuple[str, list[int], bool]]:
    found: dict[str, tuple[str, list[int], bool]] = {}
    for done in (done for earlier in record.runs for done in earlier.entries):
        pids = remaining(done.members, table) if done.outcome in UNSETTLED else []
        if pids:
            _, known, closed = found.get(done.session_id, (done.agent, [], False))
            found[done.session_id] = (done.agent, sorted({*known, *pids}), closed or done.closed)
    return found


def survivor_line(session: str, agent: str, pids: Sequence[int], closed: bool) -> str:
    if closed:
        return (
            f"{agent} ({session[:8]}): its tmux pane was closed by force, but {running(pids)}; "
            "end them yourself"
        )
    return (
        f"{agent} ({session[:8]}): an earlier run began to end it by force and its pane may not "
        f"have been closed; {running(pids)}; `slimemold cycle status` shows what runs"
    )


def stopped(record: Record) -> Record:
    return replace(
        record,
        runs=tuple(
            replace(
                earlier,
                entries=tuple(
                    replace(done, outcome="not observed", detail=STOPPED)
                    if done.outcome == "ending"
                    else done
                    for done in earlier.entries
                ),
            )
            for earlier in record.runs
        ),
    )


def surviving(cycle_id: str, forcing: Forcing) -> tuple[dict[str, str], str | None]:
    path = forcing.path
    found = load(path)
    if found is None or found.id != cycle_id:
        return {}, None
    left = survivors(found, forcing.edges.processes())
    said = {session: survivor_line(session, *one) for session, one in left.items()}
    if (settled := stopped(found)) == found:
        return said, None
    try:
        save(path, settled)
    except (OSError, ValueError) as exc:
        return (
            said,
            f"were checked, but the {WHAT} could not be brought up to date: {printable(exc)}",
        )
    for earlier, after in zip(found.runs, settled.runs, strict=True):
        for before, done in zip(earlier.entries, after.entries, strict=True):
            if before == done:
                continue
            unwritten = noted(forcing.edges, forced_event(cycle_id, after, done, forcing.manner))
            if unwritten is not None:
                return said, f"{UNNOTED}: {unwritten}"
    return said, None


def refusal(item: Asked, binding: Binding, table: Table) -> str | None:
    if binding.session_id is None:
        return UNBOUND
    if identifier(binding.session_id) != item.session_id:
        return "Bellhop now binds another session to this agent; run this again"
    if (binding.owner, binding.started_at, binding.harness) != (
        item.pid,
        item.process_started_at,
        item.harness,
    ):
        return "it now runs as another process than the one that was asked; run this again"
    if seen(item, table) != "running":
        return "its process could not be verified; close it yourself"
    return None


def same_place(one: Target, other: Target) -> bool:
    return one.pane == other.pane and os.path.realpath(one.socket) == os.path.realpath(other.socket)


def shared(
    item: Asked, place: Target, bindings: Mapping[str, Binding], inside: Sequence[Member], own: int
) -> str | None:
    pids = {pid for pid, _ in inside}
    if own in pids:
        return "this command runs in its tmux pane; run it from another terminal"
    others = {agent: b for agent, b in bindings.items() if agent != item.agent}
    ownerless = sorted(agent for agent, b in others.items() if b.owner is None)
    if ownerless:
        return (
            f"the bound session of {', '.join(ownerless)} has no recorded process, so it could "
            "be in this pane; close this one yourself"
        )
    beside = sorted(
        agent
        for agent, b in others.items()
        if b.owner in pids or (b.target is not None and same_place(b.target, place))
    )
    if beside:
        return f"its tmux pane also holds the session of {', '.join(beside)}; close it yourself"
    return None


def placed(
    item: Asked, binding: Binding, bindings: Mapping[str, Binding], table: Table, edges: Edges
) -> Plan | Left:
    place = binding.target
    if place is None:
        return Left("Bellhop recorded no tmux pane for it; close it yourself")
    listed, problem = edges.panes(place.socket)
    if listed is None:
        return Left(
            f"its tmux pane could not be checked ({plain(problem)}); run this again or close "
            "it yourself"
        )
    linked = listed.get(place.pane, ())
    if not linked:
        return Left("its process runs, but its tmux pane is not listed; close it yourself")
    if not same_generation(binding, linked[0], table):
        return Left("its process was not found under its tmux pane; close it yourself")
    inside = members(linked[0].root, table)
    if reason := shared(item, place, bindings, inside, edges.own):
        return Left(reason)
    return Plan(place.socket, place.pane, linked[0].root, inside)


def bound(item: Asked, edges: Edges) -> Bound | Left | Gone:
    if problem := edges.barred(edges.pause()):
        return Left(problem)
    bindings, table = edges.look()
    if seen(item, table) == "ended":
        return Gone()
    binding = bindings.get(item.agent)
    if binding is None:
        return Left(UNBOUND)
    if reason := refusal(item, binding, table):
        return Left(reason)
    return Bound(binding, bindings, table)


def established(item: Asked, edges: Edges) -> Plan | Left | Gone:
    found = bound(item, edges)
    if not isinstance(found, Bound):
        return found
    return placed(item, found.binding, found.bindings, found.table, edges)


def still_bound(item: Asked, edges: Edges) -> Left | Gone | None:
    try:
        found = bound(item, edges)
    except LOOK_ERRORS as exc:
        return Left(f"it could not be checked again ({plain(exc)}); run this again")
    return None if isinstance(found, Bound) else found


def observed(watched: Sequence[Member], edges: Edges, console: Console) -> tuple[Seen, list[int]]:
    deadline = console.elapsed() + SETTLE
    while True:
        survive: list[int] | None = None
        with contextlib.suppress(*LOOK_ERRORS):
            survive = remaining(watched, edges.processes())
        if survive == []:
            return "ended", []
        if console.elapsed() >= deadline:
            return ("not observed", []) if survive is None else ("still running", survive)
        console.sleep(SETTLE_POLL)


def rechecked(item: Asked, plan: Plan, edges: Edges) -> Plan | Left | Gone:
    try:
        again = established(item, edges)
    except LOOK_ERRORS as exc:
        return Left(f"it could not be checked again ({plain(exc)}); run this again")
    if not isinstance(again, Plan):
        return again
    if (again.socket, again.pane, again.root) != (plan.socket, plan.pane, plan.root):
        return Left("its tmux pane changed while the record was written; run this again")
    return again


def close_and_watch(
    item: Asked, ending: Entry, plan: Plan, forcing: Forcing, keep: Callable[[Entry], None]
) -> Entry | Left | Gone:
    edges = forcing.edges
    again = rechecked(item, plan, edges)
    if not isinstance(again, Plan):
        return again
    watched = replace(ending, members=tuple(sorted({*plan.members, *again.members})))
    if watched != ending:
        try:
            keep(watched)
        except (OSError, ValueError) as exc:
            return Left(f"the record could not be written first ({plain(exc)}); run this again")
        last = rechecked(item, plan, edges)
        if not isinstance(last, Plan):
            return last
        if not set(last.members) <= set(watched.members):
            return Left(
                "its tmux pane kept gaining processes while the record was written; run this again"
            )
    return closed_and_seen(item, watched, plan, forcing)


def closed_and_seen(
    item: Asked, watched: Entry, plan: Plan, forcing: Forcing
) -> Entry | Left | Gone:
    edges = forcing.edges
    if (changed := still_bound(item, edges)) is not None:
        return changed
    closed, problem = edges.close(plan.socket, plan.pane, plan.root)
    if closed is False:
        return Left(
            "tmux left its pane alone: it no longer holds the process that was checked; "
            "run this again"
        )
    result, survive = observed(watched.members, edges, forcing.console)
    said = [
        *([] if closed else [f"tmux did not confirm closing its pane ({plain(problem)})"]),
        *([running(survive)] if result == "still running" else []),
    ]
    return replace(watched, outcome=result, detail="; ".join(said) or None, closed=bool(closed))


def unshown(shown_for: int | None, next_rung: str, unanswered: str | None) -> str | None:
    if shown_for is None and unanswered is not None:
        return (
            f"Bellhop could not say whether its notice was seen ({plain(unanswered)}); "
            f"run this again, {next_rung}"
        )
    if shown_for is None:
        return (
            "Bellhop has not found its notice in its transcript, so it may never have seen it; "
            f"run this again later, {next_rung}"
        )
    if shown_for < FORCE_AFTER:
        return (
            f"this run first saw Bellhop report its notice as found {shown_for} seconds ago, "
            f"and it gets {FORCE_AFTER}; run this again"
        )
    return None


def entered(alone: Entry, found: Entry | Left | Gone) -> Entry:
    if isinstance(found, Gone):
        return replace(alone, outcome="ended by itself")
    if isinstance(found, Left):
        return replace(alone, detail=printable(found.reason))
    return found


def forced(
    staying: Staying, unanswered: str | None, forcing: Forcing, keep: Callable[[Entry], None]
) -> Entry:
    item, edges, console = staying.item, forcing.edges, forcing.console
    shown_for = (
        None if staying.shown_elapsed is None else int(console.elapsed() - staying.shown_elapsed)
    )
    alone = Entry(
        agent=item.agent,
        session_id=item.session_id,
        harness=item.harness,
        pid=item.pid,
        process_started_at=item.process_started_at,
        at=int(console.now()),
        shown_for=shown_for,
        outcome="left alone",
    )
    next_rung = forcing.manner.next_rung.format(agent=item.agent)
    if not forcing.unseen and (reason := unshown(shown_for, next_rung, unanswered)):
        return replace(alone, detail=reason)
    found: Plan | Left | Gone
    try:
        found = established(item, edges)
    except LOOK_ERRORS as exc:
        found = Left(f"it could not be checked ({plain(exc)}); run this again")
    if not isinstance(found, Plan):
        return entered(alone, found)
    if reason := staying.spared():
        return replace(alone, detail=reason)
    ending = replace(
        alone, outcome="ending", socket=found.socket, pane=found.pane, members=found.members
    )
    try:
        keep(ending)
    except (OSError, ValueError) as exc:
        reason = f"the record could not be written first ({plain(exc)}); run this again"
        return replace(alone, detail=reason)
    return entered(alone, close_and_watch(item, ending, found, forcing, keep))


def result_line(item: Asked, done: Entry) -> str:
    if done.outcome == "ended by itself":
        return line(item, "ended")
    notice = ""
    if done.shown_for is None:
        notice = "; its notice was never found in its transcript"
    elif done.shown_for < FORCE_AFTER:
        notice = f"; it had its notice for {done.shown_for} seconds"
    unlisted = "its processes could not be listed since; `slimemold cycle status` shows what runs"
    said = {
        "ended": (
            f"ended by force: its tmux pane was closed and every process noted in it is gone{notice}"
            if done.closed
            else f"ended: every process noted in its pane is gone, though {done.detail}{notice}"
        ),
        "left alone": f"not ended: {done.detail}",
        "still running": (
            f"its tmux pane was closed, but {done.detail}; end them yourself{notice}"
            if done.closed
            else f"{done.detail}; run this again or close it yourself{notice}"
        ),
        "not observed": (
            f"its tmux pane was closed, but {unlisted}{notice}"
            if done.closed
            else f"{done.detail}, and {unlisted}{notice}"
        ),
    }
    return f"{label(item)}: {said[done.outcome]}"


def announced(path: Path, current: Run, staying: int) -> list[str]:
    heading = (
        f"Asked sessions that still run: {staying}. Before any is ended: work in the fleet's "
        f"worktrees that is on no remote right now (also in {path}):"
    )
    held = [f"  {held}" for held in current.unsaved] or ["  none found"]
    unread = ["Could not be read, so work there is unknown:", *(f"  {u}" for u in current.unread)]
    return [heading, *held, *(unread if current.unread else [])]


def with_entry(current: Run, added: Entry) -> Run:
    return replace(current, entries=(*current.entries, added))


def kept(path: Path, record: Record, current: Run, added: Entry | None = None) -> None:
    last = current if added is None else with_entry(current, added)
    save(path, replace(record, runs=(*record.runs, last)))


def begun(forcing: Forcing, cycle_id: str) -> Record:
    path, manner = forcing.path, forcing.manner
    found = load(path)
    if found is None or found.id == cycle_id:
        return found or Record(cycle_id)
    path.replace(path.with_name(manner.previous))
    forcing.console.say(
        f"The record of forced ends of {manner.word} {found.id[:8]} is now {manner.previous}."
    )
    return Record(cycle_id)


def rung_of(shown_for: int | None) -> Literal["confirmed", "unseen"]:
    return "confirmed" if shown_for is not None and shown_for >= FORCE_AFTER else "unseen"


def forced_event(
    cycle_id: str, current: Run, done: Entry, manner: Manner = SHUTDOWN
) -> dict[str, object]:
    return {
        "event": CYCLE_FORCED,
        "cycle": cycle_id,
        "agent": done.agent,
        "session": done.session_id,
        "harness": done.harness,
        "rung": rung_of(done.shown_for),
        "shown_for": done.shown_for,
        "began": done.at,
        "status": done.outcome,
        "closed": done.closed,
        "unsaved": list(current.unsaved),
        "unread_places": len(current.unread),
        **({} if manner == SHUTDOWN else {"during": manner.word}),
    }


def noted(edges: Edges, event: Mapping[str, object]) -> str | None:
    try:
        edges.note(event)
    except STORE_ERRORS as exc:
        return plain(exc)
    return None


def force_all(
    cycle_id: str, staying: Sequence[Staying], unanswered: str | None, forcing: Forcing
) -> frozenset[str]:
    edges, console, path = forcing.edges, forcing.console, forcing.path
    try:
        held, unread = edges.unsaved()
        record = begun(forcing, cycle_id)
        current = Run(int(console.now()), forcing.unseen, tuple(held), tuple(unread))
        kept(path, record, current)
    except LOOK_ERRORS as exc:
        why = printable(exc).rstrip(".")
        console.say(f"Nobody is ended by force: {why}. Run this again once that is repaired.")
        return frozenset()
    for said in announced(path, current, len(staying)):
        console.say(said)
    for one in staying:
        try:
            done = forced(one, unanswered, forcing, partial(kept, path, record, current))
            current = with_entry(current, done)
            console.say(result_line(one.item, done))
        except KeyboardInterrupt:
            console.say(
                f"Interrupted while {label(one.item)} was being checked or ended; an entry "
                f"`ending` for it in {path} means its pane may have been closed. Run this "
                "again: it looks at its processes."
            )
            raise
        try:
            kept(path, record, current)
        except (OSError, ValueError) as exc:
            console.say(f"{label(one.item)}: this outcome could not be recorded ({plain(exc)})")
        if done.outcome in ATTEMPTED:
            unwritten = noted(edges, forced_event(cycle_id, current, done, forcing.manner))
            if unwritten is not None:
                console.say(
                    f"{label(one.item)}: this forced end could not be written to the run history "
                    f"({unwritten}), so no alert will report it; it is in {path}"
                )
    ended = sum(done.outcome == "ended" and done.closed for done in current.entries)
    unended = sum(done.outcome not in ENDED for done in current.entries)
    console.say(
        f"Ended by force: {ended}. Not confirmed ended: {unended}. "
        f"The record of forced ends is {path}."
    )
    return frozenset(done.session_id for done in current.entries if done.outcome in ENDED)
