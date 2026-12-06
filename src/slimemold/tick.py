import json
import signal
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

from slimemold.clock_io import DeliveryFailed, Snapshot, launch_cause
from slimemold.journal import MAX_TICK, BusyError, Intent, Journal, tick_lock
from slimemold.layout import read_source
from slimemold.schedule import WINDOW, Job, Slot, candidates, parse_schedule

RECOVERY_MINUTES = 30
EXIT_WAIT = 120
POLL_CAP = 12
JOB_ERRORS = (ValueError, KeyError, OSError, RuntimeError)
LocalTime = Callable[[float], datetime]


class Backend(Protocol):
    def check_recipient(self, agent: str) -> None: ...
    def inspect(self, agent: str) -> Snapshot: ...
    def listed(self, timeout: float) -> frozenset[str]: ...
    def post(
        self, slot: Slot, old: str, recovering: bool, before_write: Callable[[], None]
    ) -> str: ...
    def notify(self, old: str, key: str, message: str) -> None: ...
    def launch(self, slot: Slot, intent: Intent) -> None: ...


class TickExpired(Exception):
    pass


@contextmanager
def watchdog() -> Iterator[None]:
    def expire(*_: object) -> None:
        raise TickExpired("tick exceeded its 30-minute deadline")

    original = signal.signal(signal.SIGALRM, expire)
    previous = signal.alarm(MAX_TICK)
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
    status: Literal["start", "deferred", "fired", "error", "preview"]
    reason: str | None = None
    session_id: str | None = None

    def event(self, slot: Slot) -> str:
        data = {"event": "slot", "key": slot.key, "action": slot.job.action, "status": self.status}
        if self.reason is not None:
            data["reason"] = self.reason
        if self.session_id is not None:
            data["session_id"] = self.session_id
        return json.dumps(data)


def classify(slot: Slot, intent: Intent, view: Snapshot) -> Outcome:
    if view.blocked:
        return Outcome("deferred", view.blocked)
    if intent.old is not None and (intent.old in view.seen or intent.old == view.live):
        return Outcome("deferred", "old session still listed")
    if view.live is None:
        return Outcome("start")
    if intent.old is None and view.cause != launch_cause(slot, intent):
        return Outcome("deferred", "another session is running")
    return Outcome("fired", session_id=view.live)


def issued(intent: Intent | None) -> bool:
    return (
        intent is not None
        and intent.action == "restart"
        and intent.old is not None
        and intent.message is not None
    )


def choose(job: Job, journal: Journal, now: float, localtime: LocalTime) -> Slot | None:
    if job.action == "restart":
        for slot in candidates(
            job, now, localtime, past=WINDOW + RECOVERY_MINUTES, through=-WINDOW - 1
        ):
            if not journal.fired(slot) and issued(journal.pending(slot)):
                return slot
    return next((s for s in candidates(job, now, localtime) if not journal.fired(s)), None)


def in_window(slot: Slot, now: float) -> bool:
    return (slot.minute - WINDOW) * 60 <= now < slot.expires


@dataclass(frozen=True)
class Work:
    slot: Slot
    intent: Intent
    deadline: float | None = None


