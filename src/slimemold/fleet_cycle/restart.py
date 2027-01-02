import argparse
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from functools import partial
from itertools import batched
from typing import Literal

from slimemold.adapters.codex.codex_exit import UncertainGeneration
from slimemold.config.service_policy import StartDecision
from slimemold.fleet_cycle import cycle_force, restart_record
from slimemold.fleet_cycle.cycle_force import FORCE_AFTER, Forcing, Manner
from slimemold.fleet_cycle.cycle_record import Asked, plain
from slimemold.fleet_cycle.cycle_shutdown import LOOK_ERRORS, Console, Look, Staying, listed, seen
from slimemold.fleet_cycle.restart_health import due_time
from slimemold.fleet_cycle.restart_record import Round, slot_at
from slimemold.runtime.events import Sink, stamp
from slimemold.runtime.layout import HARNESS_PROVIDERS, Agent
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON, DeferredStart, ServiceError, Services
from slimemold.scheduler.journal import STAMP, BusyError, Intent, Journal, issued, tick_lock
from slimemold.scheduler.schedule import WINDOW, Job, Slot, recovery_deadline
from slimemold.scheduler.tick import (
    EXIT_WAIT,
    JOB_ERRORS,
    NOT_CONFIRMED,
    Dispatch,
    Log,
    Outcome,
    TickExpired,
    Wait,
    Work,
    due_restarts,
    in_window,
    not_gone,
    watchdog,
)

SCHEMA = 1
AT_ONCE = 3
GROUP_LIMIT = 25 * 60
LOCK_WAIT = 10 * 60
LOCK_POLL = 5
SETTLED_WITHIN = 60
START_TRIES = 3
START_WITHIN = 150
RETRY = 10
LOOKS = 3
LOOK_WITHIN = 10
EXIT_UNFINISHED = 3
FORCED = Manner("restart", "restart.forced.json", "restart.forced.previous.json")
Result = Literal[
    "restarted",
    "started",
    "already restarted",
    "not running",
    "left out",
    "not restarted",
    "not back",
    "not reached",
]
FRESH = ("restarted", "started", "already restarted")
OPEN = ("not restarted", "not back", "not reached")
NOT_ALLOWED = (
    "is not among the allowed clock_recipients, so the clock may neither message nor start it"
)


@dataclass(frozen=True)
class Asking(Services):
    elapsed: Callable[[], float] = time.monotonic
    rings: dict[str, str] = field(default_factory=dict)
    shown: dict[str, float] = field(default_factory=dict)

    def notify(self, old: str, key: str, message: str) -> str | None:
        ring = super().notify(old, key, message)
        if ring is not None:
            self.rings[old] = ring
        return ring

    def listed(self, timeout: float) -> frozenset[str]:
        found = super().listed(timeout)
        waiting = {ring: sid for sid, ring in self.rings.items() if sid in found - set(self.shown)}
        try:
            confirmed = self.confirmed_rings(waiting)
        except (ServiceError, ValueError, OSError):
            return found
        self.shown.update({waiting[ring]: self.elapsed() for ring in confirmed})
        return found


@dataclass(frozen=True)
class Done:
    agent: str
    result: Result
    detail: str | None = None
    earlier_session: str | None = None
    session: str | None = None
    forced: bool = False


def identity(item: Asked) -> tuple[str, str, int | None, str | None]:
    return item.session_id, item.harness, item.pid, item.process_started_at


@dataclass(frozen=True)
class Looked:
    chosen: Mapping[str, Asked]
    judge: Callable[[Asked, bool], tuple[Result, str] | None]

    def saw(self, item: Asked | None) -> bool:
        chosen = None if item is None else self.chosen.get(item.agent)
        return chosen is not None and item is not None and identity(chosen) == identity(item)


@dataclass(frozen=True)
class Scope:
    groups: tuple[tuple[str, ...], ...]
    settled: tuple[Done, ...]
    everyone: bool
    earlier: Round | None = None
    waking: frozenset[str] = frozenset()
    looked: Looked | None = None

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(name for group in self.groups for name in group)


