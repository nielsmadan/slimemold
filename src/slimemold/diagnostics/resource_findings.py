from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Literal, NotRequired, TypedDict, cast
from uuid import uuid4

from slimemold.diagnostics.resource_policy import DiskRow, warning_unknown

CPU_LINE = 0.8
CPU_SECONDS = 600
PRESSURE_SECONDS = 300
COUNTER_SECONDS = 300
COUNTER_LINE = 0.8
GAP_SECONDS = 150
DISK_HOLD_SECONDS = 15 * 60
SLEEP_SECONDS = 1
TOP_PROCESSES = 8
INCOMPLETE_INVENTORY = {"process_inventory_partial", "process_inventory_unavailable"}
CPU_KINDS = {"process_cpu", "session_cpu"}
SUSTAIN_SECONDS = {
    "process_cpu": CPU_SECONDS,
    "session_cpu": CPU_SECONDS,
    "memory_pressure": PRESSURE_SECONDS,
    "counter": COUNTER_SECONDS,
}

type Owner = tuple[str, str, str]
type Subject = tuple[str, ...]
type Continuity = Literal["first", "continuous", "gap", "sleep", "boot_change"]
type Status = Literal["pending", "active", "resolved", "unknown"]


class OwnerRow(TypedDict):
    agent: str
    session: str
    launch: str
    verified_at: int


class ProcessRow(TypedDict):
    pid: int
    parent: int
    started_us: int
    uid: int
    name: str
    cpu_ns: int
    rss_bytes: int
    current_owner: OwnerRow | None
    historical_owner: OwnerRow | None


class CounterRow(TypedDict):
    observed: int
    ceiling: int


class MemoryProcessRow(TypedDict):
    pid: int
    name: str
    footprint_bytes: int
    compressed_bytes: int | None


class Reading(TypedDict):
    boot: str
    at: int
    elapsed: float
    awake: float | None
    pressure: str
    counters: dict[str, CounterRow]
    issues: list[str]
    ownership_issues: list[str]
    compressed_bytes: int | None
    swap_used_bytes: int | None
    process_count: int
    process_inventory_complete: bool
    complete_uid: int | None
    continuity: Continuity
    processes: list[ProcessRow]
    memory_processes: NotRequired[list[MemoryProcessRow]]
    disk: NotRequired[DiskRow]


class ProcessFinding(TypedDict):
    id: str
    kind: Literal["process_cpu"]
    status: Status
    boot: str
    started_at: int
    started_elapsed: float
    at: int
    elapsed: float
    awake: float | None
    duration_seconds: float
    process: ProcessRow
    usage: float
    min_usage: float
    max_usage: float
    owner_end_verified: Literal[False]
    process_exit_verified: Literal[False]


@dataclass(frozen=True)
class Snapshot:
    reading: Reading
    processes: dict[int, ProcessRow]


@dataclass(frozen=True)
class Measurement:
    high: bool
    details: dict[str, object]
    usage: float | None = None
    immediate: bool = False
    sustain_seconds: int | None = None
    undetermined: bool = False


@dataclass(frozen=True)
class Window:
    id: str
    boot: str
    started_at: int
    started_elapsed: float
    at: int
    elapsed: float
    awake: float | None
    duration_seconds: float
    status: Status
    min_usage: float | None
    max_usage: float | None
    details: dict[str, object]
    recovering: bool = False

    def document(self, kind: str) -> dict[str, object]:
        return {
            "id": self.id,
            "kind": kind,
            "boot": self.boot,
            "at": self.at,
            "elapsed": self.elapsed,
            "awake": self.awake,
            "started_at": self.started_at,
            "started_elapsed": self.started_elapsed,
            "duration_seconds": self.duration_seconds,
            "status": self.status,
            "min_usage": self.min_usage,
            "max_usage": self.max_usage,
            "recovering": self.recovering,
            "owner_end_verified": False,
            "process_exit_verified": False,
            **self.details,
        }


def continuity(
    previous: Reading | None, boot: str, elapsed: float, awake: float | None
) -> Continuity:
    if previous is None:
        return "first"
    if previous["boot"] != boot:
        return "boot_change"
    interval = elapsed - previous["elapsed"]
    previous_awake = previous["awake"]
    if awake is not None and previous_awake is not None:
        awake_interval = awake - previous_awake
        if awake_interval < 0:
            return "gap"
        if interval - awake_interval >= SLEEP_SECONDS:
            return "sleep"
    return "continuous" if 0 < interval < GAP_SECONDS else "gap"


def owner_key(owner: OwnerRow) -> Owner:
    return owner["agent"], owner["session"], owner["launch"]


def process_key(process: ProcessRow) -> Subject:
    return "process_cpu", str(process["pid"]), str(process["started_us"])


def covers_uid(reading: Reading, uid: int) -> bool:
    return reading["process_inventory_complete"] or (uid >= 0 and reading["complete_uid"] == uid)


