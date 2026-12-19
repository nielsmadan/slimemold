import math
import re
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from signal import SIGKILL, SIGTERM
from typing import cast

from slimemold import resource_cases_store as store
from slimemold.resource_case_evidence import Verification, captured, final_workload, verify
from slimemold.resource_cases_store import Case, CaseCheck, Disposition, Generation, Owner, Pin
from slimemold.resource_findings import (
    CPU_LINE,
    GAP_SECONDS,
    SLEEP_SECONDS,
    ProcessFinding,
    owner_key,
)
from slimemold.resource_history import process_finding
from slimemold.resource_lifetime import check, signal_lifetime
from slimemold.resource_recorded_run import RecordedRun
from slimemold.resource_recorded_run import lookup as lookup_run
from slimemold.resource_recorded_run import verify as verify_run
from slimemold.resource_sample import ProcessReading, Sample, boot_clocks, boot_identity
from slimemold.resource_workload import validate as validate_workload
from slimemold.store import contended

__all__ = [
    "CaseCheck",
    "adopt_case",
    "case_report",
    "due_cases",
    "follow_case",
    "pin_owned",
    "tracked_cases",
]

CPU_REQUIRED = 20 * 60
ADOPTION_GRACE = 10 * 60
OWNER_RECHECK = 15 * 60
SAMPLE_FRESHNESS = 90
RECENT_CPU_INTERVAL = 10
TERM_GRACE = 30
RETRY_DELAY = 60
RECHECK_DELAYS = (60, 120, 240)
FOLLOW_LOCK_WAIT = 1
TERM_ATTEMPTS = 2
NANOSECOND = 1_000_000_000
CASE_ID = re.compile(r"resource-[a-f0-9]{32}")
EVIDENCE_ID = re.compile(r"(?:cb_[a-f0-9]{12}|(?:dispatch:|run:)?[a-f0-9]{32})")
DISPOSITIONS = frozenset({"exclusive", "adopted", "excluded", "unresolved"})
TERMINAL = frozenset({"exited", "excluded", "adopted", "survived", "boot_changed"})

type Origin = Pin | RecordedRun


@dataclass(frozen=True)
class Follow:
    path: Path
    launches: Path
    bindings: Path
    disposition: Disposition | None
    evidence: str | None
    authorize: Callable[[], bool]
    at: int


def checked_id(finding_id: str) -> str:
    if not CASE_ID.fullmatch(finding_id):
        raise ValueError("invalid resource finding ID")
    return finding_id


def due_cases(
    path: Path,
    now: int,
    *,
    limit: int = 32,
    include: Callable[[CaseCheck], bool] | None = None,
) -> tuple[CaseCheck, ...]:
    return store.due(path, now, limit=limit, include=include)


def tracked_cases(path: Path, finding_ids: tuple[str, ...]) -> frozenset[str]:
    return store.tracked(path, finding_ids)


def case_report(path: Path, finding_id: str) -> dict[str, object] | None:
    ident = checked_id(finding_id)
    with store.readable(path) as db:
        if db is None or (case := store.load(db, ident)) is None:
            return None
        return summary(db, case)


def wiring_check(disposition: str | None, evidence: str | None, signal_allowed: bool) -> None:
    if disposition is None and evidence is None:
        return
    if not signal_allowed:
        raise ValueError("only the verified resource monitor may record a disposition")
    if disposition not in DISPOSITIONS or evidence is None or not EVIDENCE_ID.fullmatch(evidence):
        raise ValueError(
            "a disposition requires a Callboard message, dispatch receipt or run record ID"
        )


def pin_owned(
    path: Path, sample: Sample, owners: Mapping[int, Owner], launch_dir: Path, bindings: Path
) -> None:
    if not sample.boot or sample.at <= 0:
        return
    try:
        with store.locked(path) as db:
            reconcile_sample(db, sample, owners, launch_dir, bindings)
    except store.BusyError:
        return


def reconcile_sample(
    db: sqlite3.Connection,
    sample: Sample,
    owners: Mapping[int, Owner],
    launch_dir: Path,
    bindings: Path,
) -> None:
    existing = store.existing_owners(db, sample.boot)
    changed = {
        generation: owners[reading.pid]
        for reading in sample.processes
        if reading.pid in owners
        and (generation := (sample.boot, reading.pid, reading.started_us)) in existing
        and existing[generation] != owners[reading.pid]
    }
    with store.transaction(db):
        store.retire(db, sample)
    with store.transaction(db):
        record_next_cpu(db, sample)
        for generation, owner in changed.items():
            store.claim(db, generation, owner, sample.at)
    if store.pin_room(db):
        pins = captured(sample, owners, existing, launch_dir, bindings)
        with store.transaction(db):
            store.store_pins(db, pins)


