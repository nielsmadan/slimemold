import signal
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

from slimemold.adapters.codex.codex_exit import CodexGeneration, UncertainGeneration
from slimemold.runtime.events import STDOUT, Sink, stamp
from slimemold.runtime.layout import read_source
from slimemold.scheduler.clock_io import (
    DeferredStart,
    DeliveryFailed,
    Snapshot,
    launch_cause,
    launched_for,
)
from slimemold.scheduler.journal import MAX_TICK, BusyError, Intent, Journal, issued, tick_lock
from slimemold.scheduler.schedule import (
    RECOVERY_MINUTES,
    WINDOW,
    Job,
    Slot,
    candidates,
    parse_schedule,
    recovery_deadline,
)

EXIT_WAIT = 270
POLL_CAP = 12
NOT_CONFIRMED = "fresh live session not confirmed"
JOB_ERRORS = (ValueError, KeyError, OSError, RuntimeError)
LocalTime = Callable[[float], datetime]


class Backend(Protocol):
    def check_recipient(self, agent: str) -> None: ...
    def provider_hold(self, agent: str) -> str | None: ...
    def inspect(self, agent: str, prior: Intent | None = None) -> Snapshot: ...
    def generation(self, agent: str, sid: str) -> CodexGeneration: ...
    def gone(self, generation: CodexGeneration) -> bool: ...
    def gone_in_round(self, generations: set[CodexGeneration]) -> set[CodexGeneration]: ...
    def listed(self, timeout: float) -> frozenset[str]: ...
    def post(
        self, slot: Slot, old: str, recovering: bool, before_write: Callable[[], None]
    ) -> str: ...
    def notify(self, old: str, key: str, message: str) -> object: ...
    def launch(self, slot: Slot, intent: Intent) -> None: ...


type PaceReport = Callable[[dict[str, object]], None]


class PaceChecks(Protocol):
    def hold(self, agent: str, now: float, report: PaceReport) -> str | None: ...
    def notices(self, now: float, report: PaceReport, *, apply: bool) -> None: ...


class Teardown(Protocol):
    def gone(self, generation: CodexGeneration) -> bool: ...


def not_gone(prior: Intent, teardown: Teardown, view: Snapshot) -> bool:
    return (
        prior.old in view.seen
        or (prior.generation is not None and not teardown.gone(prior.generation))
        or (view.codex and prior.lacks_generation)
    )


def unfinished_restart(
    journal: Journal, teardown: Teardown, agent: str, view: Snapshot, apart_from: Slot | None = None
) -> bool:
    return any(
        not_gone(prior, teardown, view)
        for prior in journal.pending_restarts(agent, apart_from=apart_from)
    )


class TickExpired(Exception):
    pass


@contextmanager
def watchdog(
    seconds: int = MAX_TICK, message: str = "tick exceeded its 30-minute deadline"
) -> Iterator[None]:
    def expire(*_: object) -> None:
        raise TickExpired(message)

    original = signal.signal(signal.SIGALRM, expire)
    previous = signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(previous)
        signal.signal(signal.SIGALRM, original)


@contextmanager
def guarded_tick(journal: Journal) -> Iterator[None]:
    with watchdog(), tick_lock(journal.root):
        yield


@dataclass(frozen=True)
class Wait:
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


@dataclass(frozen=True)
class Outcome:
    status: Literal["start", "deferred", "awaiting_exit", "fired", "error", "preview", "skipped"]
    reason: str | None = None
    session_id: str | None = None
    silent: bool = False

    def event(self, slot: Slot) -> dict[str, object]:
        data: dict[str, object] = {
            "event": "slot",
            "key": slot.key,
            "action": slot.job.action,
            "status": self.status,
        }
        if self.reason is not None:
            data["reason"] = self.reason
        if self.session_id is not None:
            data["session_id"] = self.session_id
        return data


class _IdleHold(Exception):
    def __init__(self, outcome: Outcome) -> None:
        super().__init__(outcome.reason or outcome.status)
        self.outcome = outcome


