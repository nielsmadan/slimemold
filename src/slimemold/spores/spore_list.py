import sqlite3
from pathlib import Path

from slimemold.runtime.leftover_sessions import retry_store_read
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import (
    attempt_opencode,
    attempt_origin_acceptance,
    failed_start,
    job_links,
    retirement_record,
)
from slimemold.spores.attempt_snapshot import snapshot_query
from slimemold.spores.dispatch import NAME

SCHEMA_VERSION = 1


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _optional_int(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _callers(
    db: sqlite3.Connection, tables: set[str]
) -> dict[str, tuple[int | None, str | None, str | None, str | None]]:
    if "request_callers" not in tables:
        return {}
    return {
        receipt: (
            _optional_int(dispatched_at),
            _optional_text(harness),
            _optional_text(model),
            _optional_text(effort),
        )
        for receipt, dispatched_at, harness, model, effort in db.execute(
            "SELECT receipt, dispatched_at, harness, model, effort FROM request_callers"
        )
    }


def _started_times(
    db: sqlite3.Connection,
    tables: set[str],
    origin_starts: dict[str, tuple[str | None, int | None, bool]],
) -> dict[str, int]:
    times: dict[str, int] = {}
    for attempt_id, (_, started_at, _) in origin_starts.items():
        if started_at is not None:
            times[attempt_id] = started_at
    if "attempt_roots" in tables:
        for attempt_id, started_at in db.execute(
            "SELECT attempt_id, MIN(started_at) FROM attempt_roots GROUP BY attempt_id"
        ):
            stamp = _optional_int(started_at)
            if stamp is not None:
                times[attempt_id] = stamp
    if "attempt_processes" in tables:
        for attempt_id, started_at in db.execute(
            "SELECT attempt_id, MIN(started_at) FROM attempt_processes GROUP BY attempt_id"
        ):
            stamp = _optional_int(started_at)
            if stamp is not None:
                times[attempt_id] = stamp
    if "attempt_opencode" in tables:
        for attempt_id, started_at in db.execute(
            "SELECT attempt_id, tmux_started_at FROM attempt_opencode"
        ):
            if (stamp := _optional_int(started_at)) is not None:
                times[attempt_id] = stamp
    return times


def _worker_harnesses(
    db: sqlite3.Connection,
    tables: set[str],
    origin_starts: dict[str, tuple[str | None, int | None, bool]],
) -> dict[str, str]:
    harnesses: dict[str, str] = {}
    for attempt_id, (harness, _, _) in origin_starts.items():
        if harness is not None:
            harnesses[attempt_id] = harness
    if "attempt_starts" in tables:
        for attempt_id, harness in db.execute("SELECT attempt_id, harness FROM attempt_starts"):
            if text := _optional_text(harness):
                harnesses[attempt_id] = text
    if "attempt_launches" in tables:
        for attempt_id, harness in db.execute("SELECT attempt_id, harness FROM attempt_launches"):
            if text := _optional_text(harness):
                harnesses[attempt_id] = text
    if "attempt_opencode" in tables:
        for (attempt_id,) in db.execute("SELECT attempt_id FROM attempt_opencode"):
            harnesses[attempt_id] = "opencode"
    return harnesses


def _acceptances(db: sqlite3.Connection, tables: set[str]) -> dict[str, tuple[str, int | None]]:
    found: dict[str, tuple[str, int | None]] = {}
    for table in ("attempt_acceptances", attempt_opencode.ACCEPTANCES_TABLE):
        if table in tables:
            for attempt_id, outcome, accepted_at in db.execute(
                f"SELECT attempt_id, outcome, accepted_at FROM {table}"  # noqa: S608
            ):
                if text := _optional_text(outcome):
                    found[attempt_id] = (text, _optional_int(accepted_at))
    for outcome, table in attempt_origin_acceptance.TABLES.items():
        if table in tables:
            for attempt_id, accepted_at in db.execute(
                f"SELECT attempt_id, accepted_at FROM {table}"  # noqa: S608
            ):
                found[attempt_id] = (outcome, _optional_int(accepted_at))
    return found


def _opencode_retirements_and_exits(
    db: sqlite3.Connection, tables: set[str], retired: set[str], exits: dict[str, int]
) -> None:
    if attempt_opencode.RETIREMENTS_TABLE in tables:
        for attempt_id, failed, exited_at in db.execute(
            f"SELECT attempt_id, failed, exited_at FROM {attempt_opencode.RETIREMENTS_TABLE}"  # noqa: S608
        ):
            if not failed:
                retired.add(attempt_id)
            if stamp := _optional_int(exited_at):
                exits[attempt_id] = stamp
    if attempt_opencode.SHUTDOWNS_TABLE in tables and attempt_opencode.FINISHES_TABLE in tables:
        exits.update(
            db.execute(
                "SELECT f.attempt_id, s.exited_at FROM attempt_opencode_shutdowns s "
                "JOIN attempt_opencode_finishes f ON f.receipt=s.finish_receipt "
                "WHERE s.exited_at IS NOT NULL AND s.exited_at > 0"
            )
        )


def _retirements_and_exits(
    db: sqlite3.Connection, tables: set[str]
) -> tuple[set[str], dict[str, int]]:
    retired: set[str] = set()
    exits: dict[str, int] = {}
    for table in (*retirement_record.TABLES.values(), retirement_record.ORIGIN_TABLE):
        if table in tables:
            for attempt_id, exited_at in db.execute(
                f"SELECT attempt_id, exited_at FROM {table}"  # noqa: S608
            ):
                retired.add(attempt_id)
                if stamp := _optional_int(exited_at):
                    exits[attempt_id] = stamp
    for table in (failed_start.TABLE, failed_start.UNPINNED_TABLE):
        if table in tables:
            for attempt_id, exited_at in db.execute(
                f"SELECT attempt_id, exited_at FROM {table}"  # noqa: S608
            ):
                if stamp := _optional_int(exited_at):
                    exits[attempt_id] = stamp
    _opencode_retirements_and_exits(db, tables, retired, exits)
    if "attempt_exit_times" in tables:
        exits.update(
            db.execute(
                "SELECT f.attempt_id, t.exited_at FROM attempt_exit_times t "
                "JOIN attempt_finishes f ON f.receipt=t.finish_receipt WHERE t.exited_at > 0"
            )
        )
    if "attempt_origin_shutdowns" in tables:
        for attempt_id, exited_at in db.execute(
            "SELECT attempt_id, exited_at FROM attempt_origin_shutdowns WHERE exited_at IS NOT NULL"
        ):
            if stamp := _optional_int(exited_at):
                exits[attempt_id] = stamp
    return retired, exits


def _readiness(
    db: sqlite3.Connection,
    tables: set[str],
    origin_starts: dict[str, tuple[str | None, int | None, bool]],
) -> tuple[set[str], set[str]]:
    failed: set[str] = {
        attempt_id for attempt_id, (_, _, has_failure) in origin_starts.items() if has_failure
    }
    ready: set[str] = set()
    for table in ("attempt_readiness", "attempt_receipt_exchanges", "attempt_opencode"):
        if table in tables:
            for attempt_id, delivered, answered, failure in db.execute(
                f"SELECT attempt_id, delivered, answered, failure FROM {table}"  # noqa: S608
            ):
                if failure is not None:
                    failed.add(attempt_id)
                elif delivered == 1 and answered == 1:
                    ready.add(attempt_id)
    return failed, ready


def _pulls(db: sqlite3.Connection, tables: set[str]) -> dict[str, list[JSON]]:
    if "attempt_pulls" not in tables:
        return {}
    held: dict[str, list[JSON]] = {}
    for attempt_id, repo, number in db.execute(
        "SELECT attempt_id, repo, number FROM attempt_pulls ORDER BY repo, number"
    ):
        held.setdefault(attempt_id, []).append({"repo": repo, "number": number})
    return held


def _sessions(
    db: sqlite3.Connection,
    tables: set[str],
    origin_starts: dict[str, tuple[str | None, int | None, bool, str | None]],
) -> dict[str, str]:
    sessions = {k: sid for k, (_, _, _, sid) in origin_starts.items() if sid is not None}
    for table in ("attempt_readiness", "attempt_opencode"):
        if table in tables:
            for attempt_id, sid in db.execute(
                f"SELECT attempt_id, session FROM {table} WHERE session IS NOT NULL"  # noqa: S608
            ):
                if text := _optional_text(sid):
                    sessions[attempt_id] = text
    return sessions


def read_dispatches(db: sqlite3.Connection) -> list[JSON]:
    if db.execute("PRAGMA user_version").fetchone() != (1,):
        raise ValueError("unsupported dispatch schema")
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    callers = _callers(db, tables)
    choices = (
        {
            receipt: {
                "level": level,
                "subscription": subscription,
                "priority": priority,
                "reason": reason,
            }
            for receipt, level, subscription, priority, reason in db.execute(
                "SELECT receipt, level, subscription, priority, reason FROM request_choices"
            )
        }
        if "request_choices" in tables
        else {}
    )
    attempts = (
        dict(db.execute("SELECT receipt, attempt_id FROM attempts")) if "attempts" in tables else {}
    )
    origin_starts = (
        {
            attempt_id: (
                _optional_text(harness),
                _optional_int(started_at),
                failure is not None,
                _optional_text(sid),
            )
            for attempt_id, harness, started_at, failure, sid in db.execute(
                "SELECT attempt_id, harness, started_at, failure, native_session_id "
                "FROM attempt_origin_starts"
            )
        }
        if "attempt_origin_starts" in tables
        else {}
    )
    origin_meta = {k: (h, s, f) for k, (h, s, f, _) in origin_starts.items()}
    harnesses = _worker_harnesses(db, tables, origin_meta)
    sessions = _sessions(db, tables, origin_starts)
    engines = (
        {
            attempt_id: (_optional_text(model), _optional_text(effort))
            for attempt_id, model, effort in db.execute(
                "SELECT attempt_id, model, effort FROM attempt_start_engines"
            )
        }
        if "attempt_start_engines" in tables
        else {}
    )
    started_times = _started_times(db, tables, origin_meta)
    acceptances = _acceptances(db, tables)
    drops = (
        {r[0] for r in db.execute("SELECT attempt_id FROM attempt_drops")}
        if "attempt_drops" in tables
        else set()
    )
    failed, ready = _readiness(db, tables, origin_meta)
    retired, exits = _retirements_and_exits(db, tables)
    pulls = _pulls(db, tables)
    job_map = job_links.links_by_receipt(db)
    job_outcomes = job_links.run_outcomes(db)

    rows: list[JSON] = []
    for project, task, lead, profile, receipt in db.execute(
        "SELECT project, task, lead, profile, receipt FROM requests ORDER BY rowid"
    ):
        dispatched_at, caller_harness, caller_model, caller_effort = callers.get(
            receipt, (None, None, None, None)
        )
        attempt = attempts.get(receipt)
        worker_harness = harnesses.get(attempt) if attempt is not None else None
        worker_model, worker_effort = (
            engines.get(attempt, (None, None)) if attempt else (None, None)
        )
        accepted = acceptances.get(attempt) if attempt is not None else None

        if attempt is None:
            outcome = "waiting"
        elif accepted is not None:
            outcome = accepted[0]
        elif attempt in drops:
            outcome = "dropped"
        elif attempt in failed:
            outcome = "failed"
        elif attempt in retired:
            outcome = "retired"
        elif attempt in ready:
            outcome = "ready"
        else:
            outcome = "starting"

        exited_at = exits.get(attempt) if attempt is not None else None
        job_link = job_map.get(receipt)
        job_fields: JSON = {}
        if job_link is not None:
            job_fields = {
                "kind": "job",
                "job": job_link.job,
                "job_run": job_link.run_id,
            }
            if job_link.run_id in job_outcomes:
                outcome, exited_at = job_outcomes[job_link.run_id]

        rows.append(
            {
                "project": project,
                "task": task,
                "receipt": receipt,
                "attempt": attempt,
                "session": sessions.get(attempt) if attempt is not None else None,
                "caller": {
                    "agent": lead,
                    "harness": caller_harness,
                    "model": caller_model,
                    "effort": caller_effort,
                },
                "profile": profile,
                **choices.get(receipt, {}),
                "worker": {
                    "harness": worker_harness,
                    "model": worker_model,
                    "effort": worker_effort,
                },
                "dispatched_at": dispatched_at,
                "started_at": started_times.get(attempt) if attempt is not None else None,
                "accepted_at": accepted[1] if accepted is not None else None,
                "exited_at": exited_at,
                "outcome": outcome,
                "pulls": pulls.get(attempt, []) if attempt is not None else [],
                **job_fields,
            }
        )
    return rows


def list_dispatches(directory: Path) -> JSON:
    _, dispatches = retry_store_read(
        lambda: snapshot_query(
            directory / NAME, lambda db: [] if db is None else read_dispatches(db)
        )
    )
    return {"schema_version": SCHEMA_VERSION, "dispatches": dispatches}
