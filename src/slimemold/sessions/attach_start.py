from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from slimemold.config.service_policy import StartDecision
from slimemold.fleet_cycle.cycle_record import plain
from slimemold.fleet_cycle.cycle_start import LOOK_ERRORS, Requester
from slimemold.scheduler.clock_io import DeferredStart, ServiceError, Snapshot
from slimemold.scheduler.journal import Journal, issued
from slimemold.scheduler.schedule import Job
from slimemold.scheduler.tick import JOB_ERRORS, Teardown, choose, unfinished_restart
from slimemold.sessions.terminal import Place, Ready, Verified

PROMPT = (
    "Operator attaching. The operator is attaching to this session from a terminal to talk to "
    "you. Carry on with what you are doing; if you have nothing in flight, wait for the "
    "operator's message and do not end your session in the meantime. Consult your standing "
    "instructions. No task is assigned by this notification."
)
WAIT = 150
POLL = 1.0
REFUSED = 2
FAILED = 3
TIMED_OUT = 4
UNAVAILABLE = 69
PAUSED = 75
INTERRUPTED = 130
UNCLEAR = 'check it as "If an agent stays unclear" in docs/user/pausing-and-stopping.md describes'
SEE_SESSIONS = "see slimemold sessions"


class Stop(Exception):
    def __init__(self, code: int, reason: str, *, under_way: bool = False) -> None:
        super().__init__(reason)
        self.code = code
        self.under_way = under_way


class StartServices(Requester, Teardown, Protocol):
    def views(self, names: Sequence[str]) -> Mapping[str, Snapshot | str]: ...
    def provider_hold(self, agent: str) -> str | None: ...


@dataclass(frozen=True)
class Edges:
    say: Callable[[str], None]
    note: Callable[[Mapping[str, object]], None]
    now: Callable[[], float]
    elapsed: Callable[[], float]
    sleep: Callable[[float], None]
    localtime: Callable[[float], datetime] = datetime.fromtimestamp


@dataclass(frozen=True)
class Records:
    services: StartServices
    jobs: Sequence[Job]
    journal: Journal


def gate_code(typed: bool, caller: str | None, pause: StartDecision) -> int:
    if not typed or caller is not None:
        return REFUSED
    return {"unavailable": UNAVAILABLE, "paused": PAUSED}.get(pause.decision, REFUSED)


def clock_due(
    agent: str,
    jobs: Iterable[Job],
    journal: Journal,
    now: float,
    localtime: Callable[[float], datetime],
) -> str | None:
    mine = [job for job in jobs if job.agent == agent]
    restart = next((job for job in mine if job.action == "restart"), None)
    due = [
        (job, slot)
        for job in mine
        if (slot := choose(job, journal, now, localtime, restart)) is not None
        and not (job.action == "restart" and job.only_idle and not issued(journal.pending(slot)))
    ]
    if not due:
        return None
    job, slot = due[0]
    return f"the clock's scheduled {job.action} {slot.key} is due now"


def bellhop_view(agent: str, services: StartServices) -> Snapshot:
    try:
        view = services.views([agent])[agent]
    except LOOK_ERRORS as exc:
        raise Stop(REFUSED, f"Bellhop could not be asked about it ({plain(exc)})") from None
    if isinstance(view, str):
        raise Stop(REFUSED, f"Bellhop's state for {agent} could not be read ({plain(view)})")
    if view.blocked:
        raise Stop(REFUSED, f"its Bellhop binding is unclear ({plain(view.blocked)}); {UNCLEAR}")
    return view