def phase_blocker(phase: str | None) -> str | None:
    if phase == "idle":
        return None
    if phase == "working":
        return "session is working"
    if phase == "compacting":
        return "session is compacting"
    if phase in ("permission", "waiting"):
        return "session is waiting for an answer"
    if phase in (None, "unknown"):
        return "session state is unknown"
    return f"session state is unknown ({phase})"


def classify(slot: Slot, intent: Intent, view: Snapshot) -> Outcome:
    if view.blocked:
        return Outcome("deferred", view.blocked)
    if intent.old is not None and (intent.old in view.seen or intent.old == view.live):
        return Outcome(unconfirmed(intent), "old session still listed")
    if view.live is None:
        return Outcome("start")
    if intent.old is None and view.cause != launch_cause(slot, intent):
        return Outcome("deferred", "another session is running")
    return Outcome("fired", session_id=view.live)


def unconfirmed(intent: Intent) -> Literal["awaiting_exit", "deferred"]:
    return "awaiting_exit" if issued(intent) else "deferred"


def recovering(job: Job, journal: Journal, now: float, localtime: LocalTime) -> Slot | None:
    for slot in candidates(
        job, now, localtime, past=WINDOW + RECOVERY_MINUTES, through=-WINDOW - 1
    ):
        if not journal.fired(slot) and issued(journal.pending(slot)):
            return slot
    return None


def choose(
    job: Job, journal: Journal, now: float, localtime: LocalTime, restart: Job | None = None
) -> Slot | None:
    if job.action == "restart" and (pending := recovering(job, journal, now, localtime)):
        return pending
    slot = next(
        (
            s
            for s in candidates(job, now, localtime)
            if not (journal.fired(s) or (job.action == "restart" and journal.skipped(s)))
        ),
        None,
    )
    if (
        slot is not None
        and job.action == "launch"
        and restart is not None
        and (
            any(not journal.skipped(s) for s in candidates(restart, now, localtime))
            or recovering(restart, journal, now, localtime)
        )
    ):
        return None
    return slot


def due_restarts(
    agent: str, jobs: Sequence[Job], journal: Journal, now: float, localtime: LocalTime
) -> list[Slot]:
    return [
        slot
        for job in jobs
        if job.agent == agent and job.action == "restart"
        for slot in candidates(job, now, localtime)
        if not journal.settled(slot)
    ]


def in_window(slot: Slot, now: float) -> bool:
    return (slot.minute - WINDOW) * 60 <= now < slot.expires


@dataclass(frozen=True)
class Work:
    slot: Slot
    intent: Intent
    deadline: float | None = None
    gone_at: float | None = None


Observe = Callable[[Slot, dict[str, object], float | None], None]
Asked = Callable[[float], Sequence[Slot]]
Attached = Callable[[str, str], str | None]


def unobserved(slot: Slot, phase: dict[str, object], at: float | None) -> None:
    return None


def nothing_asked(now: float) -> Sequence[Slot]:
    return ()


def unknown_attached(agent: str, session_id: str) -> str | None:
    return "terminal state unknown"