def record_next_cpu(db: sqlite3.Connection, sample: Sample) -> None:
    table = {item.pid: item for item in sample.processes}
    for case in store.awaiting_reading(db):
        if case.phase_at is None or sample.at <= case.phase_at:
            continue
        interval = sample.elapsed - case.action_elapsed if case.action_elapsed is not None else -1
        awake_interval = (
            sample.awake - case.action_awake
            if sample.awake is not None and case.action_awake is not None
            else None
        )
        item = table.get(case.pid)
        usage = (
            (item.cpu_ns - case.action_cpu_ns) / (interval * NANOSECOND)
            if sample.boot == case.boot
            and 0 < interval < GAP_SECONDS
            and (
                awake_interval is None
                or (awake_interval >= 0 and interval - awake_interval < SLEEP_SECONDS)
            )
            and item is not None
            and item.started_us == case.started_us
            and item.uid == case.uid
            and case.action_cpu_ns is not None
            and item.cpu_ns >= case.action_cpu_ns
            else None
        )
        store.save(db, replace(case, post_cpu=usage, post_sampled_at=sample.at))
        value = f"{usage:.6f}" if usage is not None else "unavailable"
        store.event(db, case, sample.at, "next_cpu", value)


def from_finding(finding: ProcessFinding, saved: Case | None, pin: Pin | None) -> Case:
    item = finding["process"]
    owner = item["current_owner"] or item["historical_owner"]
    case = saved or Case(
        finding["id"],
        finding["boot"],
        item["pid"],
        item["started_us"],
        owner_key(owner) if owner is not None else None,
        finding["at"],
        finding["duration_seconds"],
        finding["min_usage"],
        finding["max_usage"],
        finding["usage"],
    )
    if case.generation != (finding["boot"], item["pid"], item["started_us"]):
        raise ValueError("resource finding generation changed")
    if (
        pin is not None
        and case.recorded_run is None
        and (case.owner is None or case.owner == pin.owner)
    ):
        case = replace(case, owner=pin.owner, uid=pin.lifetime.uid, version=pin.lifetime.version)
    return replace(
        case,
        sampled_at=finding["at"],
        cpu_seconds=finding["duration_seconds"],
        cpu_min=finding["min_usage"],
        cpu_max=finding["max_usage"],
        last_cpu=finding["usage"],
    )


def summary(db: sqlite3.Connection, case: Case) -> dict[str, object]:
    doc = asdict(case)
    if case.owner is not None:
        agent, session, launch = case.owner
        doc["owner"] = {"agent": agent, "session": session, "launch": launch}
    pin = store.pinned(db, case.generation)
    doc["owned_lifetime"] = asdict(pin) if pin is not None else None
    doc["adoption"] = store.claimant(db, case.generation)
    doc["audit"] = store.events(db, case.id)
    return doc


def status(  # noqa: PLR0913
    db: sqlite3.Connection,
    case: Case,
    new_status: str,
    reason: str,
    at: int,
    *,
    recheck: int | None = None,
) -> Case:
    updated = replace(case, status=new_status, reason=reason, next_check_at=recheck)
    with store.transaction(db):
        store.save(db, updated)
        if (case.status, case.reason) != (new_status, reason):
            store.event(db, updated, at, "status", reason)
    return updated


def action_deadline(case: Case) -> int | None:
    if case.phase_at is None:
        return None
    delay = TERM_GRACE if case.phase == "term_sent" else RETRY_DELAY
    return case.phase_at + delay


def retry(db: sqlite3.Connection, case: Case, reason: str, at: int) -> Case:
    check_at = None
    if case.reason == reason and case.next_check_at is not None and case.next_check_at > at:
        check_at = case.next_check_at
    elif case.rechecks < len(RECHECK_DELAYS):
        check_at = at + RECHECK_DELAYS[case.rechecks]
        deadline = action_deadline(case)
        if deadline is not None and deadline > at:
            check_at = min(check_at, deadline)
        case = replace(case, rechecks=case.rechecks + 1)
    return status(db, case, "unresolved", reason, at, recheck=check_at)


