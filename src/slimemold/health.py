import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import pairwise

from slimemold.store import Entry, Record

SCHEMA = 1
DAY = 24 * 60 * 60
INTERVAL = 300
MAX_RUN = 30 * 60
JOBS = ("clock-tick", "clock-nudge")
LAST_EXIT = re.compile(r"^\s*last exit code = (-?\d+)\s*$", re.MULTILINE)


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


def missed(starts: Sequence[int], now: int) -> list[int]:
    return [
        due
        for begin, end in pairwise([*starts, now])
        for due in range(begin + INTERVAL, end - INTERVAL + 1, INTERVAL)
    ]


def unfinished(job: str, runs: Sequence[Run], now: int) -> list[str]:
    return [
        f"{job}: run started at {run.started_at}: no finish observed"
        for index, run in enumerate(runs)
        if run.exit is None and (index < len(runs) - 1 or now - run.started_at > MAX_RUN)
    ]


def verdict(runs: Sequence[Run], now: int, launchd_exit: int | None) -> str | None:
    if not runs:
        return "no run recorded in the last 24 hours"
    successes = [run.finished_at for run in runs if run.exit == 0 and run.finished_at is not None]
    if not successes:
        return "no successful run in the last 24 hours"
    if now - successes[-1] > 2 * INTERVAL:
        return f"no successful run for {now - successes[-1]} seconds"
    if launchd_exit not in (None, 0):
        return f"launchd reports exit {launchd_exit}"
    return None


def job_health(
    job: str, runs: Sequence[Run], now: int, launchd_exit: int | None
) -> dict[str, object]:
    failed = [run for run in runs if run.exit not in (None, 0)]
    successes = [run.finished_at for run in runs if run.exit == 0]
    reason = verdict(runs, now, launchd_exit)
    return {
        "name": job,
        "expected_interval_secs": INTERVAL,
        "last_run_at": runs[-1].started_at if runs else None,
        "last_success_at": successes[-1] if successes else None,
        "last_error": {"at": failed[-1].finished_at, "message": failed[-1].message}
        if failed
        else None,
        "launchd_last_exit": launchd_exit,
        "failed_runs": [{"started_at": run.started_at, "exit": run.exit} for run in failed],
        "missed_slots": missed([run.started_at for run in runs], now) if runs else [],
        "healthy": reason is None,
        "reason": reason,
    }


@dataclass(frozen=True)
class Launchd:
    exit: int | None
    warning: str | None = None


def launchd_exit(label: str | None, uid: int) -> Launchd:
    if label is None:
        return Launchd(None, "launchd evidence unavailable: no --launchd-label given")
    try:
        result = subprocess.run(
            ["/bin/launchctl", "print", f"gui/{uid}/{label}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Launchd(None, f"launchd evidence unavailable: {exc}")
    found = LAST_EXIT.search(result.stdout)
    if result.returncode != 0 or found is None:
        return Launchd(None, f"launchd evidence unavailable: no last exit code for {label}")
    return Launchd(int(found.group(1)))


def document(
    records: Sequence[Record], now: int, version: str, launchd: Launchd, noted: Sequence[str]
) -> dict[str, object]:
    warnings = [*noted, *([launchd.warning] if launchd.warning else [])]
    jobs = []
    for job in JOBS:
        runs = service_runs(records, job)
        evidence = launchd.exit if job == "clock-tick" else None
        if evidence is not None and runs and runs[-1].exit is None:
            evidence = None
            warnings.append("launchd evidence withheld: the latest clock-tick run has not finished")
        warnings.extend(unfinished(job, runs, now))
        jobs.append(job_health(job, runs, now, evidence))
    return {
        "schema_version": SCHEMA,
        "version": version,
        "generated_at": now,
        "status": "ok",
        "warnings": warnings,
        "jobs": jobs,
    }


def unreadable(now: int, version: str, message: str) -> dict[str, object]:
    return {
        "schema_version": SCHEMA,
        "version": version,
        "generated_at": now,
        "status": "error",
        "warnings": [],
        "error": {"code": "store_unreadable", "message": message},
    }