def rates(previous: Snapshot, current: Snapshot) -> list[tuple[ProcessRow, ProcessRow, float]]:
    interval_ns = (current.reading["elapsed"] - previous.reading["elapsed"]) * 1_000_000_000
    return [
        (before, after, (after["cpu_ns"] - before["cpu_ns"]) / interval_ns)
        for pid, after in current.processes.items()
        if (before := previous.processes.get(pid)) is not None
        and before["started_us"] == after["started_us"]
        and before["cpu_ns"] <= after["cpu_ns"]
    ]


def sessions(snapshot: Snapshot) -> dict[Owner, set[Subject]]:
    members: dict[Owner, set[Subject]] = defaultdict(set)
    for process in snapshot.processes.values():
        if (owner := process["current_owner"]) is not None:
            members[owner_key(owner)].add(process_key(process))
    return members


def session_rates(
    previous: Snapshot,
    current: Snapshot,
    process_rates: list[tuple[ProcessRow, ProcessRow, float]],
) -> dict[Subject, Measurement]:
    grouped: dict[Owner, list[tuple[ProcessRow, float]]] = defaultdict(list)
    for before, after, usage in process_rates:
        prior_owner, owner = before["current_owner"], after["current_owner"]
        if (
            prior_owner is not None
            and owner is not None
            and owner_key(prior_owner) == owner_key(owner)
        ):
            grouped[owner_key(owner)].append((after, usage))
    if not grouped:
        return {}
    old_members, new_members = sessions(previous), sessions(current)
    result: dict[Subject, Measurement] = {}
    for binding, workers in grouped.items():
        usage = sum(value for _, value in workers)
        high = usage >= CPU_LINE
        if not high and not known_session_rate(
            previous, current, old_members[binding], new_members[binding], workers
        ):
            continue
        ranked = sorted(workers, key=lambda worker: (-worker[1], worker[0]["pid"]))[:TOP_PROCESSES]
        result[("session_cpu", *binding)] = Measurement(
            high,
            {
                "owner": ranked[0][0]["current_owner"],
                "processes": [process for process, _ in ranked],
                "worker_count": len(workers),
                "usage": usage,
                "usage_is_lower_bound": True,
            },
            usage,
        )
    return result


def known_session_rate(
    previous: Snapshot,
    current: Snapshot,
    previous_members: set[Subject],
    current_members: set[Subject],
    workers: list[tuple[ProcessRow, float]],
) -> bool:
    return (
        previous_members == current_members
        and len(workers) == len(current_members)
        and not previous.reading["ownership_issues"]
        and not current.reading["ownership_issues"]
        and all(
            covers_uid(previous.reading, process["uid"])
            and covers_uid(current.reading, process["uid"])
            for process, _ in workers
        )
    )


def machine_measurements(previous: Reading | None, current: Reading) -> dict[Subject, Measurement]:
    result: dict[Subject, Measurement] = {}
    for key, counter in current["counters"].items():
        if counter["observed"] >= 0 and counter["ceiling"] > 0:
            usage = counter["observed"] / counter["ceiling"]
            result[("counter", key)] = Measurement(
                usage >= COUNTER_LINE, {"counter": key, **counter, "usage": usage}, usage
            )
    pressure = current["pressure"]
    if pressure in ("normal", "warning", "critical"):
        details: dict[str, object] = {
            "pressure": pressure,
            "compressed_bytes": current["compressed_bytes"],
            "swap_used_bytes": current["swap_used_bytes"],
            "processes": current["processes"],
        }
        if memory_processes := current.get("memory_processes"):
            details["memory_processes"] = memory_processes
        if "memory_processes_unavailable" in current["issues"]:
            details["memory_processes_unavailable"] = True
        result[("memory_pressure",)] = Measurement(
            pressure != "normal",
            details,
            immediate=pressure == "critical"
            and previous is not None
            and previous["pressure"] == "critical",
        )
    disk = current.get("disk")
    if disk is not None and (thresholds := disk.get("thresholds")) is not None:
        severity = disk["severity"]
        result[("disk", disk["path"])] = Measurement(
            severity is not None,
            {**disk, "breach": {"severity": severity, "reason": disk["reason"]}}
            if severity is not None
            else dict(disk),
            immediate=severity == "critical",
            sustain_seconds=thresholds["window_seconds"],
            undetermined=warning_unknown(disk),
        )
    return result


def measurements(
    previous: Snapshot | None, current: Snapshot, windows: dict[Subject, Window]
) -> dict[Subject, Measurement]:
    machine = machine_measurements(previous.reading if previous else None, current.reading)
    if previous is None:
        return machine
    process_rates = rates(previous, current)
    individual = {
        process_key(process): Measurement(
            usage >= CPU_LINE, {"process": process, "usage": usage}, usage
        )
        for _, process, usage in process_rates
        if usage >= CPU_LINE or process_key(process) in windows
    }
    return {**machine, **individual, **session_rates(previous, current, process_rates)}


def usage_bound(prior: float | None, now: float | None, *, lower: bool) -> float | None:
    if prior is None or now is None:
        return now
    return min(prior, now) if lower else max(prior, now)