@dataclass(frozen=True)
class Dispatch:
    journal: Journal
    backend: Backend
    wait: Wait = Wait()
    observe: Observe = unobserved
    asked: Asked = nothing_asked
    pacing: PaceChecks | None = None
    automatic: Mapping[str, int] = field(default_factory=dict)
    attached: Attached = unknown_attached

    def notify(
        self, slot: Slot, intent: Intent, old: str, now: Callable[[], float]
    ) -> Work | Outcome:
        def sending() -> None:
            if not in_window(slot, now()):
                raise TimeoutError("slot expired before save request")
            if slot.job.only_idle and intent.sending:
                # Re-verify before posting a new DM after an ambiguous pre-message crash.
                fresh = self.inspect(slot, intent)
                if held := self.idle_gate(slot, fresh, in_window(slot, now()), now):
                    raise _IdleHold(held)
            self.journal.save(slot, replace(intent, sending=True))

        message = intent.message
        if message is None:
            try:
                message = self.backend.post(slot, old, intent.sending, sending)
            except _IdleHold as exc:
                return exc.outcome
            intent = replace(intent, sending=True, message=message)
            self.journal.save(slot, intent)
            self.observe(slot, {"phase": "notice-stored", "message": message}, None)
        if not in_window(slot, now()):
            return Outcome("deferred", "slot expired before notification")
        if reason := self.backend.provider_hold(slot.job.agent):
            return Outcome("deferred", reason)
        ring = {"message": message, "attempt": intent.notice_attempt}
        try:
            self.backend.notify(old, f"{slot.key}:notice:{intent.notice_attempt}", message)
        except DeliveryFailed:
            self.journal.save(slot, replace(intent, notice_attempt=intent.notice_attempt + 1))
            self.observe(slot, {"phase": "ring-failed", **ring}, None)
            raise
        self.observe(slot, {"phase": "ring-accepted", **ring}, None)
        return Work(slot, intent, self.wait.clock() + EXIT_WAIT)

    def inspect(self, slot: Slot, intent: Intent | None) -> Snapshot:
        agent = slot.job.agent
        view = (
            self.backend.inspect(agent, intent)
            if intent and intent.generation
            else self.backend.inspect(agent)
        )
        if (
            not issued(intent)
            and not view.blocked
            and view.live is None
            and unfinished_restart(self.journal, self.backend, agent, view, apart_from=slot)
        ):
            return replace(view, blocked="previous restart teardown not confirmed")
        return view

    def withheld(self, slot: Slot, *, available: bool) -> str | None:
        if not available:
            return "outside the slot window"
        return self.backend.provider_hold(slot.job.agent)

    def idle_blocker(self, agent: str, view: Snapshot) -> str | None:
        if view.live is None:
            return None
        if reason := phase_blocker(view.phase):
            return reason
        return self.attached(agent, view.live)

    def skip_idle(self, slot: Slot, reason: str) -> Outcome:
        try:
            self.journal.skip(slot, reason)
        except OSError:
            with suppress(OSError):
                self.journal.withdraw_pending(slot)
        return Outcome("skipped", reason)

    def defer_idle(self, slot: Slot, reason: str, now: Callable[[], float]) -> Outcome:
        if not in_window(slot, now()):
            return self.skip_idle(slot, reason)
        with suppress(OSError):
            self.journal.withdraw_pending(slot)
        with suppress(OSError):
            self.journal.defer(slot, reason)
        return Outcome("deferred", reason, silent=True)

    def preview(self, slot: Slot) -> Outcome:
        if not (slot.job.action == "restart" and slot.job.only_idle):
            return Outcome("preview")
        if issued(self.journal.pending(slot)):
            return Outcome("preview", "finish issued restart")
        return Outcome("preview", "restart only if idle; skip if busy or not running")

    def idle_gate(
        self, slot: Slot, view: Snapshot, available: bool, now: Callable[[], float]
    ) -> Outcome | None:
        if view.blocked:
            return self.defer_idle(slot, view.blocked, now)
        if reason := self.withheld(slot, available=available):
            if available:
                return self.defer_idle(slot, reason, now)
            return (
                Outcome("deferred", reason, silent=True)
                if self.journal.deferred(slot)
                else self.skip_idle(slot, reason)
            )
        if view.live is None:
            return self.skip_idle(slot, "not running")
        if reason := self.idle_blocker(slot.job.agent, view):
            return self.defer_idle(slot, reason, now)
        self.journal.withdraw_skip(slot)
        return None

    def ensure_intent(self, slot: Slot, intent: Intent | None, view: Snapshot) -> Intent:
        if intent is None:
            intent = Intent(slot.job.action, view.live, harness=view.harness)
            if view.codex and view.live:
                intent = replace(
                    intent, generation=self.backend.generation(slot.job.agent, view.live)
                )
            if intent.harness is not None:
                self.journal.note_harness(slot, intent)
            self.journal.save(slot, intent)
            return intent
        if (
            intent.old
            and view.codex
            and intent.lacks_generation
            and not launched_for(slot, view.cause)
        ):
            if intent.old != view.live:
                raise UncertainGeneration("cannot establish previous Codex launch generation")
            intent = replace(intent, generation=self.backend.generation(slot.job.agent, intent.old))
            self.journal.save(slot, intent)
        return intent

    def begin(self, slot: Slot, now: Callable[[], float]) -> Work | Outcome:
        intent = self.journal.pending(slot)
        if intent and intent.action != slot.job.action:
            raise ValueError("schedule action changed during a pending slot")
        view = self.inspect(slot, intent)
        available = in_window(slot, now())
        if (
            slot.job.action == "restart"
            and slot.job.only_idle
            and not issued(intent)
            and not (intent is not None and intent.sending)
        ):
            if held := self.idle_gate(slot, view, available, now):
                return held
        else:
            reason = view.blocked or (
                None if issued(intent) else self.withheld(slot, available=available)
            )
            if reason is not None:
                return Outcome("deferred", reason)
        if intent is None and slot.job.action == "launch" and view.live:
            return Outcome("deferred", "previous run still active")
        intent = self.ensure_intent(slot, intent, view)
        if slot.job.action == "restart" and intent.old and intent.old == view.live:
            if not available:
                return Outcome("awaiting_exit", "expired notice; old session still listed")
            return self.notify(slot, intent, intent.old, now)
        return Work(slot, intent)

    def reconcile(self, work: Work, now: Callable[[], float]) -> Outcome:
        slot, intent = work.slot, work.intent
        view = self.inspect(slot, intent)
        if intent.generation and not self.backend.gone(intent.generation):
            return Outcome(unconfirmed(intent), "old Codex server or terminal not confirmed gone")
        decision = classify(slot, intent, view)
        if intent.old is not None and decision.status in ("start", "fired"):
            self.observe(slot, {"phase": "old-gone"}, work.gone_at)
        if decision.status == "start":
            instant = now()
            if not in_window(slot, instant) and not (
                issued(intent) and slot.expires <= instant < recovery_deadline(slot.minute)
            ):
                return Outcome("deferred", "outside the slot or recovery window")
            if view.failed_before_ready and view.cause == launch_cause(slot, intent):
                intent = replace(intent, attempt=intent.attempt + 1)
                self.journal.save(slot, intent)
            if reason := self.backend.provider_hold(slot.job.agent):
                return Outcome("deferred", reason)
            cause = launch_cause(slot, intent)
            self.observe(slot, {"phase": "launch-requested", "cause": cause}, None)
            self.backend.launch(slot, intent)
            decision = classify(slot, intent, self.inspect(slot, intent))
            if decision.status == "start":
                return Outcome("deferred", NOT_CONFIRMED)
        if decision.session_id is not None:
            self.journal.finish(slot, decision.session_id)
        return decision

    def wait_for_exits(
        self, work: list[Work], report: Callable[[Slot, Outcome], None], now: Callable[[], float]
    ) -> Iterator[Work]:
        yield from (w for w in work if w.deadline is None)
        waiting = {w.slot.key: w for w in work if w.deadline is not None}
        delay = 1.0
        while waiting:
            current = self.wait.clock()
            for k, w in list(waiting.items()):
                if w.deadline is not None and current >= w.deadline:
                    report(
                        w.slot,
                        Outcome(
                            "awaiting_exit",
                            f"old session teardown not confirmed after {EXIT_WAIT} seconds; left untouched",
                        ),
                    )
                    del waiting[k]
            if not waiting:
                break
            deadline = min(w.deadline for w in waiting.values() if w.deadline is not None)
            try:
                listed = self.backend.listed(min(POLL_CAP, deadline - current))
            except JOB_ERRORS as exc:
                for w in waiting.values():
                    report(w.slot, Outcome("error", str(exc)))
                break
            generations = {
                w.intent.generation
                for w in waiting.values()
                if w.intent.old not in listed and w.intent.generation is not None
            }
            gone = self.backend.gone_in_round(generations) if generations else set()
            observed = now()
            exited = [
                replace(w, gone_at=observed)
                for w in waiting.values()
                if w.intent.old not in listed
                and (w.intent.generation is None or w.intent.generation in gone)
            ]
            for w in exited:
                del waiting[w.slot.key]
            yield from exited
            if waiting:
                self.wait.sleep(max(0, min(delay, deadline - self.wait.clock())))
                delay = min(delay * 2, POLL_CAP)


