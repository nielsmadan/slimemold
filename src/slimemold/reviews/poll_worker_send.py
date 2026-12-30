import json
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace

from slimemold.reviews.poll_delivery import DONE, WAITING
from slimemold.reviews.poll_memory import Notice
from slimemold.reviews.poll_worker import (
    DEFER,
    LEAD,
    RUNS,
    SKIP,
    UNHELD,
    WAIT,
    WORKER,
    Entry,
    Holder,
    Ledger,
    Told,
    key,
    outcome,
    reused,
    route,
    slot,
    text,
)
from slimemold.reviews.poll_worker_live import Gone, absent, running
from slimemold.runtime.callboard_routes import Roster
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON, ServiceError, rows
from slimemold.spores.attempt_readiness import Call
from slimemold.spores.attempt_snapshot import Snapshot, Version

REACH_ERRORS = (ServiceError, ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError)
MOVED = "the dispatch store or Callboard changed during the check"
GIVEN_UP = "its holder was given up on"
PROBE_SECONDS = 5


@dataclass(frozen=True)
class Reach:
    call: Call
    send: Callable[[str, str, str], JSON]
    status: Callable[[str], JSON]
    version: Callable[[], Version | None]
    roster: Callable[[], Roster | None]
    table: Callable[[], Mapping[int, Process]]
    stopped: Callable[[], str | None]
    nonce: Callable[[], str]
    keep: Callable[[Ledger], None]


@dataclass(frozen=True)
class Step:
    to: str
    reason: str
    worker: str | None = None
    key: str | None = None


def probe(env: Mapping[str, str]) -> Call:
    def call(args: tuple[str, ...]) -> JSON:
        result = subprocess.run(
            args,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=PROBE_SECONDS,
            check=True,
        )
        reply = json.loads(result.stdout)
        if not isinstance(reply, dict):
            raise TypeError(f"{args[0]} {args[1]} returned an invalid response")
        return reply

    return call


def checked(reach: Reach, snapshot: Snapshot, holder: Holder) -> Step | None:
    try:
        roster = reach.roster()
        reason = absent(reach.call, holder, roster, reach.table())
        if reason is None and (
            reach.version() != snapshot["version"]
            or roster is None
            or not roster.still_routes(holder.handle)
        ):
            reason = MOVED
    except Gone as exc:
        return Step(LEAD, str(exc), holder.handle)
    except REACH_ERRORS as exc:
        return Step(DEFER, f"its holder could not be checked: {exc}", holder.handle)
    return None if reason is None else Step(DEFER, reason, holder.handle)


def judged(message: object, found: Entry, receipt: Told) -> tuple[Step, Entry]:
    asked = key(found.nonce or "")
    try:
        state, written, why = outcome(message, receipt.session, asked)
    except (TypeError, ValueError) as exc:
        return Step(DEFER, f"Bellhop's answer could not be read: {exc}", receipt.worker), found
    if state == DONE:
        return Step(WORKER, "", receipt.worker, asked), found
    if state == WAITING:
        return Step(WAIT, why, receipt.worker), replace(
            found, told=replace(receipt, message=written)
        )
    return Step(LEAD, why, receipt.worker), found


def changed(
    reach: Reach, snapshot: Snapshot | None, found: Entry, receipt: Told, notice: Notice
) -> Step | None:
    now = route(snapshot, notice)
    if now.holder is None:
        return Step(now.to, now.reason, receipt.worker)
    told = (found.attempt, receipt.worker, receipt.session)
    if (now.holder.attempt, now.holder.handle, now.holder.session) != told:
        return Step(LEAD, "another attempt holds it now", receipt.worker)
    try:
        running(now.holder, reach.table())
    except Gone as exc:
        return Step(LEAD, str(exc), receipt.worker)
    except REACH_ERRORS:
        return None
    return None