def authorized(invocation: Follow) -> bool:
    try:
        return invocation.authorize()
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
        return False


def review(db: sqlite3.Connection, case: Case, invocation: Follow, at: int) -> Case:
    if invocation.disposition is None or invocation.evidence is None:
        return case
    if (case.disposition, case.evidence) == (invocation.disposition, invocation.evidence):
        return case
    updated = replace(case, disposition=invocation.disposition, evidence=invocation.evidence)
    with store.transaction(db):
        store.save(db, updated)
        store.event(db, updated, at, invocation.disposition, invocation.evidence)
        if invocation.disposition in {"adopted", "excluded"}:
            store.veto(db, updated, at)
    return updated


def adopt_case(path: Path, finding_id: str, adopter: Owner) -> dict[str, object]:
    ident = checked_id(finding_id)
    at = int(time.time())
    try:
        with store.locked(path) as db:
            case, _ = load_case(path, db, ident)
            if case is None:
                return {"id": ident, "status": "unavailable", "reason": "finding_unavailable"}
            existing = store.claimant(db, case.generation)
            if existing and existing.get("owner") not in (None, list(adopter)):
                raise ValueError("the workload is already claimed by another session")
            if case.status in TERMINAL:
                return summary(db, case)
            with store.transaction(db):
                store.claim(db, case.generation, adopter, at)
            accepted = store.claimant(db, case.generation)
            if accepted is None:
                raise ValueError("resource case adoption is unavailable")
            disposition, reason = (
                ("excluded", "excluded_workload")
                if accepted.get("reason") == "excluded"
                else ("adopted", "live_session_claim")
            )
            try:
                updated = status(db, case, disposition, reason, at)
            except store.CapacityError:
                return {
                    "id": ident,
                    "status": disposition,
                    "reason": "case_store_capacity",
                    "adoption": accepted,
                }
            return summary(db, updated)
    except store.BusyError:
        return {"id": ident, "status": "pending", "reason": "case_busy", "next_check_at": at + 1}


def load_case(
    path: Path,
    db: sqlite3.Connection,
    ident: str,
) -> tuple[Case | None, ProcessFinding | None]:
    case = store.load(db, ident)
    finding = process_finding(path, ident)
    if finding is None or finding["status"] != "active":
        return case, None
    item = finding["process"]
    pin = store.pinned(db, (finding["boot"], item["pid"], item["started_us"]))
    return from_finding(finding, case, pin), finding


def follow_case(  # noqa: PLR0913
    path: Path,
    finding_id: str,
    *,
    launch_dir: Path,
    bindings: Path,
    disposition: str | None = None,
    evidence: str | None = None,
    signal_allowed: bool = False,
    authorize: Callable[[], bool] | None = None,
) -> dict[str, object]:
    ident = checked_id(finding_id)
    wiring_check(disposition, evidence, signal_allowed)
    permission = authorize if signal_allowed and authorize is not None else lambda: False
    try:
        with store.locked(path, wait=FOLLOW_LOCK_WAIT) as db:
            invocation = Follow(
                path,
                launch_dir,
                bindings,
                cast(Disposition | None, disposition),
                evidence,
                permission,
                int(time.time()),
            )
            updated = follow_locked(db, ident, invocation)
            if updated is not None:
                return summary(db, updated)
            return {"id": ident, "status": "unavailable", "reason": "finding_unavailable"}
    except store.CapacityError:
        return {"id": ident, "status": "unresolved", "reason": "case_store_capacity"}
    except store.BusyError:
        pass
    except sqlite3.OperationalError as exc:
        if not hasattr(exc, "sqlite_errorcode") or not contended(exc):
            raise
    return {
        "id": ident,
        "status": "pending",
        "reason": "case_busy",
        "next_check_at": int(time.time()) + 1,
    }


def follow_locked(db: sqlite3.Connection, ident: str, invocation: Follow) -> Case | None:
    try:
        case, finding = load_case(invocation.path, db, ident)
        return advance(db, case, finding, invocation) if case is not None else None
    except (OSError, sqlite3.OperationalError, subprocess.SubprocessError):
        saved = store.load(db, ident)
        if (
            saved is None
            or saved.status in TERMINAL
            or saved.next_check_at is None
            or saved.next_check_at > invocation.at
        ):
            raise
        return retry(db, clear_absence(saved), "case_observation_unavailable", invocation.at)