@dataclass
class Log:
    sink: Sink
    now: Callable[[], float]
    errors: int = 0
    due: int = 0
    unwritten: int = 0
    held: list[tuple[dict[str, object], str]] = field(default_factory=list)

    def write(self, event: dict[str, object], trigger_id: str | None = None) -> None:
        self.sink.write(stamp(event, self.now()), trigger_id)

    def publish(self) -> None:
        held, self.held = self.held, []
        for event, trigger_id in held:
            try:
                self.sink.write(event, trigger_id)
            except (OSError, ValueError):
                self.unwritten += 1

    def problem(self, event: str, reason: str) -> None:
        self.errors += 1
        self.write({"event": event, "error": reason})

    def slot(self, slot: Slot, result: Outcome) -> None:
        self.errors += int(result.status == "error")
        self.write(result.event(slot), slot.trigger_id)

    def phase(self, slot: Slot, phase: dict[str, object], at: float | None) -> None:
        event = stamp(
            {"event": "phase", "key": slot.key, **phase}, self.now() if at is None else at
        )
        self.held.append((event, slot.trigger_id))

    def summary(self, *, apply: bool) -> dict[str, object]:
        lost = {"unwritten_phases": self.unwritten} if self.unwritten else {}
        return {"event": "tick", "apply": apply, "due": self.due, "errors": self.errors, **lost}


