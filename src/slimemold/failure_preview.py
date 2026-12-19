import hashlib
import json
import os
import sqlite3
import stat
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from slimemold import attempt_accept, attempt_finish, store
from slimemold.attempt_snapshot import inventory, snapshot_query
from slimemold.dispatch import NAME, checked_id
from slimemold.health import JOBS, observed_pause
from slimemold.journal import STAMP, Intent, issued
from slimemold.layout import valid_name
from slimemold.leftover_sessions import STORE_LIMIT, FileVersion, StoreVersion, companion, version
from slimemold.restart_health import due_time, read_record, recorded_fired
from slimemold.schedule import WINDOW, recovery_deadline
from slimemold.service_policy import StartDecision

FRESH = 300
DAY = 86400
PROJECT = "clock-diagnosis"
DOCUMENT_LIMIT = 1024 * 1024
ROW_LIMIT = 10000


@dataclass(frozen=True)
class Evidence:
    state: Literal["failure", "held", "unknown"]
    detail: str
    source: str


def task_key(kind: str, name: str) -> str:
    return "failure-" + hashlib.sha256(f"{kind}\0{name}".encode()).hexdigest()[:56]


def history_source(path: Path) -> StoreVersion | None:
    def regular(candidate: Path) -> FileVersion | None:
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("history file is not regular")
        return version(info)

    database, wal, journal, shm = (
        regular(p)
        for p in (
            path,
            companion(path, "-wal"),
            companion(path, "-journal"),
            companion(path, "-shm"),
        )
    )
    if database is None:
        if wal or journal or shm:
            raise ValueError("orphaned history sidecar")
        return None
    if journal and journal.size:
        raise ValueError("history needs journal recovery")
    if database.size + (wal.size if wal else 0) > STORE_LIMIT:
        raise ValueError("history exceeds the snapshot size limit")
    return database, wal, journal


def history_records(path: Path, where: str, values: tuple[int | str, ...]) -> list[store.Entry]:
    def read(db: sqlite3.Connection | None) -> list[store.Entry]:
        if db is None or db.execute("PRAGMA user_version").fetchone() != (store.SCHEMA,):
            raise ValueError("history is missing or has an unsupported schema")
        if db.execute("SELECT type FROM sqlite_schema WHERE name='events'").fetchone() != (
            "table",
        ):
            raise ValueError("history events table is unavailable")
        rows = db.execute(
            f"{store.SELECT} WHERE {where} LIMIT ?", (*values, ROW_LIMIT + 1)
        ).fetchall()
        if len(rows) > ROW_LIMIT:
            raise ValueError("history evidence exceeds the row limit")
        for row in rows:
            json.loads(row[5], object_pairs_hook=unique_fields)
        return [store.decode(row) for row in rows]

    return snapshot_query(path, read, source_reader=history_source)[1]