def advance(
    db: sqlite3.Connection,
    case: Case,
    finding: ProcessFinding | None,
    invocation: Follow,
) -> Case:
    at = invocation.at
    if case.status in TERMINAL:
        return case
    case = review(db, case, invocation, at)
    if (claim := store.claimant(db, case.generation)) is not None:
        if claim.get("reason") == "excluded":
            return status(db, case, "excluded", "excluded_workload", at)
        return status(db, case, "adopted", "adoption_recorded", at)
    origin = owned_source(db, case)
    if origin is not None:
        life = origin.lifetime
        if case.lifetime is not None and life != case.lifetime:
            return retry(db, case, "owned_lifetime_unverified", at)
        if isinstance(origin, RecordedRun):
            case = replace(case, uid=life.uid, version=life.version, recorded_run=origin.id)
        return advance_origin(db, case, finding, origin, invocation)
    return report_unpinned(db, case, finding, at)


def owned_source(db: sqlite3.Connection, case: Case) -> Origin | None:
    pin = store.pinned(db, case.generation)
    if pin is not None and case.recorded_run is None:
        return pin if pin.owner == case.owner else None
    recorded = lookup_run(db, case.generation)
    if recorded is None or case.recorded_run not in (None, recorded.id):
        return None
    return recorded


def report_unpinned(
    db: sqlite3.Connection, case: Case, finding: ProcessFinding | None, at: int
) -> Case:
    if case.lifetime is not None:
        return unpinned_followup(db, case, at)
    owner = finding["process"]["current_owner"] if finding is not None else None
    if owner is not None:
        check_at = at + OWNER_RECHECK if case.disposition != "unresolved" else None
        return status(db, case, "owner_live", "sampled_owner_live", at, recheck=check_at)
    return status(db, case, "unresolved", "owned_lifetime_unverified", at)


def unpinned_followup(db: sqlite3.Connection, case: Case, at: int) -> Case:
    life = case.lifetime
    if rebooted(case.boot):
        return status(db, case, "boot_changed", "boot_changed", at)
    if life is not None and check(life) == "gone":
        return observed_exit(db, case, at)
    return retry(db, case, "owned_lifetime_unverified", at)


def rebooted(expected: str) -> bool:
    try:
        boot = boot_identity()
    except (OSError, ValueError):
        return False
    return bool(boot) and boot != expected


def observed_exit(db: sqlite3.Connection, case: Case, at: int) -> Case:
    if case.phase in {"term_intent", "kill_intent"}:
        reason = "exit_after_uncertain_delivery"
    elif any(
        row["event"] in {"term_result", "kill_result"} and row["value"] == "sent"
        for row in store.events(db, case.id)
    ):
        reason = "exit_after_signal_request"
    else:
        reason = "exit_without_accepted_signal"
    return status(db, case, "exited", reason, at)


def advance_origin(
    db: sqlite3.Connection,
    case: Case,
    finding: ProcessFinding | None,
    origin: Origin,
    invocation: Follow,
) -> Case:
    at = invocation.at
    life = origin.lifetime
    if rebooted(life.boot):
        return status(db, case, "boot_changed", "boot_changed", at)
    observed = check(life)
    if observed == "gone":
        return observed_exit(db, case, at)
    if observed != "live":
        return retry(db, case, "lifetime_unverified", at)
    if finding is None:
        return after_finding_closed(db, case, at)
    return verify_eligible(db, case, finding, origin, invocation)


def action_wait(
    db: sqlite3.Connection, case: Case, clocks: tuple[float, float] | None, at: int
) -> Case | None:
    if case.phase == "observing":
        return None
    if clocks is None:
        return retry(db, case, "awake_clock_unverified", at)
    elapsed, awake = clocks
    delay = TERM_GRACE if case.phase == "term_sent" else RETRY_DELAY
    if case.phase_elapsed is None or case.phase_awake is None:
        case = replace(case, phase_elapsed=elapsed, phase_awake=awake)
        remaining = delay
    elif elapsed < case.phase_elapsed or awake < case.phase_awake:
        return retry(db, case, "awake_clock_unverified", at)
    else:
        remaining = math.ceil(max(case.phase_elapsed - elapsed, case.phase_awake - awake) + delay)
    if remaining <= 0:
        return None
    return status(
        db,
        replace(case, rechecks=0),
        "waiting",
        "awaiting_lifetime_recheck",
        at,
        recheck=at + remaining,
    )


