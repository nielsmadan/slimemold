import json
import signal
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from slimemold.clock_io import DeliveryFailed, Snapshot, launch_cause
from slimemold.journal import MAX_TICK, BusyError, Intent, Journal, tick_lock
from slimemold.schedule import WINDOW, Slot, candidates, parse_schedule


class Backend(Protocol):
    def inspect(self, agent: str) -> Snapshot: ...
    def present(self, sid: str, timeout: float) -> bool: ...
    def post(
        self, slot: Slot, old: str, body: str, recovering: bool, before_write: Callable[[], None]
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


@dataclass(frozen=True)
class Wait:
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep

    def gone(self, backend: Backend, sid: str) -> bool:
        deadline = self.clock() + 120
        while (remaining := deadline - self.clock()) > 0:
            if not backend.present(sid, min(12, remaining)):
                return True
            self.sleep(max(0, min(2, deadline - self.clock())))
        return False


@dataclass(frozen=True)
class Dispatch:
    journal: Journal
    backend: Backend
    wait: Wait = Wait()

    def retire(self, slot: Slot, intent: Intent, old: str) -> None:
        if intent.message is None:
            record = self.journal.file("pending", slot)
            body = (
                f"Scheduled restart {slot.key} for session {old}. Verify {record} under your configured scheduler state directory. "
                f"Do not act if the record is missing, names a different session, or Unix time has reached {(slot.minute + WINDOW + 1) * 60}. "
                "At a safe stopping point save memory.md and state/current.md, then exit this session. "
                "If busy, defer. Do not launch a replacement."
            )

            def sending() -> None:
                self.journal.save(slot, replace(intent, sending=True))

            message = self.backend.post(slot, old, body, intent.sending, sending)
            intent = replace(intent, sending=True, message=message)
            self.journal.save(slot, intent)
        else:
            message = intent.message
        try:
            self.backend.notify(old, f"{slot.key}:notice:{intent.notice_attempt}", message)
        except DeliveryFailed:
            self.journal.save(slot, replace(intent, notice_attempt=intent.notice_attempt + 1))
            raise
        if not self.wait.gone(self.backend, old):
            raise TimeoutError("old session still running after two minutes; left untouched")

    def reconcile(self, slot: Slot, intent: Intent, view: Snapshot) -> str:
        if view.blocked:
            return f"deferred: {view.blocked}"
        if intent.old is not None and intent.old in view.seen:
            return "deferred: old session still listed"
        if view.live is not None:
            if intent.old is None and view.cause != launch_cause(slot, intent):
                return "deferred: another session is running"
            self.journal.finish(slot, view.live)
            return f"fired: {view.live}"
        if view.failed_before_ready and view.cause == launch_cause(slot, intent):
            intent = replace(intent, attempt=intent.attempt + 1)
            self.journal.save(slot, intent)
        self.backend.launch(slot, intent)
        fresh = self.backend.inspect(slot.job.agent)
        if (
            not fresh.live
            or fresh.blocked
            or fresh.live == intent.old
            or (intent.old is not None and intent.old in fresh.seen)
            or (intent.old is None and fresh.cause != launch_cause(slot, intent))
        ):
            return "deferred: fresh live session not confirmed"
        self.journal.finish(slot, fresh.live)
        return f"fired: {fresh.live}"

    def run(self, slot: Slot) -> str:
        view = self.backend.inspect(slot.job.agent)
        if view.blocked:
            return f"deferred: {view.blocked}"
        intent = self.journal.pending(slot)
        if intent is None:
            if slot.job.action == "launch" and view.live:
                return "deferred: previous run still active"
            intent = Intent(slot.job.action, view.live)
            self.journal.save(slot, intent)
        if intent.action != slot.job.action:
            raise ValueError("schedule action changed during a pending slot")
        if intent.old is not None and intent.old == view.live:
            self.retire(slot, intent, intent.old)
            view = self.backend.inspect(slot.job.agent)
        return self.reconcile(slot, intent, view)


def tick(
    schedule: Path,
    dispatch: Dispatch,
    now: float,
    *,
    apply: bool,
    emit: Callable[[str], None] = print,
) -> int:
    journal = dispatch.journal
    errors = 0
    due = 0
    try:
        with tick_lock(journal.root) if apply else nullcontext():
            jobs, invalid = parse_schedule(schedule.read_text(encoding="utf-8"))
            if apply:
                journal.prune(now)
            for problem in invalid:
                emit(json.dumps({"event": "bad-row", "error": problem}))
            errors = len(invalid)
            for job in jobs:
                slot = next((s for s in candidates(job, now) if not journal.fired(s)), None)
                if slot is None:
                    continue
                due += 1
                try:
                    detail = dispatch.run(slot) if apply else "preview"
                except (ValueError, KeyError, OSError, RuntimeError) as exc:
                    errors += 1
                    detail = f"error: {exc}"
                emit(
                    json.dumps(
                        {"event": "slot", "key": slot.key, "action": job.action, "result": detail}
                    )
                )
    except BusyError as exc:
        emit(json.dumps({"event": "tick", "result": str(exc)}))
        return int("overdue" in str(exc))
    emit(json.dumps({"event": "tick", "apply": apply, "due": due, "errors": errors}))
    return int(bool(errors))