def earlier(
    reach: Reach, snapshot: Snapshot | None, found: Entry, receipt: Told, notice: Notice
) -> tuple[Step, Entry]:
    if step := changed(reach, snapshot, found, receipt, notice):
        return step, found
    try:
        messages = rows(reach.status(receipt.message), "messages")
    except REACH_ERRORS as exc:
        why = f"the receipt of {receipt.message} could not be read: {exc}"
        return Step(DEFER, why, receipt.worker), found
    mine = [m for m in messages if m.get("id") == receipt.message]
    if len(mine) != 1:
        return Step(LEAD, f"Bellhop no longer knows {receipt.message}", receipt.worker), found
    return judged(mine[0], found, receipt)


def still_there(reach: Reach, holder: Holder, step: Step) -> Step:
    try:
        running(holder, reach.table())
    except Gone:
        return Step(LEAD, "its holder ended while it was told", holder.handle)
    except REACH_ERRORS:
        return step
    return step


def sent(
    reach: Reach, holder: Holder, found: Entry, notice: Notice, detail: str | None = None
) -> tuple[Step, Entry]:
    asked = key(found.nonce or "")
    try:
        reply = reach.send(holder.session, text(notice, detail), asked)
        message = reply.get("message")
    except ServiceError as exc:
        reply = exc.payload
        error, message = reply.get("error"), reply.get("message")
        if isinstance(error, dict) and error.get("code") == "usage":
            return Step(LEAD, f"Bellhop cannot send to one session: {exc}", holder.handle), found
        if message is None:
            return Step(DEFER, f"Bellhop did not take it: {exc}", holder.handle), found
    except REACH_ERRORS as exc:
        return Step(DEFER, f"Bellhop did not answer: {exc}", holder.handle), found
    if reused(reply.get("warnings")):
        return Step(LEAD, "Bellhop holds another message under its key", holder.handle), found
    step, after = judged(message, found, Told("", holder.handle, holder.session))
    return (still_there(reach, holder, step) if step.to == WORKER else step), after


def fresh(  # noqa: PLR0913
    reach: Reach,
    snapshot: Snapshot | None,
    ledger: Ledger,
    found: Entry,
    notice: Notice,
    *,
    detail: str | None = None,
) -> tuple[Step, Entry]:
    now = route(snapshot, notice)
    if now.holder is None or snapshot is None:
        return Step(now.to, now.reason), found
    holder = now.holder
    if found.attempt not in (None, holder.attempt):
        found = Entry()
    if doubt := checked(reach, snapshot, holder):
        return doubt, found
    if reason := reach.stopped():
        return Step(SKIP, reason, holder.handle), found
    keyed = found if found.nonce else replace(found, attempt=holder.attempt, nonce=reach.nonce())
    try:
        reach.keep({**ledger, slot(notice): keyed})
    except (OSError, ValueError) as exc:
        return Step(LEAD, f"the count file could not be written: {exc}", holder.handle), found
    return sent(reach, holder, keyed, notice, detail)


def advance(
    reach: Reach,
    snapshot: Snapshot | None,
    ledger: Ledger,
    notice: Notice,
    *,
    detail: str | None = None,
) -> tuple[Step, Ledger]:
    found = ledger.get(slot(notice), Entry())
    if found.runs >= RUNS:
        return Step(LEAD, GIVEN_UP), ledger
    if found.told is not None:
        step, after = earlier(reach, snapshot, found, found.told, notice)
    else:
        step, after = fresh(reach, snapshot, ledger, found, notice, detail=detail)
    if step.to == DEFER:
        after = replace(after, runs=after.runs + 1)
        if after.runs >= RUNS:
            step = replace(step, to=LEAD)
    elif step.to == WAIT:
        after = replace(after, runs=0)
    elif step.to == LEAD and not (step.reason == UNHELD and after == Entry()):
        after = replace(after, runs=RUNS)
    if after == Entry():
        return step, ledger
    return step, {**ledger, slot(notice): after}