def after_finding_closed(db: sqlite3.Connection, case: Case, at: int) -> Case:
    if case.phase == "observing":
        return status(db, case, "unresolved", "sustained_cpu_unverified", at)
    if (pending := action_wait(db, case, read_clocks(), at)) is not None:
        return pending
    return status(db, case, "survived", "sustained_cpu_unverified", at)


def verify_eligible(
    db: sqlite3.Connection,
    case: Case,
    finding: ProcessFinding,
    origin: Origin,
    invocation: Follow,
) -> Case:
    at = invocation.at
    item = finding["process"]
    known = item["current_owner"] or item["historical_owner"]
    owner = owner_key(known) if known is not None else None
    if owner is not None and (
        (isinstance(origin, Pin) and owner != origin.owner)
        or (
            isinstance(origin, RecordedRun)
            and (owner[0], owner[2]) != (origin.launch[0], origin.launch[2])
        )
    ):
        return blocked(db, case, Verification("adopted", at, finding["elapsed"], owner=owner), at)
    if (prior := store.previous_action(db, case)) is not None:
        return status(db, case, "unresolved", f"lifetime_action_recorded:{prior}", at)

    def ancestor(generation: Generation) -> Pin | None:
        if store.claimant(db, generation) is not None:
            return None
        return store.pinned(db, generation)

    observation = (
        verify(origin, invocation.launches, invocation.bindings, ancestor)
        if isinstance(origin, Pin)
        else verify_run(origin, invocation.launches, invocation.bindings)
    )
    if (
        isinstance(origin, RecordedRun)
        and owner is not None
        and observation.reason in {"owner_live", "owner_absent"}
        and observation.owner != owner
    ):
        return blocked(db, case, Verification("adopted", at, finding["elapsed"], owner=owner), at)
    return use_verification(db, case, finding, observation, invocation)


def use_verification(
    db: sqlite3.Connection,
    case: Case,
    finding: ProcessFinding,
    observation: Verification,
    invocation: Follow,
) -> Case:
    at = invocation.at
    if observation.reason != "owner_absent" or observation.end_evidence is None:
        return blocked(db, case, observation, at)
    if issue := frame_issue(finding, observation.elapsed, observation.awake):
        return retry(db, clear_absence(case), issue, at)
    if (
        case.absent_elapsed is None
        or case.absent_elapsed > observation.elapsed
        or case.end_evidence != observation.end_evidence
    ):
        case = replace(
            case,
            owner=observation.owner or case.owner,
            absent_at=observation.at,
            absent_elapsed=observation.elapsed,
            end_evidence=observation.end_evidence,
        )
        with store.transaction(db):
            store.save(db, case)
            store.event(db, case, observation.at, "owner_absence", observation.end_evidence)
    if (delay := grace_remaining(case, finding)) > 0:
        return status(
            db,
            replace(case, rechecks=0),
            "waiting",
            "owner_adoption_grace",
            at,
            recheck=at + delay,
        )
    return decide_action(db, case, observation, invocation)


def clear_absence(case: Case) -> Case:
    return replace(case, absent_at=None, absent_elapsed=None, end_evidence=None)


def blocked(db: sqlite3.Connection, case: Case, observation: Verification, at: int) -> Case:
    cleared = clear_absence(case)
    if observation.reason == "adopted" and observation.owner is not None:
        with store.transaction(db):
            store.claim(db, case.generation, observation.owner, observation.at)
        return status(db, cleared, "adopted", "current_fleet_owner", at)
    if observation.reason in {"boot_changed", "protected_process", "protected_ancestor"}:
        new_status = "boot_changed" if observation.reason == "boot_changed" else "excluded"
        return status(db, cleared, new_status, observation.reason, at)
    if observation.reason == "owner_live":
        check_at = at + OWNER_RECHECK if case.disposition != "unresolved" else None
        return status(
            db,
            replace(cleared, owner=observation.owner or cleared.owner, rechecks=0),
            "owner_live",
            observation.reason,
            at,
            recheck=check_at,
        )
    return retry(db, cleared, observation.reason, at)