@dataclass(frozen=True)
class Dispatch:
    journal: Journal
    backend: Backend
    wait: Wait = Wait()

    def notify(
        self, slot: Slot, intent: Intent, old: str, now: Callable[[], float]
    ) -> Work | Outcome:
        def sending() -> None:
            if not in_window(slot, now()):
                raise TimeoutError("slot expired before save request")
            self.journal.save(slot, replace(intent, sending=True))

        message = intent.message
        if message is None:
            message = self.backend.post(slot, old, intent.sending, sending)
            intent = replace(intent, sending=True, message=message)
            self.journal.save(slot, intent)
        if not in_window(slot, now()):
            return Outcome("deferred", "slot expired before notification")
        try:
            self.backend.notify(old, f"{slot.key}:notice:{intent.notice_attempt}", message)
        except DeliveryFailed:
            self.journal.save(slot, replace(intent, notice_attempt=intent.notice_attempt + 1))
            raise
        return Work(slot, intent, self.wait.clock() + EXIT_WAIT)

    def begin(self, slot: Slot, now: Callable[[], float]) -> Work | Outcome:
        intent = self.journal.pending(slot)
        if intent and intent.action != slot.job.action:
            raise ValueError("schedule action changed during a pending slot")
        view = self.backend.inspect(slot.job.agent)
        if view.blocked:
            return Outcome("deferred", view.blocked)
        available = in_window(slot, now())
        if not available and not issued(intent):
            return Outcome("deferred", "outside the slot window")
        if intent is None:
            if slot.job.action == "launch" and view.live:
                return Outcome("deferred", "previous run still active")
            intent = Intent(slot.job.action, view.live)
            self.journal.save(slot, intent)
        if slot.job.action == "restart" and intent.old and intent.old == view.live:
            if not available:
                return Outcome("deferred", "expired notice; old session still listed")
            return self.notify(slot, intent, intent.old, now)
        return Work(slot, intent)

    def reconcile(self, work: Work, now: Callable[[], float]) -> Outcome:
        slot, intent = work.slot, work.intent
        view = self.backend.inspect(slot.job.agent)
        decision = classify(slot, intent, view)
        if decision.status == "start":
            instant = now()
            if not in_window(slot, instant) and not (
                issued(intent) and slot.expires <= instant < slot.expires + RECOVERY_MINUTES * 60
            ):
                return Outcome("deferred", "outside the slot or recovery window")
            if view.failed_before_ready and view.cause == launch_cause(slot, intent):
                intent = replace(intent, attempt=intent.attempt + 1)
                self.journal.save(slot, intent)
            self.backend.launch(slot, intent)
            decision = classify(slot, intent, self.backend.inspect(slot.job.agent))
            if decision.status == "start":
                return Outcome("deferred", "fresh live session not confirmed")
        if decision.session_id is not None:
            self.journal.finish(slot, decision.session_id)
        return decision

    def wait_for_exits(
        self, work: list[Work], report: Callable[[Slot, Outcome], None]
    ) -> list[Work]:
        ready = [w for w in work if w.deadline is None]
        waiting = {w.slot.key: w for w in work if w.deadline is not None}
        delay = 1.0
        while waiting:
            current = self.wait.clock()
            for k, w in list(waiting.items()):
                if w.deadline is not None and current >= w.deadline:
                    report(
                        w.slot,
                        Outcome(
                            "error", "old session still running after two minutes; left untouched"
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
            for k, w in list(waiting.items()):
                if w.intent.old not in listed:
                    ready.append(w)
                    del waiting[k]
            if waiting:
                self.wait.sleep(max(0, min(delay, deadline - self.wait.clock())))
                delay = min(delay * 2, POLL_CAP)
        return ready


@dataclass
class Log:
    emit: Callable[[str], None]
    errors: int = 0
    due: int = 0

    def problem(self, event: str, reason: str) -> None:
        self.errors += 1
        self.emit(json.dumps({"event": event, "error": reason}))

    def slot(self, slot: Slot, result: Outcome) -> None:
        self.errors += int(result.status == "error")
        self.emit(result.event(slot))


@dataclass(frozen=True)
class TickClock:
    now: Callable[[], float] = time.time
    localtime: LocalTime = datetime.fromtimestamp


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
    for job in jobs:
        try:
            slot = choose(job, dispatch.journal, started, clock.localtime)
        except JOB_ERRORS as exc:
            log.problem("bad-slot", f"{job.agent}: {exc}")
            continue
        if slot is None:
            continue
        log.due += 1
        try:
            dispatch.backend.check_recipient(job.agent)
            result = dispatch.begin(slot, clock.now) if apply else Outcome("preview")
        except JOB_ERRORS as exc:
            result = Outcome("error", str(exc))
        if isinstance(result, Work):
            work.append(result)
        else:
            log.slot(slot, result)
    return work


def tick(
    schedule: Path,
    dispatch: Dispatch,
    clock: TickClock = TickClock(),
    *,
    apply: bool,
    emit: Callable[[str], None] = print,
) -> int:
    log = Log(emit)
    try:
        with guarded_tick(dispatch.journal) if apply else nullcontext():
            jobs, invalid = parse_schedule(read_source(schedule))
            if apply:
                for problem in dispatch.journal.prune(clock.now()):
                    log.problem("prune-error", problem)
            for problem in invalid:
                log.problem("bad-row", problem)
            work = plan_tick(jobs, dispatch, clock, log, apply=apply)
            for pending in dispatch.wait_for_exits(work, log.slot):
                try:
                    result = dispatch.reconcile(pending, clock.now)
                except JOB_ERRORS as exc:
                    result = Outcome("error", str(exc))
                log.slot(pending.slot, result)
    except BusyError as exc:
        emit(
            json.dumps(
                {
                    "event": "tick",
                    "status": "overdue" if exc.overdue else "busy",
                    "reason": str(exc),
                }
            )
        )
        return int(exc.overdue)
    emit(json.dumps({"event": "tick", "apply": apply, "due": log.due, "errors": log.errors}))
    return int(bool(log.errors))