def checked(agent: str, records: Records, edges: Edges) -> Snapshot:
    view = bellhop_view(agent, records.services)
    if view.live is None:
        try:
            reason = records.services.provider_hold(agent)
        except ValueError as exc:
            raise Stop(REFUSED, plain(exc)) from None
        if reason is not None:
            raise Stop(REFUSED, reason)
    try:
        due = clock_due(agent, records.jobs, records.journal, edges.now(), edges.localtime)
        unfinished = view.live is None and unfinished_restart(
            records.journal, records.services, agent, view
        )
    except JOB_ERRORS as exc:
        raise Stop(
            REFUSED, f"the clock's records for it could not be read ({plain(exc)})"
        ) from None
    if due is not None:
        raise Stop(REFUSED, f"{due}; let the clock start it, or try again once it has run")
    if unfinished:
        raise Stop(
            REFUSED,
            "the clock's earlier restart of it has not finished: its old session is not "
            "confirmed gone",
        )
    return view


def awaited(ready: Ready, edges: Edges, deadline: float) -> Verified | None:
    def left() -> float:
        return deadline - edges.elapsed()

    while left() > 0:
        found = ready(left)
        if left() < 0:
            return None
        if found is not None:
            return found
        edges.sleep(max(0.0, min(POLL, left())))
    return None


def attribution(found: Verified, cause: str) -> dict[str, object]:
    if found.cause == cause:
        return {"status": "running"}
    if found.cause is None:
        return {"status": "found-running"}
    return {"status": "found-running", "found_cause": found.cause}


def start(
    agent: str,
    records: Records,
    ready: Ready,
    edges: Edges,
    *,
    run_id: str,
) -> Place:
    view = checked(agent, records, edges)
    deadline = edges.elapsed() + WAIT
    if view.live is not None:
        found = awaited(ready, edges, deadline)
        if found is None:
            raise Stop(
                TIMED_OUT,
                f"running, but not attachable within {WAIT} seconds; {SEE_SESSIONS}",
                under_way=True,
            )
        return found.place
    cause = f"attach {run_id[:8]}"
    event = {"event": "attach-start", "target": agent, "cause": cause}
    edges.say(
        f"slimemold attach: {agent} is not running; starting it and attaching once it is "
        f"ready (up to {WAIT} seconds)"
    )
    edges.note({**event, "status": "requested"})
    detail = ""
    try:
        try:
            records.services.request_start(
                agent,
                cause=cause,
                key=f"attach:{agent}:{run_id}",
                prompt=PROMPT,
                source="attach",
            )
        except DeferredStart as exc:
            detail = plain(exc)
            if exc.reason not in ("start_in_progress", "lock_busy", "binding_unclear"):
                edges.note({**event, "status": "deferred", "reason": exc.reason})
                code = PAUSED if exc.reason == "paused" else REFUSED
                raise Stop(code, f"the start is deferred ({exc.reason}): {detail}") from None
            edges.say(f"slimemold attach: start deferred ({exc.reason}: {detail}); waiting")
        except ServiceError as exc:
            detail = plain(exc)
            if exc.payload.get("error"):
                edges.note({**event, "status": "failed", "reason": detail})
                raise Stop(FAILED, f"the start failed: {detail}", under_way=True) from None
            edges.say(f"slimemold attach: no clear reply to the start request ({detail}); waiting")
        except LOOK_ERRORS as exc:
            detail = plain(exc)
            edges.say(f"slimemold attach: no clear reply to the start request ({detail}); waiting")
        found = awaited(ready, edges, deadline)
        if found is None:
            unclear = f" after no clear reply to the start request ({detail})" if detail else ""
            reason = f"not attachable within {WAIT} seconds{unclear}"
            edges.note({**event, "status": "timed-out", "reason": reason})
            raise Stop(
                TIMED_OUT, f"{reason}; it may still be starting: {SEE_SESSIONS}", under_way=True
            )
        edges.note({**event, **attribution(found, cause)})
    except KeyboardInterrupt:
        edges.note({**event, "status": "interrupted"})
        raise Stop(
            INTERRUPTED,
            f"interrupted; the start was requested, so the session may still come up: "
            f"{SEE_SESSIONS}",
            under_way=True,
        ) from None
    return found.place