@dataclass(frozen=True)
class TickClock:
    now: Callable[[], float] = time.time
    localtime: LocalTime = datetime.fromtimestamp


def take(slot: Slot, dispatch: Dispatch, clock: TickClock, log: Log, *, apply: bool) -> Work | None:
    log.due += 1
    result: Work | Outcome
    try:
        dispatch.backend.check_recipient(slot.job.agent)
        if (
            dispatch.pacing is not None
            and slot.job.action == "launch"
            and (reason := dispatch.pacing.hold(slot.job.agent, clock.now(), log.write))
        ):
            result = Outcome("deferred", reason)
        elif apply:
            result = dispatch.begin(slot, clock.now)
        elif reason := dispatch.backend.provider_hold(slot.job.agent):
            result = Outcome("deferred", reason)
        else:
            result = dispatch.preview(slot)
    except UncertainGeneration as exc:
        result = Outcome("deferred", str(exc))
    except JOB_ERRORS as exc:
        result = Outcome("error", str(exc))
    if isinstance(result, Work):
        return result
    if not result.silent:
        log.slot(slot, result)
    return None


def finalize_deferred(dispatch: Dispatch, clock: TickClock, log: Log, *, apply: bool) -> None:
    expired, stale, errors = dispatch.journal.expired_deferred(clock.now())
    for problem in errors:
        log.write({"event": "skip-record", "status": "ignored", "reason": problem})
    if apply:
        for key in stale:
            dispatch.journal.withdraw_skip_key(key)
    for entry in expired:
        if apply:
            try:
                dispatch.journal.skip_key(entry.key, entry.minute, entry.reason)
            except OSError as exc:
                dispatch.journal.withdraw_skip_key(entry.key)
                log.write({"event": "skip-record", "status": "ignored", "reason": str(exc)})
            event: dict[str, object] = {
                "event": "slot",
                "key": entry.key,
                "action": "restart",
                "status": "skipped",
                "reason": entry.reason,
            }
        else:
            event = {
                "event": "slot",
                "key": entry.key,
                "action": "restart",
                "status": "preview",
                "reason": f"would skip: {entry.reason}",
            }
        log.write(event, f"slot:{entry.key}")