def read_document(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("document is not a regular file")
        raw = stream.read(DOCUMENT_LIMIT + 1)
    if len(raw) > DOCUMENT_LIMIT:
        raise ValueError("document exceeds the size limit")
    return raw.decode("utf-8")


def run_evidence(path: Path, name: str, now: int) -> Evidence:
    source = f"{path}#run_id={name}"
    rows = history_records(path, "run_id = ? ORDER BY seq", (name,))
    starts = [r for r in rows if r.kind == "run-start"]
    ends = [r for r in rows if r.kind == "run-finish"]
    if len(starts) != 1 or len(ends) != 1:
        return Evidence("unknown", "run history is missing or contradictory", source)
    start, end = starts[0], ends[0]
    if (
        start.body.get("job") not in (*JOBS, "clock-poll")
        or start.body.get("service") is not True
        or rows.index(start) >= rows.index(end)
        or start.at > end.at
        or end.at > now
        or now - end.at > DAY
    ):
        return Evidence(
            "unknown", "run evidence is stale or does not identify a service run", source
        )
    if end.body["exit"] == 0:
        return Evidence("unknown", "the named run did not fail", source)
    return Evidence("failure", f"{start.body['job']} exited {end.body['exit']}", source)


def restart_evidence(root: Path, history: Path, name: str, now: int) -> Evidence:  # noqa: PLR0911
    source = f"{root / 'pending' / name}"
    agent, _, stamp = name.rpartition("__")
    if not valid_name(agent) or STAMP.fullmatch(stamp) is None:
        return Evidence("unknown", "invalid restart identity", source)
    due = due_time(stamp.removesuffix(".json"))
    deadline = recovery_deadline(due // 60)
    raw = read_record(root / "pending" / name)
    json.loads(raw, object_pairs_hook=unique_fields)
    intent = Intent.decode(raw, root / "pending" / name)
    if not issued(intent):
        return Evidence("unknown", "restart was not confirmed issued", source)
    if recorded_fired(root / "fired" / name, due // 60):
        return Evidence("unknown", "restart has a fired record", source)
    if now < due - WINDOW * 60 or now - deadline > DAY:
        return Evidence("unknown", "restart evidence is outside its observation window", source)
    rows = history_records(
        history, "at >= ? AND at <= ? ORDER BY seq", (due - WINDOW * 60, min(now, deadline))
    )
    if any(observed_pause(row, now) for row in rows):
        return Evidence("held", "clock hold observed during restart", source)
    if now < deadline:
        return Evidence("held", "restart recovery is still in progress", source)
    return Evidence("failure", "issued restart remains unconfirmed after its deadline", source)


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate document fields")
    return fields


def document_evidence(path: Path, kind: str, name: str, now: int, version: str) -> Evidence:  # noqa: PLR0911
    source = f"{path}#{name}"
    check_name, separator, stamp = name.rpartition("@")
    if (
        not separator
        or not stamp.isascii()
        or not stamp.isdecimal()
        or str(int(stamp)) != stamp
        or not check_name
    ):
        return Evidence("unknown", "document identity needs name@timestamp", source)
    data = json.loads(read_document(path), object_pairs_hook=unique_fields)
    if (
        not isinstance(data, dict)
        or type(data.get("schema_version")) is not int
        or data.get("schema_version") != 1
        or data.get("version") != version
        or type(data.get("generated_at")) is not int
        or data.get("generated_at") != int(stamp)
        or not 0 <= now - data["generated_at"] <= FRESH
    ):
        return Evidence("unknown", "document is stale or incompatible", source)
    if kind == "health":
        jobs = data.get("jobs")
        if data.get("status", "ok") != "ok" or not isinstance(jobs, list):
            return Evidence("unknown", "health document unavailable", source)
        matches = [j for j in jobs if isinstance(j, dict) and j.get("name") == check_name]
        if len(matches) != 1 or type(matches[0].get("healthy")) is not bool:
            return Evidence("unknown", "health result is missing or contradictory", source)
        failed = matches[0]["healthy"] is False
        job = matches[0]
        success = job.get("last_success_at")
        if success is not None and (
            type(success) is not int or not 0 <= success <= data["generated_at"]
        ):
            return Evidence("unknown", "health success evidence is contradictory", source)
        earliest = max(data["generated_at"] - DAY, success + 1 if success is not None else 0)
        failures = job.get("failed_runs")
        last_error = job.get("last_error")
        positive_run = isinstance(failures, list) and any(
            isinstance(f, dict)
            and type(f.get("exit")) is int
            and f["exit"] != 0
            and type(f.get("started_at")) is int
            and earliest <= f["started_at"] <= data["generated_at"]
            for f in failures
        )
        positive_error = (
            isinstance(last_error, dict)
            and type(last_error.get("at")) is int
            and earliest <= last_error["at"] <= data["generated_at"]
            and isinstance(last_error.get("message"), str)
        )
        launch_exit = job.get("launchd_last_exit")
        last_run = job.get("last_run_at")
        positive_launch = (
            type(launch_exit) is int
            and launch_exit != 0
            and type(last_run) is int
            and earliest <= last_run <= data["generated_at"]
        )
        if failed and not (positive_run or positive_error or positive_launch):
            return Evidence("unknown", "unhealthy result lacks positive failure evidence", source)
    else:
        checks = data.get("checks")
        if not isinstance(checks, list):
            return Evidence("unknown", "self-check document unavailable", source)
        matches = [c for c in checks if isinstance(c, dict) and c.get("name") == check_name]
        if len(matches) != 1 or type(matches[0].get("pass")) is not bool:
            return Evidence("unknown", "self-check result is missing or contradictory", source)
        failed = matches[0]["pass"] is False
    return Evidence(
        "failure" if failed else "unknown", "check failed" if failed else "check passed", source
    )


def observe(kind: str, name: str, path: Path, history: Path, now: int, version: str) -> Evidence:  # noqa: PLR0913, PLR0917
    try:
        if kind == "run":
            return run_evidence(path, name, now)
        if kind == "restart":
            return restart_evidence(path, history, name, now)
        if kind in ("health", "selfcheck"):
            return document_evidence(path, kind, name, now, version)
        raise ValueError("unsupported evidence kind")
    except (OSError, ValueError, TypeError, sqlite3.Error, RecursionError, KeyError) as exc:
        return Evidence("unknown", f"evidence unavailable: {exc}", str(path))


def receipt_snapshot(directory: Path, task: str) -> dict[str, object]:
    def read(db: sqlite3.Connection | None) -> dict[str, object]:
        if db is None:
            if not directory.is_dir():
                raise ValueError("receipt store unavailable")
            return {"state": "absent"}
        inventory(db)
        return receipt_in_db(db, task)

    return snapshot_query(directory / NAME, read)[1]


def receipt_in_db(db: sqlite3.Connection, task: str) -> dict[str, object]:
    if db.execute("PRAGMA user_version").fetchone() != (1,):
        raise ValueError("unsupported dispatch schema")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("inconsistent dispatch store")
    row = db.execute(
        "SELECT receipt, lead FROM requests WHERE project=? AND task=?", (PROJECT, task)
    ).fetchone()
    if row is None:
        return {"state": "absent"}
    request = checked_id(row[0], "receipt")
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    attempt = (
        db.execute("SELECT attempt_id FROM attempts WHERE receipt=?", (request,)).fetchone()
        if "attempts" in tables
        else None
    )
    if attempt is None:
        return {"state": "pending", "receipt": request}
    attempt_id = checked_id(attempt[0], "attempt ID")
    finish = (
        db.execute(
            "SELECT receipt, report FROM attempt_finishes WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        if "attempt_finishes" in tables
        else None
    )
    if finish is None:
        return {"state": "pending", "receipt": request, "attempt": attempt_id}
    finished = checked_id(finish[0], "finish receipt")
    report = json.loads(finish[1], object_pairs_hook=unique_fields)
    if (
        not isinstance(report, dict)
        or report.get("outcome") != "diagnosed"
        or not isinstance(report.get("summary"), str)
        or not report["summary"].strip()
        or not isinstance(report.get("evidence"), dict)
    ):
        raise ValueError("finish does not confirm a diagnosis")
    if (
        "attempt_drops" in tables
        and db.execute("SELECT 1 FROM attempt_drops WHERE attempt_id=?", (attempt_id,)).fetchone()
    ):
        raise ValueError("finished attempt also has a drop decision")
    ready = attempt_accept.ready_task(db, attempt_id, row[1])
    acceptance = attempt_accept.prior_acceptance(db, ready)
    if acceptance is None or acceptance[0] != "diagnosed":
        raise ValueError("diagnosis acceptance is unavailable")
    diagnosis = attempt_accept.decode_diagnosis(acceptance[1])
    finished_report = attempt_finish.FinishReport(
        report["outcome"], report["summary"], report["evidence"]
    )
    fields = (
        finished_report.summary,
        *finished_report.evidence.keys(),
        *finished_report.evidence.values(),
    )
    if any(not isinstance(field, str) or not field.strip() or "\0" in field for field in fields):
        raise ValueError("invalid finish report")
    attempt_finish.verify_evidence(
        ready, finished_report, attempt_finish.Completion(ready, diagnosis)
    )
    exited = (
        bool(
            db.execute("SELECT 1 FROM attempt_exits WHERE finish_receipt=?", (finished,)).fetchone()
        )
        if "attempt_exits" in tables
        else False
    )
    return {
        "state": "handled",
        "receipt": request,
        "attempt": attempt_id,
        "finish_receipt": finished,
        "exit_verified": exited,
    }


def receipt(directory: Path, task: str) -> dict[str, object]:
    try:
        return receipt_snapshot(directory, task)
    except (OSError, ValueError, TypeError, sqlite3.Error, RecursionError) as exc:
        return {"state": "unknown", "reason": str(exc)}


def preview(  # noqa: PLR0913, PLR0917
    kind: str,
    name: str,
    path: Path,
    history: Path,
    directory: Path,
    now: int,
    version: str,
    pause: StartDecision,
) -> dict[str, object]:
    evidence = observe(kind, name, path, history, now, version)
    prior = receipt(directory, task_key(kind, name))
    if prior["state"] in ("pending", "handled", "unknown"):
        state = prior["state"]
    elif pause.decision != "allowed":
        state = "held"
    elif evidence.state == "failure":
        state = "eligible"
    else:
        state = evidence.state
    return {
        "state": state,
        "task": task_key(kind, name),
        "evidence": asdict(evidence),
        "receipt": prior,
        "pause": asdict(pause),
    }