def frame_issue(finding: ProcessFinding, elapsed: float, awake: float | None) -> str | None:
    interval = elapsed - finding["elapsed"]
    if not 0 <= interval <= SAMPLE_FRESHNESS:
        return "stale_cpu_reading"
    recorded_awake = finding["awake"]
    if awake is None or recorded_awake is None or awake < recorded_awake:
        return "awake_clock_unverified"
    if interval - (awake - recorded_awake) >= SLEEP_SECONDS:
        return "sleep_since_cpu_reading"
    return None


def grace_remaining(case: Case, finding: ProcessFinding) -> int:
    if case.absent_elapsed is None or finding["min_usage"] < CPU_LINE:
        return CPU_REQUIRED
    absent_from = max(case.absent_elapsed, finding["started_elapsed"])
    return max(
        0,
        math.ceil(
            max(
                CPU_REQUIRED - finding["duration_seconds"],
                ADOPTION_GRACE - (finding["elapsed"] - absent_from),
            )
        ),
    )


def decide_action(
    db: sqlite3.Connection,
    case: Case,
    observation: Verification,
    invocation: Follow,
) -> Case:
    at = invocation.at
    clocks = (observation.elapsed, observation.awake) if observation.awake is not None else None
    if (pending := action_wait(db, case, clocks, at)) is not None:
        return pending
    if case.phase.startswith("kill_"):
        return status(db, case, "survived", f"live_after_{case.phase}", at)
    if case.phase != "term_sent" and case.attempts >= TERM_ATTEMPTS:
        return status(db, case, "survived", f"live_after_{case.phase}", at)
    if invocation.disposition != "exclusive":
        return status(
            db,
            replace(case, rechecks=0),
            "unresolved",
            "exclusive_workload_review_required",
            at,
        )
    if not authorized(invocation):
        return retry(db, case, "action_authorization_unavailable", at)
    return act(db, case, observation, invocation)


def genuine_reference(invocation: Follow, origin: Origin, observation: Verification) -> bool:
    if isinstance(origin, RecordedRun):
        return (
            invocation.evidence == origin.id
            and observation.end_evidence == f"recorded_run_end:{origin.id}"
        )
    return (
        invocation.evidence is not None
        and observation.inventory is not None
        and validate_workload(
            invocation.evidence, origin, observation.inventory, invocation.launches
        )
    )


def read_clocks() -> tuple[float, float] | None:
    try:
        elapsed, awake = boot_clocks()
    except (OSError, ValueError):
        return None
    if not all(math.isfinite(value) and value >= 0 for value in (elapsed, awake)):
        return None
    return elapsed, awake


def current_frame(finding: ProcessFinding) -> tuple[float, float] | str:
    if (clocks := read_clocks()) is None:
        return "awake_clock_unverified"
    return frame_issue(finding, *clocks) or clocks


def recent_cpu_issue(
    case: Case, finding: ProcessFinding, item: ProcessReading, elapsed: float
) -> str | None:
    baselines = [(finding["elapsed"], finding["process"]["cpu_ns"])]
    if case.phase == "term_sent":
        if case.action_elapsed is None or case.action_cpu_ns is None:
            return "recent_cpu_unverified"
        baselines.append((case.action_elapsed, case.action_cpu_ns))
    for start, cpu_ns in baselines:
        interval = elapsed - start
        usage_ns = item.cpu_ns - cpu_ns
        if interval < 0 or usage_ns < 0:
            return "recent_cpu_unverified"
        if interval >= RECENT_CPU_INTERVAL and usage_ns < CPU_LINE * interval * NANOSECOND:
            return "recent_cpu_below_threshold"
    return None


def preflight(
    invocation: Follow, observation: Verification, finding: ProcessFinding
) -> tuple[ProcessReading, tuple[float, float]] | str:
    if (
        not authorized(invocation)
        or observation.inventory is None
        or not observation.inventory.unchanged(invocation.launches, invocation.bindings)
    ):
        return "action_preflight_changed"
    item = final_workload(observation)
    if item is None:
        return "workload_preflight_changed"
    frame = current_frame(finding)
    return frame if isinstance(frame, str) else (item, frame)