def plan_tick(
    jobs: list[Job],
    dispatch: Dispatch,
    clock: TickClock,
    log: Log,
    *,
    apply: bool,
) -> list[Work]:
    started = clock.now()
    work = []
    restarts = {job.agent: job for job in jobs if job.action == "restart"}
    for job in jobs:
        try:
            slot = choose(job, dispatch.journal, started, clock.localtime, restarts.get(job.agent))
        except JOB_ERRORS as exc:
            log.problem("bad-slot", f"{job.agent}: {exc}")
            continue
        if slot is not None and (begun := take(slot, dispatch, clock, log, apply=apply)):
            work.append(begun)
    return work


def settle(work: Work, dispatch: Dispatch, clock: TickClock, log: Log) -> Outcome:
    try:
        result = dispatch.reconcile(work, clock.now)
    except DeferredStart as exc:
        result = Outcome("deferred", str(exc))
    except JOB_ERRORS as exc:
        result = Outcome("error", str(exc))
    log.slot(work.slot, result)
    return result


def settle_asked(
    work: Work, jobs: Sequence[Job], dispatch: Dispatch, clock: TickClock, log: Log
) -> None:
    result = settle(work, dispatch, clock, log)
    if result.session_id is None:
        return
    agent = work.slot.job.agent
    for slot in due_restarts(agent, jobs, dispatch.journal, clock.now(), clock.localtime):
        dispatch.journal.finish(slot, result.session_id)
        log.slot(slot, Outcome("fired", f"done by {work.slot.key}", result.session_id))


def asked_work(dispatch: Dispatch, clock: TickClock, log: Log, *, apply: bool) -> list[Work]:
    try:
        slots = dispatch.asked(clock.now())
    except (OSError, ValueError) as exc:
        log.write({"event": "restart-record", "status": "ignored", "reason": str(exc)})
        return []
    begun = []
    for slot in slots:
        if apply and dispatch.automatic.get(slot.job.agent) == slot.minute:
            # The clock already gave this notice. Check for an exit once without waiting.
            if intent := dispatch.journal.pending(slot):
                log.due += 1
                begun.append(Work(slot, intent))
        elif work := take(slot, dispatch, clock, log, apply=apply):
            begun.append(work)
    return begun


def tick(
    schedule: Path,
    dispatch: Dispatch,
    clock: TickClock = TickClock(),
    *,
    apply: bool,
    sink: Sink = STDOUT,
) -> int:
    log = Log(sink, clock.now)
    dispatch = replace(dispatch, observe=log.phase)
    try:
        with guarded_tick(dispatch.journal) if apply else nullcontext():
            jobs, invalid = parse_schedule(read_source(schedule))
            if apply:
                for problem in dispatch.journal.prune(clock.now()):
                    log.problem("prune-error", problem)
                for problem in dispatch.journal.prune_skipped(clock.now()):
                    log.write({"event": "skip-record", "status": "ignored", "reason": problem})
            for problem in invalid:
                log.problem("bad-row", problem)
            asked = asked_work(dispatch, clock, log, apply=apply)
            for ready in (one for one in asked if one.deadline is None):
                settle_asked(ready, jobs, dispatch, clock, log)
            waiting = {one.slot.key: one for one in asked if one.deadline is not None}
            work = [*waiting.values(), *plan_tick(jobs, dispatch, clock, log, apply=apply)]
            for pending in dispatch.wait_for_exits(work, log.slot, clock.now):
                if pending.slot.key in waiting:
                    settle_asked(pending, jobs, dispatch, clock, log)
                else:
                    settle(pending, dispatch, clock, log)
            finalize_deferred(dispatch, clock, log, apply=apply)
            if dispatch.pacing is not None:
                dispatch.pacing.notices(clock.now(), log.write, apply=apply)
    except BusyError as exc:
        log.write(
            {
                "event": "tick",
                "status": "overdue" if exc.overdue else "busy",
                "reason": str(exc),
            }
        )
        return int(exc.overdue)
    finally:
        log.publish()
    log.write(log.summary(apply=apply))
    return int(bool(log.errors))