@dataclass(frozen=True)
class Known:
    agents: Sequence[Agent]
    allowed: frozenset[str]
    running: frozenset[str]
    holds: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Desk:
    dispatch: Dispatch
    services: Asking
    jobs: Callable[[], Sequence[Job]]
    console: Console
    look: Look
    forcing: Forcing
    ends: bool
    barred: Callable[[], str | None]
    clock_work: Callable[[Sequence[Job], Sequence[Slot]], None]
    sink: Sink
    localtime: Callable[[float], datetime] = datetime.fromtimestamp

    @property
    def journal(self) -> Journal:
        return self.dispatch.journal


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    parser = commands.add_parser(
        "restart",
        help="restart one permanent agent, or all of them, now",
        description="Ask an agent's session to save and exit, and start the agent again once it "
        "has. Without --apply nothing is done. With --apply, you run it at a terminal, or an "
        "agent listed in /etc/slimemold/restart.toml may run it for one other agent. A session "
        f"that still runs after {EXIT_WAIT} seconds is left alone; with --force or --force-unseen "
        "it is ended by closing its tmux pane, which cannot be undone.",
        allow_abbrev=False,
    )
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("agent", nargs="?", metavar="NAME", help="the agent to restart")
    scope.add_argument(
        "--all", action="store_true", help="restart every running agent, a few at a time"
    )
    parser.add_argument("--apply", action="store_true", help="do it; default is a preview")
    ending = parser.add_mutually_exclusive_group()
    ending.add_argument(
        "--force",
        action="store_true",
        help=f"after {EXIT_WAIT} seconds, close the tmux pane of a session that still runs and "
        f"has had its notice for at least {FORCE_AFTER} seconds; cannot be undone",
    )
    ending.add_argument(
        "--force-unseen",
        action="store_true",
        help="as --force, but also when the notice was never found in its transcript",
    )
    parser.add_argument(
        "--json", action="store_true", help="print one JSON document; progress goes to stderr"
    )


def barred(pause: StartDecision) -> str | None:
    if pause.decision == "allowed":
        return None
    if pause.decision == "unavailable":
        return f"the pause could not be checked ({plain(pause.reason)})"
    return f"starts are paused ({plain(pause.reason)})"


