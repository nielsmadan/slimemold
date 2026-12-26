import re
import subprocess
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from itertools import pairwise
from typing import Literal

from slimemold._build import Build
from slimemold.events import STATE_DAMAGED
from slimemold.restart_health import RestartEvidence, diagnose
from slimemold.service_policy import StartDecision
from slimemold.store import Entry, Record

SCHEMA = 1
DAY = 24 * 60 * 60
INTERVAL = 300
MAX_RUN = 30 * 60
JOBS = ("clock-tick", "clock-nudge")
LAST_EXIT = re.compile(r"^\s*last exit code = (-?\d+)\s*$", re.MULTILINE)
STATE = re.compile(r"^\s*state = (.+?)\s*$", re.MULTILINE)
IDLE = "not running"


@dataclass
class Run:
    started_at: int
    finished_at: int | None = None
    exit: int | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def message(self) -> str:
        return self.errors[0] if self.errors else f"exit {self.exit}"


def reported_error(body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    if isinstance(body.get("error"), str):
        return str(body["error"])
    if body.get("status") == "error" and isinstance(body.get("reason"), str):
        return str(body["reason"])
    return None


def service_runs(records: Sequence[Record], job: str) -> list[Run]:
    runs: dict[str, Run] = {}
    for entry in (r.entry for r in records):
        if entry.kind == "run-start":
            if entry.body.get("job") == job and entry.body.get("service") is True:
                runs[entry.run_id] = Run(entry.at)
        elif (run := runs.get(entry.run_id)) is not None:
            absorb(run, entry)
    return sorted(runs.values(), key=lambda run: run.started_at)


def absorb(run: Run, entry: Entry) -> None:
    error = reported_error(entry.body)
    if error is not None:
        run.errors.append(error)
    code = entry.body.get("exit")
    if entry.kind == "run-finish" and isinstance(code, int):
        run.finished_at = entry.at
        run.exit = code


@dataclass(frozen=True)
class PauseHold:
    at: int
    job: str
    decision: Literal["paused", "unavailable"]
    reason: str | None


def observed_pause(entry: Entry, now: int) -> PauseHold | None:
    name = entry.body.get("event")
    if (
        entry.kind != "event"
        or name not in ("tick", "nudge")
        or entry.body.get("status") != "paused"
        or entry.body.get("apply") is not True
        or entry.at > now
    ):
        return None
    reason = entry.body.get("reason")
    return PauseHold(
        entry.at,
        f"clock-{name}",
        "paused" if entry.body.get("decision") == "paused" else "unavailable",
        reason if isinstance(reason, str) else None,
    )


def unobserved(observed: Sequence[int], now: int) -> list[int]:
    edge = now - DAY
    earlier = [edge] if any(at < edge for at in observed) else []
    recent = [at for at in observed if edge <= at <= now]
    return [
        due
        for begin, end in pairwise([*earlier, *recent, now])
        for due in range(begin + INTERVAL, end - INTERVAL + 1, INTERVAL)
    ]


def unfinished(job: str, runs: Sequence[Run], now: int) -> list[str]:
    return [
        f"{job}: run started at {run.started_at}: no finish observed"
        for index, run in enumerate(runs)
        if run.exit is None and (index < len(runs) - 1 or now - run.started_at > MAX_RUN)
    ]


def last_success(runs: Sequence[Run]) -> int | None:
    return max(
        (run.finished_at for run in runs if run.exit == 0 and run.finished_at is not None),
        default=None,
    )


def verdict(runs: Sequence[Run], now: int, launchd_exit: int | None) -> str | None:
    if not runs:
        return "no run recorded"
    success = last_success(runs)
    if success is None:
        return "no successful run recorded"
    if now - success > 2 * INTERVAL:
        return f"no successful run for {now - success} seconds"
    if launchd_exit not in (None, 0):
        return f"launchd reports exit {launchd_exit}"
    return None


def job_health(
    job: str, runs: Sequence[Run], pauses: Sequence[int], now: int, launchd_exit: int | None
) -> dict[str, object]:
    failed = sorted(
        (run for run in runs if run.exit not in (None, 0) and run.finished_at is not None),
        key=lambda run: run.finished_at or 0,
    )
    reason = verdict(runs, now, launchd_exit)
    return {
        "name": job,
        "expected_interval_secs": INTERVAL,
        "last_run_at": runs[-1].started_at if runs else None,
        "last_success_at": last_success(runs),
        "last_error": {"at": failed[-1].finished_at, "message": failed[-1].message}
        if failed
        else None,
        "launchd_last_exit": launchd_exit,
        "failed_runs": [
            {"started_at": run.started_at, "exit": run.exit}
            for run in failed
            if (run.finished_at or 0) >= now - DAY
        ],
        "missed_slots": [],
        "unobserved_slots": unobserved(sorted([*(run.started_at for run in runs), *pauses]), now),
        "healthy": reason is None,
        "reason": reason,
    }


@dataclass(frozen=True)
class Launchd:
    exit: int | None
    state: str | None = IDLE
    warning: str | None = None


def launchd_state(label: str, uid: int) -> Launchd:
    try:
        result = subprocess.run(
            ["/bin/launchctl", "print", f"gui/{uid}/{label}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Launchd(None, warning=f"launchd evidence unavailable: {exc}")
    found = LAST_EXIT.search(result.stdout)
    if result.returncode != 0 or found is None:
        return Launchd(None, warning=f"launchd evidence unavailable: no last exit code for {label}")
    state = STATE.search(result.stdout)
    return Launchd(int(found.group(1)), state.group(1) if state else None)


def correlated(
    launchd: Launchd, runs: dict[str, list[Run]], last_pause: int | None
) -> tuple[int | None, str | None]:
    if launchd.warning is not None or launchd.exit is None:
        return None, launchd.warning
    ticks = runs["clock-tick"]
    if ticks and last_pause is not None and last_pause >= ticks[-1].started_at:
        return (
            None,
            "launchd evidence withheld: a pause was observed since the latest clock-tick run",
        )
    recorded = [run for group in runs.values() for run in group]
    settled = (
        all(run.exit is not None for run in recorded if run.started_at >= ticks[-1].started_at)
        if ticks
        else False
    )
    if launchd.state != IDLE or not settled:
        return None, "launchd evidence withheld: it cannot be matched to the latest clock-tick run"
    if launchd.exit != ticks[-1].exit:
        return None, (
            f"launchd evidence withheld: exit {launchd.exit} does not match the latest"
            f" clock-tick run (exit {ticks[-1].exit})"
        )
    return launchd.exit, None


@dataclass(frozen=True)
class Observations:
    records: Sequence[Record]
    launchd: Launchd
    warnings: Sequence[str] = ()
    restarts: RestartEvidence = field(default_factory=RestartEvidence)
    start_decision: StartDecision | None = None


def stopped_state_warnings(records: Sequence[Record], now: int) -> list[str]:
    jobs: dict[str, str] = {}
    latest: dict[str, str] = {}
    for row in records:
        entry = row.entry
        if entry.kind == "run-start" and isinstance(entry.body.get("job"), str):
            jobs[entry.run_id] = str(entry.body["job"])
        elif entry.kind == "run-finish" and entry.run_id in jobs:
            latest[jobs[entry.run_id]] = entry.run_id
    active = set(latest.values())
    found: dict[str, str] = {}
    for row in records:
        body = row.entry.body
        if (
            row.entry.kind == "event"
            and body.get("event") == STATE_DAMAGED
            and body.get("rule") == "stop"
            and isinstance(body.get("file"), str)
            and isinstance(body.get("reason"), str)
            and (
                row.entry.run_id in active
                or (row.entry.run_id not in jobs and row.entry.at >= now - 2 * INTERVAL)
            )
        ):
            found[str(body["file"])] = (
                f"{body['file']} is damaged ({body['reason']}); its round stopped"
            )
    return [found[name] for name in sorted(found)]


def document(observed: Observations, now: int, build: Build) -> dict[str, object]:
    runs = {job: service_runs(observed.records, job) for job in JOBS}
    holds = [
        hold for row in observed.records if (hold := observed_pause(row.entry, now)) is not None
    ]
    recent_holds = [hold for hold in holds if hold.at >= now - DAY]
    last_pause = max(reversed(recent_holds), key=lambda hold: hold.at, default=None)
    evidence, withheld = correlated(observed.launchd, runs, last_pause.at if last_pause else None)
    warnings = [
        *observed.warnings,
        *([withheld] if withheld else []),
        *stopped_state_warnings(observed.records, now),
    ]
    jobs = []
    for job in JOBS:
        warnings.extend(unfinished(job, runs[job], now))
        pauses = [hold.at for hold in recent_holds if hold.job == job]
        jobs.append(
            job_health(job, runs[job], pauses, now, evidence if job == "clock-tick" else None)
        )
    restart_health = diagnose(
        observed.restarts, [hold.at for hold in holds], observed.start_decision
    )
    misses = restart_health.misses
    return {
        "schema_version": SCHEMA,
        "version": build.version,
        "commit": build.commit,
        "generated_at": now,
        "status": "ok",
        "warnings": [*warnings, *restart_health.warnings],
        "latest_pause": asdict(last_pause) if last_pause else None,
        "jobs": jobs,
        "restart_misses": [asdict(miss) for miss in misses] if misses is not None else None,
    }


def unreadable(now: int, build: Build, message: str) -> dict[str, object]:
    return {
        "schema_version": SCHEMA,
        "version": build.version,
        "commit": build.commit,
        "generated_at": now,
        "status": "error",
        "warnings": [],
        "error": {"code": "store_unreadable", "message": message},
    }