def persisted_intent(
    db: sqlite3.Connection, case: Case, observation: Verification, invocation: Follow, name: str
) -> Case:
    intended_at = math.ceil(time.time())
    baseline = observation.workload[0]
    intended = replace(
        case,
        phase=f"{name}_intent",
        phase_at=intended_at,
        phase_elapsed=observation.elapsed,
        phase_awake=observation.awake,
        attempts=case.attempts + 1,
        next_check_at=intended_at + RETRY_DELAY,
        action_elapsed=observation.elapsed,
        action_awake=observation.awake,
        action_cpu_ns=baseline.cpu_ns,
        post_cpu=None,
        post_sampled_at=None,
    )
    with store.transaction(db):
        store.save(db, intended)
        store.event(db, intended, intended_at, "eligibility_verified", invocation.evidence or "")
        store.event(
            db,
            intended,
            intended_at,
            intended.phase,
            f"{case.boot}/{case.pid}/{case.started_us}/{case.uid}/{case.version}",
        )
    return intended


def outcome_status(
    db: sqlite3.Connection, intended: Case, name: str, outcome: str, at: int
) -> Case:
    clocks = read_clocks() if outcome not in {"gone", "gone_before_dispatch"} else None
    phase_elapsed, phase_awake = clocks if clocks is not None else (None, None)
    result = replace(
        intended,
        phase=f"{name}_{outcome}",
        phase_at=math.ceil(time.time()),
        phase_elapsed=phase_elapsed,
        phase_awake=phase_awake,
        rechecks=0,
    )
    with store.transaction(db):
        store.save(db, result)
        store.event(db, result, at, f"{name}_result", outcome)
    if outcome in {"gone", "gone_before_dispatch"}:
        reason = (
            "exit_after_term_before_force_request"
            if name == "kill"
            else "exit_before_signal_request"
        )
        return status(db, result, "exited", reason, at)
    interval = TERM_GRACE if name == "term" and outcome == "sent" else RETRY_DELAY
    return status(
        db,
        result,
        "waiting",
        "awaiting_lifetime_recheck",
        at,
        recheck=math.ceil(time.time()) + interval,
    )


def act(
    db: sqlite3.Connection,
    case: Case,
    observation: Verification,
    invocation: Follow,
) -> Case:
    at = invocation.at
    origin = owned_source(db, case)
    if origin is None or origin.lifetime != case.lifetime:
        return retry(db, case, "owned_lifetime_unverified", at)
    finding = process_finding(invocation.path, case.id)
    if (
        finding is None
        or finding["status"] != "active"
        or (finding["boot"], finding["process"]["pid"], finding["process"]["started_us"])
        != case.generation
        or finding["process"]["uid"] != origin.lifetime.uid
        or grace_remaining(case, finding) > 0
    ):
        return retry(db, case, "cpu_finding_changed", at)
    if issue := frame_issue(finding, observation.elapsed, observation.awake):
        return retry(db, clear_absence(case), issue, at)
    if not genuine_reference(invocation, origin, observation):
        return retry(db, case, "exclusive_workload_evidence_unverified", at)
    if not store.action_room(db):
        return retry(db, case, "case_store_capacity", at)
    return dispatch_action(db, case, observation, invocation, finding)


def dispatch_action(
    db: sqlite3.Connection,
    case: Case,
    observation: Verification,
    invocation: Follow,
    finding: ProcessFinding,
) -> Case:
    at = invocation.at
    life = case.lifetime
    if life is None or not observation.workload:
        return retry(db, case, "workload_preflight_changed", at)
    if isinstance(frame := current_frame(finding), str):
        return retry(db, clear_absence(case), frame, at)
    name = "kill" if case.phase == "term_sent" else "term"
    intended = persisted_intent(db, case, observation, invocation, name)
    checked = preflight(invocation, observation, finding)
    if isinstance(checked, str):
        if checked == "workload_preflight_changed" and check(life) == "gone":
            return outcome_status(db, intended, name, "gone_before_dispatch", at)
        return cancel_action(db, case, name, checked, at)
    item, (elapsed, awake) = checked
    if issue := recent_cpu_issue(case, finding, item, elapsed):
        return cancel_action(db, case, name, issue, at)
    intended = replace(
        intended,
        action_cpu_ns=item.cpu_ns,
        action_elapsed=elapsed,
        action_awake=awake,
    )
    signum = SIGKILL if name == "kill" else SIGTERM
    return outcome_status(db, intended, name, signal_lifetime(life, signum), at)


def cancel_action(db: sqlite3.Connection, case: Case, name: str, reason: str, at: int) -> Case:
    with store.transaction(db):
        store.save(db, case)
        store.event(db, case, at, f"{name}_result", reason)
    return retry(db, clear_absence(case), reason, at)