def at_once(count: int) -> int:
    return max(1, min(AT_ONCE, count // 2))


def spread(agents: Sequence[Agent]) -> list[str]:
    groups: dict[str, list[str]] = {}
    for agent in agents:
        groups.setdefault(agent.group or "", []).append(agent.name)
    placed = [
        ((position + 0.5) / len(names), group, name)
        for group, names in groups.items()
        for position, name in enumerate(sorted(names))
    ]
    return [name for _, _, name in sorted(placed)]


def running(items: Iterable[Asked], table: Mapping[int, Process]) -> frozenset[str]:
    return frozenset(item.agent for item in items if seen(item, table) != "ended")


def known_now(agents: Sequence[Agent], allowed: frozenset[str], look: Look) -> Known:
    bindings, table = look()
    return Known(agents, allowed, running(listed(bindings)[0], table))


def scope_of_one(agent: str, earlier: Round | None, hold: str | None = None) -> Scope:
    if hold is not None:
        return Scope((), (Done(agent, "not restarted", hold),), False, earlier)
    return Scope(((agent,),), (), False, earlier, frozenset({agent}))


def left_down(agent: str, earlier: Round | None, journal: Journal) -> bool:
    return (
        earlier is not None
        and bool(restart_record.unanswered(earlier, agent, journal))
        and not started_after(agent, max(earlier.begun[agent]), journal)
    )


def grouped(agents: Sequence[Agent]) -> tuple[tuple[str, ...], ...]:
    order = spread(agents)
    return tuple(batched(order, at_once(len(order)), strict=False))


def scope_of_all(
    known: Known, earlier: Round | None, journal: Journal, *, continuing: bool
) -> Scope:
    begun = {} if earlier is None else earlier.begun
    done = {
        agent for agent in begun if earlier and restart_record.restarted(earlier, agent, journal)
    }
    fresh = done if continuing else frozenset()
    settled = []
    chosen = []
    for agent in known.agents:
        if agent.name not in known.allowed:
            settled.append(Done(agent.name, "left out", f"it {NOT_ALLOWED}"))
        elif agent.name in known.holds:
            settled.append(Done(agent.name, "left out", known.holds[agent.name]))
        elif agent.name in fresh:
            settled.append(Done(agent.name, "already restarted", "earlier in this restart"))
        elif agent.name in known.running or left_down(agent.name, earlier, journal):
            chosen.append(agent)
        else:
            settled.append(Done(agent.name, "not running", "left alone; name it to start it"))
    waking = frozenset(agent.name for agent in chosen if agent.name not in known.running)
    return Scope(grouped(chosen), tuple(settled), True, earlier if continuing else None, waking)


def free_slot(
    agent: str,
    jobs: Sequence[Job],
    journal: Journal,
    now: float,
    localtime: Callable[[float], datetime],
) -> Slot | None:
    mine = [job for job in jobs if job.agent == agent]
    first = int(now // 60)
    for minute in range(first, first + WINDOW + 1):
        slot = slot_at(agent, minute, localtime)
        taken = (
            journal.fired(slot)
            or journal.file("pending", slot).exists()
            or journal.file("skipped", slot).exists()
        )
        if not taken and not any(job.cron.matches(slot.local) for job in mine):
            return slot
    return None


def fired_names(journal: Journal) -> frozenset[str]:
    try:
        return frozenset(path.name for path in (journal.root / "fired").iterdir())
    except FileNotFoundError:
        return frozenset()


def started_after(agent: str, minute: int, journal: Journal) -> bool:
    since = journal.file("fired", slot_at(agent, minute)).name
    return any(agent_of(name) == agent and name > since for name in fired_names(journal))


def agent_of(name: str) -> str | None:
    agent, _, minute = name.rpartition("__")
    return agent if STAMP.fullmatch(minute) else None


def open_restarts(
    agent: str, journal: Journal, now: float, localtime: Callable[[float], datetime]
) -> list[tuple[Slot, Intent]]:
    minutes = set()
    pending = journal.root / "pending"
    for path in pending.iterdir() if pending.is_dir() else ():
        if agent_of(path.name) != agent:
            continue
        try:
            minutes.add(due_time(path.name.rpartition("__")[2].removesuffix(".json")) // 60)
        except ValueError:
            continue
    recorded = [slot_at(agent, minute, localtime) for minute in sorted(minutes)]
    return [
        (slot, intent)
        for slot in recorded
        if now < recovery_deadline(slot.minute)
        and not journal.fired(slot)
        and (intent := journal.pending(slot)) is not None
        and intent.action == "restart"
    ]


class Paused(Exception):
    pass


@contextmanager
def clock_held(
    journal: Journal, console: Console, barred: Callable[[], str | None]
) -> Iterator[None]:
    until = console.elapsed() + LOCK_WAIT
    said = False
    with ExitStack() as held:
        while True:
            try:
                held.enter_context(tick_lock(journal.root))
                break
            except BusyError:
                if console.elapsed() >= until:
                    raise
            if not said:
                console.say(f"The clock is at work; waiting up to {LOCK_WAIT} seconds for it.")
                said = True
            console.sleep(LOCK_POLL)
            if reason := barred():
                raise Paused(reason)
        yield


def words(done: Done) -> str:
    detail = f": {done.detail}" if done.detail else ""
    forced = ", its old session was ended by force" if done.forced else ""
    session = f" (session {done.session[:8]})" if done.session else ""
    return f"{done.agent}: {done.result}{session}{forced}{detail}"


class Group:
    def __init__(
        self, desk: Desk, current: Round, fired_before: frozenset[str], *, scope: Scope
    ) -> None:
        self.desk = desk
        self.current = current
        self.fired_before = fired_before
        self.waking = scope.waking
        self.looked = scope.looked
        self.jobs = desk.jobs()
        self.log = Log(desk.sink, desk.console.now)
        self.dispatch = replace(desk.dispatch, observe=self.log.phase)
        self.done: dict[str, Done] = {}
        self.old: dict[str, str] = {}
        self.items: dict[str, Asked] = {}
        self.up: frozenset[str] = frozenset()
        self.forced: set[str] = set()
        self.paused: str | None = None

    def finish(
        self, agent: str, result: Result, detail: str | None, sid: str | None = None
    ) -> None:
        done = Done(
            agent,
            result,
            None if detail is None else plain(detail),
            self.old.get(agent),
            sid,
            agent in self.forced,
        )
        self.done[agent] = done
        self.desk.console.say(words(done))
        record_result(self.desk, self.current.id, done)

    def ask(self, names: Sequence[str], mark: Callable[[Slot], None] | None = None) -> list[Work]:
        try:
            bindings, table = self.desk.look()
            self.items = {item.agent: item for item in listed(bindings)[0]}
            self.up = running(self.items.values(), table)
        except LOOK_ERRORS as exc:
            for agent in names:
                self.finish(agent, "not restarted", f"the bindings could not be read: {exc}")
            return []
        return [begun for agent in names if (begun := self.begin(agent, mark)) is not None]

    def run(self, names: Sequence[str]) -> None:
        work = self.ask(names)
        staying: list[Work] = []
        for left in self.exits(work, staying):
            self.settle(left)
        if self.paused or not self.desk.ends:
            self.leave_all(staying)
            return
        spared = [work for work in staying if self.spared(work)]
        self.leave_all(spared)
        staying = [work for work in staying if work not in spared]
        still: list[Work] = []
        for left in self.exits(self.with_their_minute(staying), still):
            self.settle(left)
        if self.paused:
            self.leave_all(still)
        elif still:
            self.end(still)

    def leave_all(self, staying: Sequence[Work]) -> None:
        gone = self.gone_since(staying)
        for work in staying:
            (self.settle if work in gone else self.leave)(work)

    def nap(self, seconds: float) -> None:
        self.dispatch.wait.sleep(seconds)
        if reason := self.desk.barred():
            raise Paused(reason)

    def gone_since(self, staying: Sequence[Work]) -> list[Work]:
        if not staying:
            return []
        try:
            listed_now = self.dispatch.backend.listed(LOOK_WITHIN)
        except JOB_ERRORS:
            return []
        return [work for work in staying if work.intent.old not in listed_now]

    def with_their_minute(self, staying: Sequence[Work]) -> list[Work]:
        now = self.dispatch.wait.clock()
        shown = self.desk.services.shown
        return [
            replace(work, deadline=max(now, shown.get(work.intent.old or "", 0) + FORCE_AFTER))
            for work in staying
        ]

    def clock_was_quicker(self, agent: str) -> bool:
        return any(
            agent_of(name) == agent for name in fired_names(self.desk.journal) - self.fired_before
        )

    def overtaken(self, agent: str) -> tuple[Result, str] | None:
        if self.clock_was_quicker(agent):
            return "already restarted", "the clock did it since this command began"
        if self.looked is None or agent not in self.up:
            return None
        item = self.items[agent]
        return self.looked.judge(item, self.looked.saw(item))

    def spared(self, work: Work) -> str | None:
        item = self.items.get(work.slot.job.agent)
        if self.looked is None:
            return None
        if item is None or item.session_id != work.intent.old or not self.looked.saw(item):
            return "it came up after this command had looked"
        if item.harness not in HARNESS_PROVIDERS:
            return f"{item.harness} serves several providers, so which one it uses is not certain"
        if self.looked.judge(item, True) is not None:
            return "the time of its provider is over"
        return None

    def begin(self, agent: str, mark: Callable[[Slot], None] | None = None) -> Work | None:
        desk, console = self.desk, self.desk.console
        if quicker := self.overtaken(agent):
            self.finish(agent, *quicker)
            return None
        ended = agent not in self.up | self.waking
        if ended and not restart_record.unanswered(self.current, agent, desk.journal):
            self.finish(agent, "not running", "it ended before its turn; name it to start it")
            return None
        joined = self.joined(agent)
        slot = joined or free_slot(agent, self.jobs, desk.journal, console.now(), desk.localtime)
        if slot is None:
            self.finish(agent, "not restarted", "it was restarted just now; try again in a while")
            return None
        self.current = restart_record.with_begun(self.current, slot, desk.journal, console.now())
        try:
            restart_record.save(desk.journal.root, self.current)
            if mark is not None:
                mark(slot)
                found = self.notified(slot)
            else:
                found = self.settled_notice(slot)
        except (UncertainGeneration, *JOB_ERRORS) as exc:
            self.log.slot(slot, Outcome("error", str(exc)))
            self.finish(agent, "not restarted", f"it was not asked: {exc}")
            return None
        if isinstance(found, Outcome):
            self.log.slot(slot, found)
            self.finish(agent, "not restarted", found.reason)
            return None
        if found.intent.old is None:
            console.say(f"{agent}: not running; starting it")
        else:
            self.old[agent] = found.intent.old
            said = "asked to save and exit" if joined is None else f"already asked by {joined.key}"
            console.say(f"{agent} ({found.intent.old[:8]}): {said}")
        return found

    def joined(self, agent: str) -> Slot | None:
        desk, now = self.desk, self.desk.console.now()
        item = self.items.get(agent)
        try:
            found = open_restarts(agent, desk.journal, now, desk.localtime)
        except JOB_ERRORS:
            return None
        for slot, intent in found:
            if (
                item is not None
                and intent.old == item.session_id
                and issued(intent)
                and in_window(slot, now)
                and slot.expires - now >= EXIT_WAIT
            ):
                return slot
        return None

    def settled_notice(self, slot: Slot) -> Work | Outcome:
        found = self.notified(slot)
        for _ in range(LOOKS - 1):
            if isinstance(found, Work):
                break
            self.desk.console.sleep(RETRY)
            found = self.notified(slot)
        return found

    def notified(self, slot: Slot) -> Work | Outcome:
        now = self.desk.console.now
        try:
            return self.dispatch.begin(slot, now)
        except ServiceError:
            pass
        try:
            return self.dispatch.begin(slot, now)
        except ServiceError as exc:
            intent = self.desk.journal.pending(slot)
            if intent is None or not issued(intent):
                raise
            said = f"its notice is stored, but may not have reached it: {plain(exc)}"
            self.desk.console.say(f"{slot.job.agent}: {said}")
            return Work(slot, intent, self.dispatch.wait.clock() + EXIT_WAIT)

    def exits(self, work: Sequence[Work], staying: list[Work]) -> Iterator[Work]:
        pending = list(work)
        while pending:
            by_key = {one.slot.key: one for one in pending}
            broken: list[tuple[Work, str]] = []

            def report(
                slot: Slot,
                outcome: Outcome,
                by_key: Mapping[str, Work] = by_key,
                broken: list[tuple[Work, str]] = broken,
            ) -> None:
                if outcome.status == "awaiting_exit":
                    staying.append(by_key[slot.key])
                else:
                    broken.append((by_key[slot.key], outcome.reason or outcome.status))

            waiting = replace(self.dispatch, wait=Wait(self.dispatch.wait.clock, self.nap))
            left = dict(by_key)
            try:
                for one in waiting.wait_for_exits(pending, report, self.desk.console.now):
                    del left[one.slot.key]
                    yield one
            except Paused as exc:
                self.paused = str(exc)
                staying.extend(one for one in left.values() if one not in staying)
                return
            pending = []
            for one, reason in broken:
                if one.deadline is None or self.dispatch.wait.clock() >= one.deadline:
                    self.log.slot(one.slot, Outcome("error", reason))
                    self.finish(
                        one.slot.job.agent,
                        "not restarted",
                        f"whether its session ended could not be read: {reason}",
                    )
                else:
                    pending.append(one)
            if pending:
                self.dispatch.wait.sleep(RETRY)

    def settle(self, work: Work) -> None:
        agent, console = work.slot.job.agent, self.desk.console
        if self.same_process(work):
            for slot in restart_record.slots_of(self.current, agent):
                self.desk.journal.withdraw(slot)
            self.current = restart_record.without(self.current, agent)
            restart_record.save(self.desk.journal.root, self.current)
            detail = "its session changed inside the same process; run this again"
            self.finish(agent, "not restarted", detail)
            return
        until = console.elapsed() + START_WITHIN
        failures = 0
        while True:
            if reason := self.desk.barred():
                outcome = Outcome("deferred", reason)
                break
            try:
                if reason := self.dispatch.backend.provider_hold(agent):
                    outcome = Outcome("deferred", reason)
                    break
                outcome = self.dispatch.reconcile(work, console.now)
            except DeferredStart as exc:
                outcome = Outcome("deferred", str(exc))
            except JOB_ERRORS as exc:
                outcome = Outcome("error", str(exc))
            if outcome.status == "fired" or self.found_running(work):
                break
            failures += outcome.status == "error" or outcome.reason == NOT_CONFIRMED
            if failures >= START_TRIES or console.elapsed() >= until:
                break
            console.sleep(RETRY)
            work = replace(work, intent=self.desk.journal.pending(work.slot) or work.intent)
        self.log.slot(work.slot, outcome)
        if outcome.status == "fired" and outcome.session_id is not None:
            self.satisfy(work.slot, outcome.session_id)
            result: Result = "started" if work.intent.old is None else "restarted"
            self.finish(agent, result, None, outcome.session_id)
        elif agent not in self.done:
            self.finish(agent, "not back", outcome.reason)

    def same_process(self, work: Work) -> bool:
        asked = self.items.get(work.slot.job.agent)
        if work.intent.old is None or asked is None or asked.pid is None:
            return False
        try:
            bindings, table = self.desk.look()
        except LOOK_ERRORS:
            return False
        now = next((i for i in listed(bindings)[0] if i.agent == asked.agent), None)
        return (
            now is not None
            and now.session_id != work.intent.old
            and (now.pid, now.process_started_at) == (asked.pid, asked.process_started_at)
            and seen(now, table) == "running"
        )

    def found_running(self, work: Work) -> bool:
        agent = work.slot.job.agent
        if work.intent.old is not None:
            return False
        try:
            live = self.dispatch.backend.inspect(agent).live
        except JOB_ERRORS:
            return False
        if live is None:
            return False
        self.desk.journal.finish(work.slot, live)
        self.finish(agent, "started", "something else started it at the same moment", live)
        return True

    def satisfy(self, slot: Slot, sid: str) -> None:
        desk = self.desk
        agent, now = slot.job.agent, desk.console.now()
        backend = self.dispatch.backend
        try:
            view = backend.inspect(agent)
            due = [
                other
                for other in due_restarts(agent, self.jobs, desk.journal, now, desk.localtime)
                if desk.journal.pending(other) is None
            ]
            begun = [
                other
                for other, intent in open_restarts(agent, desk.journal, now, desk.localtime)
                if not not_gone(intent, backend, view)
            ]
            others = {other.key: other for other in (*due, *begun) if other.key != slot.key}
            for other in others.values():
                desk.journal.finish(other, sid)
                self.log.slot(other, Outcome("fired", f"done by {slot.key}", sid))
        except JOB_ERRORS as exc:
            desk.console.say(
                f"{slot.job.agent}: a scheduled restart due now may still run: {plain(exc)}"
            )

    def leave(self, work: Work) -> None:
        agent = work.slot.job.agent
        if self.paused:
            self.log.slot(work.slot, Outcome("deferred", self.paused))
            detail = f"{self.paused}; it was asked and still runs, so it was left alone"
            self.finish(agent, "not restarted", detail)
            return
        self.still_runs(work)
        why = self.spared(work) if self.desk.ends else None
        left = "so it was left alone" if why is None else f"and was left alone, since {why}"
        self.finish(
            agent,
            "not restarted",
            f"it was asked and still runs after {EXIT_WAIT} seconds, {left}; to end "
            f"it, which cannot be undone, run: slimemold restart {agent} --apply --force",
        )

    def still_runs(self, work: Work) -> None:
        reason = f"still runs after {EXIT_WAIT} seconds"
        self.log.slot(work.slot, Outcome("awaiting_exit", reason))

    def held(self, agent: str) -> str | None:
        try:
            return self.dispatch.backend.provider_hold(agent)
        except JOB_ERRORS as exc:
            return str(exc)

    def end(self, staying: Sequence[Work]) -> None:
        desk = self.desk
        ending: list[tuple[Work, Staying]] = []
        for work in staying:
            agent, old = work.slot.job.agent, work.intent.old
            self.still_runs(work)
            if hold := self.held(agent):
                self.finish(agent, "not restarted", f"it still runs and was left alone: {hold}")
                continue
            item = self.items.get(agent)
            if old is None or item is None or item.session_id != old:
                self.finish(
                    agent,
                    "not restarted",
                    "it still runs, and Bellhop's store does not name its session; close it "
                    "yourself",
                )
            else:
                shown = desk.services.shown.get(old)
                ending.append((work, Staying(item, shown, partial(self.spared, work))))
        if not ending:
            return
        ended = cycle_force.force_all(
            self.current.id, [one for _, one in ending], None, desk.forcing
        )
        entries = self.entries()
        closed: list[Work] = []
        for work, one in ending:
            entry = entries.get(one.item.session_id)
            if one.item.session_id in ended or (entry is not None and entry.closed):
                if entry is None or entry.outcome != "ended by itself":
                    self.forced.add(one.item.agent)
                deadline = self.dispatch.wait.clock() + SETTLED_WITHIN
                closed.append(replace(work, deadline=deadline))
            else:
                why = entry.detail if entry is not None and entry.detail else "see the lines above"
                self.finish(one.item.agent, "not restarted", f"it still runs: {why}")
        listed_still: list[Work] = []
        for left in self.exits(closed, listed_still):
            self.settle(left)
        for work in listed_still:
            lists = f"Bellhop still lists its old session {SETTLED_WITHIN} seconds after its end"
            detail = f"{self.paused}; its old session was ended" if self.paused else lists
            self.finish(work.slot.job.agent, "not back", detail)

    def entries(self) -> dict[str, cycle_force.Entry]:
        try:
            record = cycle_force.load(self.desk.forcing.path)
        except ValueError:
            return {}
        if record is None or record.id != self.current.id or not record.runs:
            return {}
        return {entry.session_id: entry for entry in record.runs[-1].entries}


def record_result(desk: Desk, restart_id: str, done: Done) -> None:
    event: JSON = {
        "event": "restart-result",
        "restart": restart_id,
        "target": done.agent,
        "status": done.result.replace(" ", "-"),
        "forced": done.forced,
        **({} if done.detail is None else {"reason": done.detail}),
        **({} if done.session is None else {"session_id": done.session}),
        **({} if done.earlier_session is None else {"earlier_session": done.earlier_session}),
    }
    desk.sink.write(stamp(event, desk.console.now()))


def say_earlier_ends(desk: Desk, restart_id: str) -> None:
    try:
        said, problem = cycle_force.surviving(restart_id, desk.forcing)
    except LOOK_ERRORS as exc:
        said, problem = {}, f"could not be checked: {plain(exc)}"
    for text in said.values():
        desk.console.say(text)
    if problem is not None:
        desk.console.say(f"Earlier forced ends {problem}")


def carry_out(desk: Desk, scope: Scope, current: Round) -> tuple[Done, ...]:
    fired_before = fired_names(desk.journal)
    results = {done.agent: done for done in scope.settled}
    for done in scope.settled:
        desk.console.say(words(done))
        record_result(desk, current.id, done)
    if scope.earlier is not None and scope.earlier.id == current.id:
        say_earlier_ends(desk, current.id)
    stop: str | None = None
    for number, names in enumerate(scope.groups):
        stop = stop or desk.barred()
        if stop is None and number:
            desk.clock_work(desk.jobs(), exited_since(desk, current))
            results.update(taken_over(desk, current, results))
            stop = desk.barred()
        group = Group(desk, current, fired_before, scope=scope)
        if stop is not None:
            not_reached(group, names, stop)
            results.update(group.done)
            continue
        stop = attempted(group, names)
        current = group.current
        results.update(group.done)
    if finished(desk, current, tuple(results.values()), everyone=scope.everyone):
        (desk.journal.root / restart_record.NAME).unlink(missing_ok=True)
    return tuple(results.values())


def ask_once(
    desk: Desk, scope: Scope, current: Round, mark: Callable[[Slot], None]
) -> tuple[Done, ...]:
    group = Group(desk, current, fired_names(desk.journal), scope=scope)
    for done in scope.settled:
        record_result(desk, current.id, done)
    try:
        with tick_lock(desk.journal.root):
            if stop := desk.barred():
                not_reached(group, scope.names, stop)
            else:
                for work in group.ask(scope.names, mark):
                    check_once(group, work)
    finally:
        group.log.publish()
    return (*scope.settled, *group.done.values())


def check_once(group: Group, work: Work) -> None:
    try:
        result = group.dispatch.reconcile(work, group.desk.console.now)
    except DeferredStart as exc:
        result = Outcome("deferred", str(exc))
    except JOB_ERRORS as exc:
        result = Outcome("error", str(exc))
    group.log.slot(work.slot, result)
    if result.session_id is not None:
        group.satisfy(work.slot, result.session_id)
        status: Result = "started" if work.intent.old is None else "restarted"
        group.finish(work.slot.job.agent, status, None, result.session_id)
    elif result.status != "awaiting_exit":
        group.finish(work.slot.job.agent, "not back", result.reason)


def exited_since(desk: Desk, current: Round) -> list[Slot]:
    slots = restart_record.unfinished(current, desk.journal, desk.console.now())
    if not slots:
        return []
    try:
        listed_now = desk.services.listed(LOOK_WITHIN)
        old = {slot: desk.journal.pending(slot) for slot in slots}
    except JOB_ERRORS:
        return []
    return [slot for slot, intent in old.items() if intent and intent.old not in listed_now]


def taken_over(desk: Desk, current: Round, results: Mapping[str, Done]) -> dict[str, Done]:
    found = {}
    for agent, done in results.items():
        if done.result == "not restarted" and restart_record.restarted(
            current, agent, desk.journal
        ):
            detail = "it exited after it was left alone, and the clock started it"
            found[agent] = replace(done, result="already restarted", detail=detail)
            desk.console.say(words(found[agent]))
            record_result(desk, current.id, found[agent])
    return found


def not_reached(group: Group, names: Sequence[str], stop: str) -> str:
    for agent in names:
        group.finish(agent, "not reached", stop)
    return stop


def attempted(group: Group, names: Sequence[str]) -> str | None:
    desk = group.desk
    try:
        with (
            clock_held(desk.journal, desk.console, desk.barred),
            watchdog(GROUP_LIMIT, f"it took longer than {GROUP_LIMIT // 60} minutes"),
        ):
            if stop := desk.barred():
                return not_reached(group, names, stop)
            group.run(names)
    except Paused as exc:
        return not_reached(group, names, str(exc))
    except BusyError:
        return not_reached(group, names, f"the clock was still at work after {LOCK_WAIT} seconds")
    except TickExpired as exc:
        for agent in names:
            if agent not in group.done:
                group.finish(agent, "not back", str(exc))
    finally:
        group.log.publish()
    down = [agent for agent, done in group.done.items() if done.result == "not back"]
    return f"{', '.join(down)} did not come back" if down else None


def finished(desk: Desk, current: Round, results: Sequence[Done], *, everyone: bool) -> bool:
    return (
        (everyone or not current.everyone)
        and not any(done.result in OPEN for done in results)
        and all(restart_record.restarted(current, agent, desk.journal) for agent in current.begun)
    )


def exit_code(results: Sequence[Done]) -> int:
    return EXIT_UNFINISHED if any(done.result in OPEN for done in results) else 0


def verdict(results: Sequence[Done]) -> str:
    fresh = sum(done.result in FRESH for done in results)
    open_ = [f"{done.agent} ({done.result})" for done in results if done.result in OPEN]
    head = f"{fresh} of {fresh + len(open_)} agents have a fresh session."
    if not open_:
        return head
    return f"{head} Not finished: {', '.join(open_)}. Run it again to continue."


def document(
    scope: Scope, results: Sequence[Done], *, restart_id: str | None, held: str | None
) -> JSON:
    apply = restart_id is not None
    return {
        "schema_version": SCHEMA,
        "apply": apply,
        "restart": restart_id,
        "held": held,
        "all": scope.everyone,
        "groups": [list(group) for group in scope.groups],
        "agents": [asdict(done) for done in results],
        "finished": not any(done.result in OPEN for done in results) if apply else None,
    }


def preview(scope: Scope, known: Known, held: str | None) -> list[str]:
    size = max((len(group) for group in scope.groups), default=0)
    lines = [
        f"{number}. {', '.join(name if name in known.running else f'{name} (not running: start)' for name in group)}"
        for number, group in enumerate(scope.groups, start=1)
    ]
    continuing = scope.everyone and scope.earlier is not None
    return [
        *(["Continues the restart that was begun and not finished."] if continuing else []),
        *(
            [f"Would restart, at most {size} at a time:", *lines]
            if lines
            else ["Nobody to restart."]
        ),
        *(words(done) for done in scope.settled),
        *([f"--apply would be refused now: {held}."] if held else []),
        "This was a preview; nothing was done. Add --apply to do it.",
    ]