def _is_available_low(details: Mapping[str, object]) -> bool:
    breach = details.get("breach")
    return isinstance(breach, dict) and breach.get("reason") == "available_low"


def carried_details(
    measurement: Measurement, prior: Window | None, now: Reading
) -> dict[str, object]:
    before = prior.details if prior is not None else {}
    details: dict[str, object] = {
        **{key: before[key] for key in ("breach", "critical_since") if key in before},
        **measurement.details,
    }
    if (
        before.get("breached_available") is True
        or _is_available_low(before)
        or _is_available_low(measurement.details)
    ):
        details["breached_available"] = True
    if details.get("severity") == "critical" and before.get("severity") != "critical":
        details["critical_since"] = now["at"]
    return details


def breached_available(prior: Window) -> bool:
    return prior.details.get("breached_available") is True or _is_available_low(prior.details)


def holds_disk(prior: Window, observed: Measurement | None, now: Reading) -> bool:
    if now["elapsed"] - prior.elapsed > DISK_HOLD_SECONDS:
        return False
    if observed is None:
        return now.get("disk") is None
    return observed.undetermined and breached_available(prior)


def track(
    kind: str, measurement: Measurement, prior: Window | None, now: Reading, start: Reading
) -> Window:
    streak = prior if prior is not None and not prior.recovering else None
    started_at = streak.started_at if streak else start["at"]
    started_elapsed = streak.started_elapsed if streak else start["elapsed"]
    duration = now["elapsed"] - started_elapsed
    line = measurement.sustain_seconds or SUSTAIN_SECONDS[kind]
    active = (
        duration >= line
        or measurement.immediate
        or (prior is not None and prior.status == "active")
    )
    return Window(
        prior.id if prior else f"resource-{uuid4().hex}",
        now["boot"],
        started_at,
        started_elapsed,
        now["at"],
        now["elapsed"],
        now["awake"],
        duration,
        "active" if active else "pending",
        usage_bound(streak.min_usage if streak else None, measurement.usage, lower=True),
        usage_bound(streak.max_usage if streak else None, measurement.usage, lower=False),
        carried_details(measurement, prior, now),
    )


def ended(kind: str, prior: Window, now: Reading, status: Status, reason: str) -> dict[str, object]:
    return {
        **prior.document(kind),
        "status": status,
        "reason": reason,
        "closed_at": now["at"],
        "recovering": False,
    }


def process_absence(prior: Window, current: Snapshot) -> str | None:
    process = cast(ProcessRow, prior.details["process"])
    present = current.processes.get(process["pid"])
    if present is not None and present["started_us"] != process["started_us"]:
        return "generation_changed"
    if present is not None:
        return None
    if current.reading["process_inventory_complete"]:
        return "process_absent"
    if covers_uid(current.reading, process["uid"]):
        return "process_absent_from_uid"
    return None


def advance(
    previous: Snapshot | None, current: Snapshot, windows: dict[Subject, Window]
) -> tuple[dict[Subject, Window], list[dict[str, object]]]:
    now = current.reading
    comparable = previous if now["continuity"] == "continuous" else None
    available = measurements(comparable, current, windows)
    open_windows: dict[Subject, Window] = {}
    closed: list[dict[str, object]] = []
    for subject in sorted(available.keys() | windows.keys()):
        kind = subject[0]
        prior = windows.get(subject)
        if comparable is None and prior is not None:
            if prior.status == "active":
                closed.append(ended(kind, prior, now, "unknown", now["continuity"]))
            prior = None
        observed = available.get(subject)
        if observed is not None and observed.high:
            start = comparable.reading if kind in CPU_KINDS and comparable else now
            open_windows[subject] = track(kind, observed, prior, now, start)
        elif prior is not None and kind == "disk" and holds_disk(prior, observed, now):
            open_windows[subject] = prior
        elif prior is not None and prior.status == "active":
            keep, finish = follow_up(kind, prior, observed, current)
            if keep is not None:
                open_windows[subject] = keep
            if finish is not None:
                closed.append(finish)
    return open_windows, closed


def follow_up(
    kind: str, prior: Window, observed: Measurement | None, current: Snapshot
) -> tuple[Window | None, dict[str, object] | None]:
    now = current.reading
    if observed is not None and observed.undetermined and breached_available(prior):
        observed = None
    if observed is None:
        absence = process_absence(prior, current) if kind == "process_cpu" else None
        if absence:
            return None, ended(kind, prior, now, "resolved", absence)
        return None, ended(kind, prior, now, "unknown", "reading_unavailable")
    if kind in CPU_KINDS:
        return None, {
            **ended(kind, prior, now, "resolved", "below_threshold"),
            "closing_usage": observed.usage,
        }
    healthy = replace(
        prior,
        at=now["at"],
        elapsed=now["elapsed"],
        awake=now["awake"],
        details=carried_details(observed, prior, now),
        recovering=True,
    )
    if prior.recovering:
        return None, ended(kind, healthy, now, "resolved", "healthy_readings")
    return healthy, None
